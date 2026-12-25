"""Metrics with a Prometheus-flavoured text exposition format.

No exporter, no dependencies: a ledger's operators need five numbers, and the
point is that they exist and are wired to the real code paths, not that they sit
behind a vendor SDK.

    from recon_stack.ops import metrics
    metrics.inc("ledger_journal_posted_total")
    metrics.observe("recon_seconds", 0.42, level="L2")
    print(metrics.render())
"""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict
from contextlib import contextmanager

_lock = threading.Lock()
_counters: dict[tuple, float] = defaultdict(float)
_observations: dict[tuple, list[float]] = defaultdict(list)
_gauges: dict[tuple, float] = defaultdict(float)
MAX_SAMPLES = 5000


def _key(name: str, labels: dict | None) -> tuple:
    if not labels:
        return (name, ())
    return (name, tuple(sorted((str(k), str(v)) for k, v in labels.items())))


def _fmt_key(key: tuple) -> str:
    name, labels = key
    if not labels:
        return name
    inner = ",".join(f'{k}="{v}"' for k, v in labels)
    return f"{name}{{{inner}}}"


def inc(name: str, value: float = 1, **labels) -> None:
    with _lock:
        _counters[_key(name, labels)] += value


def gauge(name: str, value: float, **labels) -> None:
    with _lock:
        _gauges[_key(name, labels)] = value


def observe(name: str, value: float, **labels) -> None:
    with _lock:
        bucket = _observations[_key(name, labels)]
        bucket.append(float(value))
        if len(bucket) > MAX_SAMPLES:
            del bucket[: len(bucket) - MAX_SAMPLES]


@contextmanager
def timer(name: str, **labels):
    start = time.perf_counter()
    try:
        yield
    finally:
        observe(name, time.perf_counter() - start, **labels)


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[idx]


def snapshot() -> dict:
    with _lock:
        return {
            "counters": {_fmt_key(k): v for k, v in sorted(_counters.items())},
            "gauges": {_fmt_key(k): v for k, v in sorted(_gauges.items())},
            "observations": {
                _fmt_key(k): {"count": len(v), "p50": _percentile(v, 0.5), "p95": _percentile(v, 0.95),
                              "max": max(v) if v else 0.0}
                for k, v in sorted(_observations.items())
            },
        }


def render() -> str:
    with _lock:
        lines = ["# TYPE ledger counters and gauges (text exposition)"]
        for key, value in sorted(_counters.items()):
            lines.append(f"{_fmt_key(key)} {value:g}")
        for key, value in sorted(_gauges.items()):
            lines.append(f"{_fmt_key(key)} {value:g}")
        for key, values in sorted(_observations.items()):
            name = _fmt_key(key)
            lines.append(f"{name}_count {len(values)}")
            lines.append(f"{name}_p50 {_percentile(values, 0.5):.6f}")
            lines.append(f"{name}_p95 {_percentile(values, 0.95):.6f}")
            lines.append(f"{name}_max {max(values) if values else 0:.6f}")
        return "\n".join(lines) + "\n"


def reset() -> None:
    with _lock:
        _counters.clear()
        _observations.clear()
        _gauges.clear()


__all__ = ["inc", "gauge", "observe", "timer", "snapshot", "render", "reset"]
