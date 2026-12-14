"""Per-round child orchestration for the desktop benchmark.

Kept apart from the CLI so the tenk-timeout accounting (S1) and the streaming
child merging stay readable: one round = N child processes plus exactly one
metrics row assembled from their reports or from parent-side samples.
"""

from __future__ import annotations

from typing import Any

import benchmark_children as kids
import benchmark_harness as bh
import benchmark_metrics as bm

TENK_ROWS = 10000


def payload_ok(child: str, payload: dict[str, Any] | None, stream_rows: int = 0) -> bool:
    """R1: an empty, zero-byte or partial result is a failure, never a success."""
    if not payload:
        return False
    metrics = payload.get("metrics")
    if not isinstance(metrics, dict) or not metrics:
        return False
    if child == "first-window":
        return payload.get("painted") is True and float(payload.get("latency_ms", 0)) > 0
    if child == "tenk":
        return (payload.get("rows_match") is True and payload.get("setup_ok") is True
                and float(payload.get("latency_ms", 0)) > 0)
    moved_bytes = int(payload.get("valid_bytes", 0)) > 0
    finished = int(payload.get("success_count", 0)) > 0
    return (payload.get("streamed") is True and int(payload.get("samples", 0)) > 0
            and stream_rows > 0 and (moved_bytes or finished))


def child_row(cfg: bh.BenchConfig, rnd: int, child: str, index: int,
               scenario: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    metrics = payload.get("metrics") or {}
    return cfg.sample(scenario, rnd, index,
                      latency_ms=float(payload.get("latency_ms", 0.0)),
                      valid_bytes=int(payload.get("valid_bytes", 0)),
                      elapsed_s=float(payload.get("elapsed_s", 0.0)),
                      success_count=int(payload.get("success_count", 1)),
                      failure_count=int(payload.get("failure_count", 0)),
                      detail={"timed_out": False, "action": action,
                              **{k: v for k, v in payload.items() if k != "metrics"}},
                      metrics=metrics)


def tenk_timeout_block(action: str, timeout: float, sampler: dict[str, Any],
                        paints: int, setup_ok: bool) -> dict[str, Any]:
    """Metrics for a tenk child killed while blocked (S1: real, not null).

    cpu/RSS come from the parent's ``ps`` samples; paints come from the child's
    append-only log after START. The action never completed, so the timeout is
    a lower bound on the stall and the input size is a lower bound on rows.
    """
    return {
        "cpu_s": sampler.get("cpu_s"), "peak_rss_bytes": sampler.get("peak_rss_bytes"),
        "paint_events": paints, "scan_rows": TENK_ROWS,
        "load_avg": bm.current_load(),
        "peak_rss_source": sampler.get("peak_rss_source", "ps-sampled"),
        "paint_source": "child-counter-file",
        "ps_samples": sampler.get("samples", 0),
        "max_pause_ms": round(timeout * 1000, 3),
        "max_pause_is_lower_bound": True,
        "scan_rows_is_lower_bound": True,
        "action_completed": False, "action": action, "setup_ok": setup_ok,
    }


def child_round(cfg: bh.BenchConfig, rnd: int, child: str, timeout: float,
                 count: int, flags: list[str]) -> list[dict[str, Any]]:
    scenario = "tenk-rows" if child == "tenk" else child
    rows: list[dict[str, Any]] = []
    blocks: list[dict[str, Any] | None] = []
    labels: list[str] = []
    for index in range(count):
        out = cfg.tmp_dir / f"{child}-{rnd}-{index}.jsonl"
        action = kids.TENK_ACTIONS[index] if child == "tenk" else ""
        paints_file = cfg.tmp_dir / f"{child}-{rnd}-{index}.paints"
        if paints_file.exists():
            paints_file.unlink()
        payload, timed_out, sampler = bh.run_child(
            cfg.self_path, [f"--scenario={child}-child", f"--action={action}",
                            f"--round={rnd}", f"--samples={out}",
                            f"--paints-file={paints_file}",
                            f"--duration={cfg.duration_s}", f"--commit={cfg.commit}",
                            f"--platform-name={cfg.platform_name}", *flags], timeout)
        labels.append(action or f"{child}#{index}")
        streams = child not in ("tenk", "first-window")
        streamed_rows = bh.read_jsonl(out) if streams else []
        if streams:
            for streamed in streamed_rows:
                if (streamed.get("detail") or {}).get("kind") != "heartbeat":
                    streamed["detail"] = {**(streamed.get("detail") or {}),
                                          "timed_out": timed_out, "child": child}
            rows.extend(streamed_rows)
        ok = payload_ok(child, payload, len(streamed_rows))
        if child == "tenk" and not ok:
            paints = bh.count_paints(paints_file)
            block = tenk_timeout_block(action, timeout, sampler, paints,
                                        bool((payload or {}).get("setup_ok")))
            blocks.append(block)
            rows.append(cfg.sample(scenario, rnd, index, latency_ms=timeout * 1000,
                                   success_count=0, failure_count=1,
                                   detail={"timed_out": timed_out, "action": action,
                                           "payload_ok": False,
                                           "paint_source": "child-counter-file",
                                           "paint_events": paints,
                                           "ps_samples": sampler.get("samples", 0)}))
            continue
        blocks.append((payload or {}).get("metrics") if isinstance(payload, dict) else None)
        if ok:
            if not streams:
                rows.append(child_row(cfg, rnd, child, index, scenario, action, payload))
            continue
        latency = float((payload or {}).get("latency_ms", 0.0)) or timeout * 1000
        detail: dict[str, Any] = {"timed_out": timed_out, "action": action,
                                  "payload_ok": False}
        if payload:
            detail.update({k: v for k, v in payload.items() if k != "metrics"})
        rows.append(cfg.sample(scenario, rnd, index, latency_ms=latency,
                               success_count=0, failure_count=1, detail=detail))
    blocks = [block if block is not None else None for block in blocks]
    rows.append(bm.metric_row(cfg.header(scenario, rnd), len(rows),
                              bm.merge_children(blocks, labels),
                              {"measured_children": count}))
    return rows
