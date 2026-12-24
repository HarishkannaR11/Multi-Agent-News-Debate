"""Export explicit metadata-only spans. Never send prompts or exception messages."""
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import wraps
from inspect import iscoroutinefunction
from os import getenv
from time import perf_counter
from typing import Any
from uuid import UUID

from .metrics import _trace, correlation, metrics

_operation = ContextVar("operation", default="other")
_parent: ContextVar[Any] = ContextVar("counterpoint_parent", default=None)


def enabled():
    flag = getenv("LANGSMITH_TRACING", getenv("LANGCHAIN_TRACING_V2", "false"))
    return flag.lower() in ("true", "1") and bool(
        getenv("LANGSMITH_API_KEY") or getenv("LANGCHAIN_API_KEY"))


def _start(name, tags, kind):
    from langsmith.run_trees import RunTree
    parent = _parent.get()
    fields: dict[str, Any] = dict(name=name, tags=tags, inputs={}, run_type="llm" if kind == "llm" else "chain")
    if parent:
        run = parent.create_child(**fields)
    else:
        project = getenv("LANGSMITH_PROJECT") or getenv("LANGCHAIN_PROJECT", "counterpoint")
        run = RunTree(**fields, project_name=project, id=UUID(_trace.get()))
    run.post()
    return run


@contextmanager
def trace_run(name, tags, kind="node"):
    if not _trace.get():
        with correlation(), trace_run(name, tags, kind) as nested_details:
            yield nested_details
        return
    run = None
    if enabled():
        try:
            run = _start(name, tags, kind)
        except Exception:
            metrics.event("trace_export_errors")
    operation = _operation.set(name)
    token = _parent.set(run or _parent.get())
    start = perf_counter()
    error = ""
    details: dict[str, Any] = {}
    try:
        yield details
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        _parent.reset(token)
        _operation.reset(operation)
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
        if iscoroutinefunction(fn):
            @wraps(fn)
            async def async_call(*args, **kwargs):
                with trace_run(name, [kind], kind):
                    return await fn(*args, **kwargs)
            return async_call

        @wraps(fn)
        def call(*args, **kwargs):
            with trace_run(name, [kind], kind):
                return fn(*args, **kwargs)
        return call
    return wrap


def current_operation():
    return _operation.get()


def parallel_drafts(pool, generate, keys, state):
    # Each thread needs its own copy of the parent workflow and correlation ID.
    def draft(key):
        token = _operation.set(f"{current_operation()}.{key}")
        try:
            return generate(key, state)
        finally:
            _operation.reset(token)

    futures = {key: pool.submit(copy_context().run, draft, key) for key in keys}
    return {key: future.result() for key, future in futures.items()}
