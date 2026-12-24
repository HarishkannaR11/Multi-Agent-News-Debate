"""Process-local metrics. Labels must be application constants, never request data."""
import json
import logging
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from math import ceil, isfinite
from os import getenv
from threading import Lock
from time import perf_counter
from typing import Any, cast
from uuid import uuid4

_trace = ContextVar("correlation", default="")
_limits = (.005, .025, .1, .25, .5, 1, 2.5, 5, 10, 30, 60, 300)


def rate(key):
    try:
        value = float(getenv(key, ""))
        if isfinite(value) and 0 <= value <= 1_000_000:
            return value
    except ValueError:
        pass
    return None


def pricing(fast=False):
    prefix = "GROQ_FAST_" if fast else "GROQ_"
    return rate(prefix + "INPUT_USD_PER_MILLION"), rate(prefix + "OUTPUT_USD_PER_MILLION")


class Registry:
    def __init__(self):
        self.lock = Lock()
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: Counter[str] = Counter(generation_failed=0, generation_started=0, published=0)
        self.recent: deque[dict[str, Any]] = deque(maxlen=60)
        self.started = datetime.now(UTC).isoformat()

    def event(self, name, amount=1):
        with self.lock:
            self.events[name] += amount

    def usage(self, usage, *, fast=False):
        values = [getattr(usage, k, None) for k in ("prompt_tokens", "completion_tokens")]
        if not all(type(n) is int and n >= 0 for n in values):
            self.event("usage_missing")
            return {}
        prompt, completion = cast(list[int], values)
        data = dict(input_tokens=prompt, output_tokens=completion, total_tokens=prompt + completion)
        a, b = pricing(fast)
        if a is not None and b is not None:
            data["total_cost"] = (prompt * a + completion * b) / 1_000_000
        else:
            self.event("unpriced_calls")
        return data

    def finish(self, kind, name, seconds, error="", usage=None, status=""):
        if error or kind in ("workflow", "api", "socket"):
            logging.getLogger("uvicorn.error").info(json.dumps({
                "component": kind, "operation": name, "request_id": _trace.get(),
                "duration_ms": round(1000 * seconds, 2), "status": status,
                "error_type": error,
            }))
        with self.lock:
            row = self.rows.setdefault((kind, name), {
                "kind": kind, "name": name, "calls": 0, "errors": 0,
                "seconds": 0, "samples": deque(maxlen=256),
                "buckets": [0] * len(_limits), "input_tokens": 0, "output_tokens": 0,
                "total_cost": 0, "priced": 0,
            })
            row["calls"] += 1
            row["errors"] += int(bool(error))
            row["seconds"] += seconds
            row["samples"].append(seconds)
            for i, limit in enumerate(_limits):
                if seconds <= limit:
                    row["buckets"][i] += 1
            if usage:
                for key in ("input_tokens", "output_tokens", "total_cost"):
                    row[key] += usage.get(key, 0)
                row["priced"] += int("total_cost" in usage)
            if error or kind in ("workflow", "api", "llm", "socket"):
                self.recent.appendleft(dict(time=datetime.now(UTC).isoformat(),
                    kind=kind, name=name, ms=round(seconds * 1000, 1),
                    outcome=error or status or "ok", trace=_trace.get()))

    def snapshot(self):
        with self.lock:
            rows = []
            for row in self.rows.values():
                samples = sorted(row["samples"])
                item = {k: v for k, v in row.items() if k != "samples"}
                item["buckets"] = row["buckets"].copy()
                item["p95_ms"] = round(1000 * samples[ceil(len(samples) * .95) - 1], 2)
                rows.append(item)
            return dict(started=self.started, rows=rows, events=dict(self.events),
                        recent=list(self.recent))


metrics = Registry()


@contextmanager
def correlation():
    token = _trace.set(str(uuid4()))
    try:
        yield _trace.get()
    finally:
        _trace.reset(token)


@contextmanager
def measure(kind, name):
    start = perf_counter()
    error = ""
    try:
        yield
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        metrics.finish(kind, name, perf_counter() - start, error)


def prometheus(data):
    for key, count in data["events"].items():
        yield f'counterpoint_events_total{{event="{key}"}} {count}'
    for row in data["rows"]:
        labels = f'kind="{row["kind"]}",operation="{row["name"]}"'
        for key in ("calls", "errors", "input_tokens", "output_tokens", "total_cost", "priced"):
            if key not in ("calls", "errors") and row["kind"] != "llm":
                continue
            if key == "total_cost" and not row["priced"]:
                continue
            metric = "estimated_usd" if key == "total_cost" else key
            yield f'counterpoint_{metric}_total{{{labels}}} {row[key]}'
        prefix = "counterpoint_duration_seconds"
        for limit, count in zip(_limits, row["buckets"], strict=True):
            yield f'{prefix}_bucket{{{labels},le="{limit}"}} {count}'
        yield f'{prefix}_bucket{{{labels},le="+Inf"}} {row["calls"]}'
        yield f'{prefix}_sum{{{labels}}} {row["seconds"]}'
        yield f'{prefix}_count{{{labels}}} {row["calls"]}'
