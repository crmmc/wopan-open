"""Reproducible desktop performance baseline + behavior matrix for OpenWoPan (T01).

    uv run python tools/benchmark_desktop.py --self-check
    uv run python tools/benchmark_desktop.py --scenario all --rounds 5 --warmup 1 --duration 60
    uv run python tools/benchmark_desktop.py --scenario behavior-matrix

Read-only on product code; synthetic localhost data only, no real credentials.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import argparse  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from collections.abc import Callable  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import benchmark_children as kids  # noqa: E402
import benchmark_env  # noqa: E402
import benchmark_fixtures as fx  # noqa: E402
import benchmark_harness as bh  # noqa: E402
import benchmark_matrix as matrix  # noqa: E402
import benchmark_metrics as bm  # noqa: E402
import benchmark_probe as probe  # noqa: E402
import benchmark_selfcheck as selfcheck  # noqa: E402

from openwopan.tasks.transfer_record import TransferRecord  # noqa: E402

SWITCHES = 100


def _metrics_count(rows: list[dict[str, Any]]) -> int:
    return sum(1 for row in rows if (row.get("detail") or {}).get("kind") == "metrics")


def round_cache_switch(cfg: bh.BenchConfig, rnd: int) -> list[dict[str, Any]]:
    """Click -> first paint of the target rows, per switch; one metrics row/round."""
    app, _cloud, source, _service, window = fx.session(cfg.tmp_dir)
    table = window.file_interface.file_table
    spy = bh.PaintCounter(probe.file_table_viewport(window))
    before = bm.snapshot()
    scanned = 0
    try:
        rows: list[dict[str, Any]] = []
        latencies = []
        for index in range(SWITCHES):
            ids = ("0", "docs") if index % 2 == 0 else ("0",)
            names = ("个人云", "Docs") if index % 2 == 0 else ("个人云",)
            expected, base = (1 if index % 2 == 0 else 2), spy.count
            started = time.perf_counter()
            window.open_tree_path(ids, names)
            painted = bh.pump(app, 2.0,
                              lambda e=expected, b=base: spy.count > b and table.rowCount() == e)
            latency = (time.perf_counter() - started) * 1000
            scanned += table.rowCount()
            latencies.append(latency)
            rows.append(cfg.sample("cache-switch", rnd, index, success_count=int(painted),
                                   failure_count=int(not painted), latency_ms=latency,
                                   detail={"target": ids[-1]}))
        block = bm.delta(before, paint_events=spy.count, scan_rows=scanned)
        block["max_pause_ms"] = round(max(latencies), 3)
        rows.append(bm.metric_row(cfg.header("cache-switch", rnd), SWITCHES, block,
                                  {"switches": SWITCHES, "paints_scope": "file_table viewport"}))
        return rows
    finally:
        fx.close_session(app, source, window)


def round_transfer_center(cfg: bh.BenchConfig, rnd: int) -> list[dict[str, Any]]:
    """5000-record load row, then a 60 s progress window with heartbeat samples.

    Driven through the public ``window.transfer_interface`` attribute and its
    public ``add_download_record`` / ``update_record`` methods (probe-wrapped so
    T11 can diff the adaptation points in one file).
    """
    app, _cloud, source, _service, window = fx.session(cfg.tmp_dir)
    interface = probe.transfer_interface(window)
    probe.show_transfer_page(window)  # same path as a nav click; hidden pages never paint
    bh.pump(app, 0.3)
    before = bm.snapshot()
    spy = bh.PaintCounter(probe.transfer_viewport(interface))
    records = [TransferRecord(task_id=f"h-{i}", direction="download",
                              status="下载中" if i < 3 else "已完成",
                              name=f"history-{i:05d}.bin", size=i * 104729)
               for i in range(5000)]
    try:
        started = time.perf_counter()
        with interface.batch_updates():
            for record in records:
                probe.add_download_record(interface, record)
        app.processEvents()
        load_ms = (time.perf_counter() - started) * 1000
        rows = [cfg.sample("transfer-center-5000", rnd, 0, latency_ms=load_ms,
                           detail={"kind": "load",
                                   "rows": interface.download_table.rowCount(),
                                   "note": "batch add + one render"})]
        beat, step, tick = bh.Heartbeat(), 0, time.monotonic()
        deadline = tick + cfg.duration_s
        beat.start()
        window_started = time.perf_counter()
        while time.monotonic() < deadline:
            if time.monotonic() >= tick:
                step += 1
                for i in range(3):
                    probe.update_record(interface, "download", f"h-{i}",
                                        bytes_done=step * 32768)
                tick = max(tick + 0.010, time.monotonic())
            app.processEvents()
            time.sleep(0.001)
        gaps = beat.stop()
        elapsed = time.perf_counter() - window_started
        block = bm.delta(before, paint_events=spy.count, scan_rows=5000)
        block["max_pause_ms"] = round(max(gaps) if gaps else 0.0, 3)
        rows.append(cfg.sample("transfer-center-5000", rnd, 1, latency_ms=elapsed * 1000,
                               elapsed_s=round(elapsed, 4),
                               detail={"kind": "sustain", "note": "whole window",
                                       "heartbeat_p95_ms": bh.percentile(gaps, 0.95)}))
        rows.extend(bh.heartbeat_rows(gaps, cfg.header("transfer-center-5000", rnd)))
        rows.append(bm.metric_row(cfg.header("transfer-center-5000", rnd), len(rows), block,
                                  {"max_pause_source": "heartbeat"}))
        return rows
    finally:
        fx.close_session(app, source, window)


from benchmark_rounds import child_round  # noqa: E402

ROUNDS: dict[str, Callable[[bh.BenchConfig, int], list[dict[str, Any]]]] = {
    "cache-switch": round_cache_switch,
    "transfer-center-5000": round_transfer_center,
}
# scenario -> (child name, timeout multiplier, samples, flags); None -> duration + slack.
# tenk kills at 20 s (S1: a 10 s bound could not show how far past it the block runs).
_CHILD = {"first-window": ("first-window", 6, 5, []), "tenk-rows": ("tenk", 2, 8, []),
          "enqueue-1000": ("enqueue-1000", None, 1, []),
          "transfer-stable": ("transfer-stable", None, 1, []),
          "transfer-slow": ("transfer-slow", None, 1, ["--throttle"])}
for _scenario, (_child, _mult, _count, _flags) in _CHILD.items():
    ROUNDS[_scenario] = (lambda cfg, rnd, c=_child, m=_mult, n=_count, f=_flags:
                         child_round(cfg, rnd, c,
                                      cfg.child_timeout_s * m if m else cfg.duration_s + 300,
                                      n, f))


def run_behavior_matrix(cfg: bh.BenchConfig) -> list[dict[str, Any]]:
    return matrix.behavior_matrix(cfg, cfg.tmp_dir / "matrix")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in (("--scenario", "all"), ("--rounds", 5), ("--warmup", 1),
                          ("--duration", 60.0), ("--child-timeout", 10.0),
                          ("--action", "initial_render"), ("--round", 0),
                          ("--commit", ""), ("--platform-name", ""),
                          ("--samples", None), ("--workdir", None),
                          ("--paints-file", None)):
        parser.add_argument(name, default=default,
                            type=None if default is None else type(default))
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--evidence-dir", type=Path,
                        default=Path(".trellis/tasks/12-13-perf-t01/evidence"))
    parser.add_argument("--tmp-dir", type=Path, default=Path(".tmp/benchmark"))
    parser.add_argument("--throttle", action="store_true")
    args = parser.parse_args(argv)
    if args.self_check:
        selfcheck.self_check()
        return 0
    if args.scenario in kids.CHILDREN:
        print(json.dumps(kids.run_child_scenario(args)))
        return 0
    cfg = bh.BenchConfig(args.rounds, args.warmup, args.duration, args.tmp_dir.resolve(),
                         args.evidence_dir.resolve(), Path(__file__).resolve(),
                         args.child_timeout, args.commit or bh.git_commit(),
                         args.platform_name or benchmark_env.platform_label())
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    cfg.evidence_dir.mkdir(parents=True, exist_ok=True)
    if args.scenario == "behavior-matrix":
        rows = run_behavior_matrix(cfg)
        bh.write_jsonl(cfg.evidence_dir / "behavior-matrix.jsonl", rows)
        (cfg.evidence_dir / "behavior-matrix.md").write_text(
            matrix.behavior_markdown(rows), encoding="utf-8")
        passed = sum(1 for r in rows if r["passed"])
        print(f"behavior matrix complete {len(rows)} observations, {passed} PASS, "
              f"{len(rows) - passed} FAIL")
        return 0
    bm.note_run_start()
    scenarios = bh.SCENARIOS if args.scenario == "all" else (args.scenario,)
    for scenario in scenarios:
        for _ in range(cfg.warmup):
            ROUNDS[scenario](cfg, 0)  # warm-up rounds are discarded, never recorded
    rows = [row for s in scenarios for rnd in range(1, cfg.rounds + 1)
            for row in ROUNDS[s](cfg, rnd)]
    for rnd in range(1, cfg.rounds + 1):
        bh.write_jsonl(cfg.evidence_dir / f"benchmark-round-{rnd}.jsonl",
                       [row for row in rows if row["round"] == rnd])
    bh.write_json(cfg.evidence_dir / "benchmark-summary.json", bh.summarize(cfg, rows))
    print("benchmark complete", len(rows), "samples")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
