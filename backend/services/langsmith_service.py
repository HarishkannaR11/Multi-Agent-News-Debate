"""Export explicit metadata-only spans. Never send prompts or exception messages."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from os import getenv
from time import perf_counter
from uuid import UUID

from .metrics import metrics, _trace, correlation

_parent = ContextVar("counterpoint_parent", default=None)


def enabled():
    flag = getenv("LANGSMITH_TRACING", getenv("LANGCHAIN_TRACING_V2", "false"))
    return flag.lower() in ("true", "1") and bool(
        getenv("LANGSMITH_API_KEY") or getenv("LANGCHAIN_API_KEY"))


def _start(name, tags, kind):
    from langsmith.run_trees import RunTree
    parent = _parent.get()
    fields = dict(name=name, tags=tags, inputs={}, run_type="llm" if kind == "llm" else "chain")
    if parent:
        run = parent.create_child(**fields)
    else:
        project = getenv("LANGSMITH_PROJECT") or getenv("LANGCHAIN_PROJECT", "news-debate-system")
        run = RunTree(**fields, project_name=project, id=UUID(_trace.get()))
    run.post()
    return run


@contextmanager
def trace_run(name, tags, kind="node"):
    if not _trace.get():
        with correlation(), trace_run(name, tags, kind) as details:
            yield details
        return
    run = None
    if enabled():
        try:
            run = _start(name, tags, kind)
        except Exception:
            metrics.event("trace_export_errors")
    token = _parent.set(run or _parent.get())
    start = perf_counter()
    error = ""
    details = {}
    try:
        yield details
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        _parent.reset(token)
        usage = details.get("usage_metadata")
        metrics.finish(kind, name, perf_counter() - start, error, usage)
        if run:
            try:
                run.end(outputs=details, error=error or None)
                run.patch()
            except Exception:
                metrics.event("trace_export_errors")


def observed(name, kind="node"):
    def wrap(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            with trace_run(name, [kind], kind):
                return fn(*args, **kwargs)
        return call
    return wrap
