"""Child-process execution and live sampling for the desktop benchmark.

A tenk-rows child can block for minutes inside one synchronous render, so the
parent must be able to record *real* resource data and paint counts without the
child ever returning (S1). ``ChildSampler`` reads ``ps`` every 250 ms while the
parent waits; ``count_paints`` reads the child's append-only paint log.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import benchmark_env


class ChildSampler:
    """Sample a child's RSS/CPU via ``ps`` while the parent waits on it.

    A blocked child never reports its own metrics; a daemon thread samples every
    250 ms so the last reading before the kill is still real data. Only the
    final sample is reported (RSS is a high-water mark; CPU time is cumulative).
    """

    INTERVAL_S = 0.25

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.last: dict[str, Any] | None = None
        self.samples = 0
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def loop(self) -> None:
        while not self.stop_event.is_set():
            sample = benchmark_env.sample_process(self.pid)
            if sample is not None:
                self.last = sample
                self.samples += 1
            self.stop_event.wait(self.INTERVAL_S)

    def __enter__(self) -> ChildSampler:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop_event.set()
        self.thread.join(timeout=5)

    def block(self) -> dict[str, Any]:
        """Metric fields from the last sample (nulls when ps never answered)."""
        last = self.last or {}
        return {"cpu_s": last.get("cpu_s"), "peak_rss_bytes": last.get("peak_rss_bytes"),
                "samples": self.samples, "peak_rss_source": "ps-sampled"}


def run_child(self_path: Path, args: list[str],
              timeout_s: float) -> tuple[dict | None, bool, dict[str, Any]]:
    """Run one child; return its last JSON line, timeout flag, and live samples."""
    proc = subprocess.Popen([sys.executable, str(self_path), *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timed_out = False
    with ChildSampler(proc.pid) as sampler:
        try:
            out, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            timed_out = True
    for line in reversed(out.splitlines()):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        return (payload if isinstance(payload, dict) else None), timed_out, sampler.block()
    return None, timed_out, sampler.block()


def count_paints(path: Path) -> int:
    """Paint lines written by a child after its ``START`` marker.

    The child appends one line per Paint event, so a killed child still leaves
    the count accumulated inside the blocked window; 0 means real zero paints.
    """
    if not path.exists():
        return 0
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
    start = lines.index("START") if "START" in lines else -1
    return len(lines) - start - 1 if start >= 0 else 0
