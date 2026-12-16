"""Environment capture for the OpenWoPan desktop benchmark (product code untouched).

Collects the machine, power and dependency facts the measurement design requires.
"""

from __future__ import annotations

import platform
import resource
import subprocess
import sys
from pathlib import Path
from typing import Any


def platform_label() -> str:
    return f"{platform.system()} {platform.release()} {platform.machine()}"


def _command(args: list[str]) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10,
                              check=False).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _first_line(path: str, prefix: str) -> str | None:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    hit = next((line for line in lines if line.startswith(prefix)), None)
    return hit.split(":", 1)[1].strip() if hit else None


def peak_rss_bytes() -> int:
    """Process high-water RSS; ``ru_maxrss`` is bytes on macOS, KiB on Linux."""
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return value if sys.platform == "darwin" else value * 1024


def parse_ps_time(text: str) -> float | None:
    """Parse ``ps -o time=`` (``MM:SS.ss`` / ``HH:MM:SS``) into seconds."""
    parts = text.strip().split(":")
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        return None
    if not 1 <= len(numbers) <= 3:
        return None
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    return round(seconds, 3)


def sample_process(pid: int) -> dict[str, Any] | None:
    """One ``ps`` sample of a live child: RSS (bytes) and cumulative CPU seconds.

    Used by the parent while it waits on a child that may never return; ``ps``
    keeps working after the child is killed only for the last captured value.
    """
    try:
        out = subprocess.run(["ps", "-o", "rss=,time=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    fields = out.split()
    if len(fields) < 2:
        return None
    rss_kb = int(fields[0]) if fields[0].isdigit() else None
    cpu_s = parse_ps_time(fields[1])
    if rss_kb is None and cpu_s is None:
        return None
    # macOS ps reports RSS in KiB; Linux does too.
    return {"peak_rss_bytes": rss_kb * 1024 if rss_kb is not None else None,
            "cpu_s": cpu_s}


def environment_info(commit: str) -> dict[str, Any]:
    """Machine and dependency facts required by the measurement design."""
    import PySide6
    from PySide6.QtCore import qVersion

    if sys.platform == "darwin":
        cpu = _command(["sysctl", "-n", "machdep.cpu.brand_string"])
        size = _command(["sysctl", "-n", "hw.memsize"])
        power = (_command(["pmset", "-g", "ps"]).splitlines() or ["unknown"])[0]
    else:
        cpu = _first_line("/proc/cpuinfo", "model name") or platform.processor()
        total = _first_line("/proc/meminfo", "MemTotal:")
        size = str(int(float(total.split()[0])) * 1024) if total else ""
        supplies = list(Path("/sys/class/power_supply").glob("*/online"))
        power = "AC Power" if any(p.read_text().strip() == "1" for p in supplies) else "Battery"
    return {"platform": platform_label(), "os": platform.system(), "cpu": cpu,
            "release": platform.release(), "machine": platform.machine(),
            "memory_bytes": int(size) if size.isdigit() else None, "power_source": power,
            "python": platform.python_version(), "pyside6": PySide6.__version__,
            "qt": qVersion(), "commit": commit, "peak_rss_bytes": peak_rss_bytes()}
