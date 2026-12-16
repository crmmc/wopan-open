"""Measurement core for the OpenWoPan desktop benchmark (product code untouched).

Sample schema, statistics, pre-registered targets, JSONL output, child-process
execution, and the run summary. Qt helpers live in ``benchmark_qt`` and are
re-exported here so fixtures and children keep one import.
"""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import benchmark_env
import benchmark_metrics
from benchmark_qt import (  # noqa: F401 - re-exported for fixtures/children
    Heartbeat,
    PaintCounter,
    auto_accept_dialogs,
    ensure_app,
    heartbeat_rows,
    pump,
)

SAMPLE_FIELDS = ("round scenario commit platform sample_index latency_ms valid_bytes "
                 "elapsed_s success_count failure_count").split()
SCENARIOS = ("first-window", "cache-switch", "transfer-center-5000", "tenk-rows",
             "enqueue-1000", "transfer-stable", "transfer-slow")
# scenario -> (metric, threshold_ms, source)
SCENARIO_TARGETS: dict[str, tuple[str, float, str]] = {
    "cache-switch": ("p95_ms", 100.0, "父任务 T08-T10：缓存命中到显示 P95 ≤100ms"),
    "transfer-center-5000": ("heartbeat_p95_ms", 50.0, "父任务 T07：高速传输 GUI 心跳 P95 ≤50ms"),
    "tenk-rows": ("max_ms", 200.0, "父设计：万行交互最长停顿 ≤200ms"),
    "enqueue-1000": ("heartbeat_max_ms", 200.0, "父设计：千文件入队最长停顿 ≤200ms"),
    "transfer-stable": ("heartbeat_p95_ms", 50.0, "父任务 T07 心跳上限；吞吐仅记录基线"),
    "transfer-slow": ("heartbeat_p95_ms", 50.0, "父任务 T07 心跳上限；吞吐仅记录基线"),
}
METRIC_KEYS = {"p95_ms": ("latency_ms", "p95"), "max_ms": ("latency_ms", "max"),
               "heartbeat_p95_ms": ("heartbeat_ms", "p95"),
               "heartbeat_max_ms": ("heartbeat_ms", "max")}
# Summary rows that report a whole-window load, not one interaction's latency.
UNTIMED_KINDS = frozenset({"transfer", "enqueue", "sustain", "load", "metrics"})


@dataclass(slots=True)
class BenchConfig:
    rounds: int
    warmup: int
    duration_s: float
    tmp_dir: Path
    evidence_dir: Path
    self_path: Path
    child_timeout_s: float
    commit: str
    platform_name: str

    def header(self, scenario: str, round_no: int) -> dict[str, Any]:
        return {"round": round_no, "scenario": scenario, "commit": self.commit,
                "platform": self.platform_name}

    def sample(self, scenario: str, round_no: int, index: int, **values: Any) -> dict[str, Any]:
        return make_sample(round_no=round_no, scenario=scenario, commit=self.commit,
                           platform_name=self.platform_name, sample_index=index, **values)


def percentile(values: list[float], fraction: float) -> float | None:
    """Ascending ``ceil(fraction * n)``-th value; the parent design's P95 rule."""
    if not values:
        return None
    if not 0.0 < fraction <= 1.0:
        raise ValueError("fraction must be in (0, 1]")
    return sorted(values)[max(0, math.ceil(fraction * len(values)) - 1)]


def make_sample(
    *,
    round_no: int,
    scenario: str,
    commit: str,
    platform_name: str,
    sample_index: int,
    latency_ms: float = 0.0,
    valid_bytes: int = 0,
    elapsed_s: float = 0.0,
    success_count: int = 1,
    failure_count: int = 0,
    detail: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    sample: dict[str, Any] = {
        "round": round_no, "scenario": scenario, "commit": commit,
        "platform": platform_name, "sample_index": sample_index,
        "latency_ms": round(float(latency_ms), 3), "valid_bytes": int(valid_bytes),
        "elapsed_s": round(float(elapsed_s), 4), "success_count": int(success_count),
        "failure_count": int(failure_count),
    }
    if detail:
        sample["detail"] = detail
    sample.update(extra)
    return sample


def _series(samples: list[dict[str, Any]]) -> dict[str, float | None]:
    values = [float(s["latency_ms"]) for s in samples]
    return {"p50": percentile(values, 0.5), "p95": percentile(values, 0.95),
            "max": max(values) if values else None}


def _rate(byte_count: int, elapsed_s: float) -> float | None:
    return round(byte_count / elapsed_s, 1) if byte_count > 0 and elapsed_s > 0 else None


def _kind(sample: dict[str, Any]) -> Any:
    return (sample.get("detail") or {}).get("kind")


def _direction(samples: list[dict[str, Any]], byte_key: str,
               elapsed_key: str) -> tuple[int, float]:
    byte_count = sum(int((s.get("detail") or {}).get(byte_key, 0)) for s in samples)
    elapsed = sum(float((s.get("detail") or {}).get(elapsed_key, 0.0)) for s in samples)
    return byte_count, elapsed


def scenario_stats(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate one scenario; heartbeat and whole-window rows never enter latency."""
    primary = [s for s in samples if _kind(s) not in ("heartbeat", "metrics")]
    beats = [s for s in samples if _kind(s) == "heartbeat"]
    timed = [s for s in primary if _kind(s) not in UNTIMED_KINDS]
    valid_bytes = sum(int(s["valid_bytes"]) for s in primary)
    elapsed_s = sum(float(s["elapsed_s"]) for s in primary)
    download_bytes, download_s = _direction(primary, "download_bytes", "download_elapsed_s")
    upload_bytes, upload_s = _direction(primary, "upload_bytes", "upload_elapsed_s")
    return {
        "sample_count": len(samples), "primary_sample_count": len(primary),
        "heartbeat_sample_count": len(beats),
        "latency_ms": _series(timed), "heartbeat_ms": _series(beats),
        "valid_bytes": valid_bytes, "elapsed_s": round(elapsed_s, 4),
        "throughput_bytes_per_s": _rate(valid_bytes, elapsed_s),
        "download_valid_bytes": download_bytes, "download_elapsed_s": round(download_s, 4),
        "upload_valid_bytes": upload_bytes, "upload_elapsed_s": round(upload_s, 4),
        "throughput_download_bytes_per_s": _rate(download_bytes, download_s),
        "throughput_upload_bytes_per_s": _rate(upload_bytes, upload_s),
        "success_count": sum(int(s["success_count"]) for s in primary),
        "failure_count": sum(int(s["failure_count"]) for s in primary),
        "failure_sample_indexes": [s["sample_index"] for s in primary if s["failure_count"]],
    }


def pause_ms(stats: dict[str, Any]) -> float:
    """Longest UI stall: heartbeat max when present, else timed action latency max."""
    heartbeat = stats["heartbeat_ms"]["max"]
    if heartbeat is not None:
        return float(heartbeat)
    return float(stats["latency_ms"]["max"] or 0.0)


def over_target(scenario: str, stats: dict[str, Any]) -> bool | None:
    if scenario not in SCENARIO_TARGETS:
        return None
    group, field = METRIC_KEYS[SCENARIO_TARGETS[scenario][0]]
    value = stats[group][field]
    return None if value is None else value > SCENARIO_TARGETS[scenario][1]


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8")


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Parse a streamed sample file; a missing file reads as no samples."""
    if not path.exists():
        return []
    return [row for line in path.read_text(encoding="utf-8").splitlines()
            if line and isinstance(row := json.loads(line), dict)]


from benchmark_childio import (  # noqa: E402,F401 - re-exported
    ChildSampler,
    count_paints,
    run_child,
)


def summarize(cfg: BenchConfig, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-round statistics plus run aggregates for ``benchmark-summary.json``."""
    per_round: dict[str, dict[str, Any]] = {}
    overall: dict[str, Any] = {}
    for scenario in SCENARIOS:
        own = [row for row in rows if row["scenario"] == scenario]
        per_round[scenario] = {}
        for rnd in range(1, cfg.rounds + 1):
            rr = [r for r in own if r["round"] == rnd]
            stats = scenario_stats(rr)
            stats["over_target"] = over_target(scenario, stats)
            stats["max_pause_ms"] = pause_ms(stats)
            stats.update(benchmark_metrics.round_metrics(rr))
            per_round[scenario][str(rnd)] = stats
        stats = scenario_stats(own)
        stats["over_target_rounds"] = [
            n for n in range(1, cfg.rounds + 1) if per_round[scenario][str(n)]["over_target"]]
        stats["timeout_rounds"] = sorted(
            {r["round"] for r in own if (r.get("detail") or {}).get("timed_out")})
        overall[scenario] = stats
    return {
        "environment": benchmark_env.environment_info(cfg.commit),
        "metric_definitions": benchmark_metrics.METRIC_DEFINITIONS,
        "adaptation_points": sorted(benchmark_metrics.ADAPTATION_POINTS),
        "load_isolation": benchmark_metrics.load_isolation(),
        "conditions": {"rounds": cfg.rounds, "warmup": cfg.warmup, "duration_s": cfg.duration_s,
                       "child_timeout_s": cfg.child_timeout_s,
                       "tenk_child_timeout_s": cfg.child_timeout_s * 2,
                       "scenarios": list(SCENARIOS)},
        "targets": {n: {"metric": m, "value_ms": v, "source": s}
                    for n, (m, v, s) in SCENARIO_TARGETS.items()},
        "per_round": per_round, "overall": overall,
        "tenk_rows_timeout_samples": sum(
            1 for r in rows if r["scenario"] == "tenk-rows"
            and (r.get("detail") or {}).get("timed_out")),
    }


def git_commit() -> str:
    """Current HEAD hash, or ``unknown`` outside a repository."""
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=False, timeout=10).stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def stream_result(args: Any, rows: list[dict[str, Any]], payload: dict[str, Any]) -> dict:
    """Persist streamed child samples and return the child's result payload."""
    if args.samples:
        write_jsonl(Path(args.samples), rows)
    return {"streamed": True, "samples": len(rows), **payload}
