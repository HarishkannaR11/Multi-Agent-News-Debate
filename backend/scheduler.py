import re
from langsmith import tracing_context
from .services.langsmith_service import trace_run
from .services.metrics import metrics

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .config import settings
from datetime import date
from .services.redis_service import _pool, edition
from .services.redis_service import save_debate

_scheduler = AsyncIOScheduler()


def _slugify(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:60] or "topic"


async def run_daily_debate() -> None:
    # Disable automatic graph payload capture. Explicit spans contain metadata only.
    with tracing_context(enabled=False), trace_run("daily", ["scheduler"], "workflow"):
        await _generate()


async def _generate():
    day = date.today().isoformat()
    lock = _pool.lock(f"generation:{day}", timeout=1800, blocking=False)
    if not await lock.acquire():
        metrics.event("generation_locked")
        return
    progress = f"progress:{day}"
    try:
        if await edition(day):
            metrics.event("already_published")
            return
        metrics.event("generation_started")
        await _pool.set(progress, "fetching", ex=1800)
        from .graph.graph import build_graph
        graph = build_graph()
        async for state in graph.astream({"date": day, "arguments": {}}, stream_mode="values"):
            if state.get("status") in ("debating", "rebuttal"):
                await _pool.set(progress, state["status"], ex=1800)
        if state.get("status") != "done" or not state.get("guardrail_output_pass"):
            raise RuntimeError("Incomplete edition")
        if await lock.owned() and not await edition(day):
            await save_debate(day, _slugify(state["topic"]), state)
            metrics.event("published")
            await _pool.delete(progress)
        else:
            metrics.event("publication_skipped")
    except Exception:
        metrics.event("generation_failed")
        await _pool.set(progress, "failed", ex=1800)
        raise RuntimeError("Daily generation failed") from None
    finally:
        if await lock.owned():
            await lock.release()


def start_scheduler() -> None:
    _scheduler.add_job(
        run_daily_debate,
        "cron",
        hour=settings.SCHEDULER_HOUR,
        minute=settings.SCHEDULER_MINUTE,
        id="daily_news_debate",
        replace_existing=True,
    )
    _scheduler.start()


if __name__ == "__main__":
    import asyncio
    asyncio.run(run_daily_debate())
