import json

import redis.asyncio as redis

from ..config import settings

from .metrics import metrics, measure


class MonitoredRedis(redis.Redis):
    async def execute_command(self, *args, **kwargs):
        command = str(args[0]).upper()
        if command not in {"HGETALL", "GET", "SET", "DEL", "SCAN", "EVAL", "EVALSHA",
                            "SCRIPT LOAD", "LRANGE", "PING", "PTTL"}:
            command = "OTHER"
        with measure("redis", command):
            return await super().execute_command(*args, **kwargs)


async def execute_batch(pipe):
    with measure("redis", "PIPELINE"):
        return await pipe.execute()


_pool = MonitoredRedis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=3, socket_timeout=5)


def _debate_key(date: str, topic_slug: str) -> str:
    return f"debate:{date}:{topic_slug}"


def _opinions_key(date: str, topic_slug: str, user_id: str) -> str:
    return f"opinions:{date}:{topic_slug}:{user_id}"


async def save_debate(date: str, topic_slug: str, state: dict) -> None:
    key = _debate_key(date, topic_slug)
    pipe = _pool.pipeline()
    pipe.hset(key, mapping={
        "sources": json.dumps(state.get("sources", [])),
        "status": state.get("status", ""),
        "topic": state.get("topic", ""),
        "news_context": state.get("news_context", ""),
        "verdict": state.get("verdict", ""),
        "arguments": json.dumps(state.get("arguments", {})),
        "rebuttals": json.dumps(state.get("rebuttals", {})),
        "bias_scores": json.dumps(state.get("bias_scores", {})),
    })
    pipe.persist(key)
    pipe.set(f"edition:{date}", topic_slug)
    await execute_batch(pipe)


async def get_debate(date: str, topic_slug: str) -> dict | None:
    key = _debate_key(date, topic_slug)
    data = await _pool.hgetall(key)
    metrics.event("debate_hit" if data else "debate_miss")
    if not data:
        return None
    return {
        "date": date,
        "sources": json.loads(data.get("sources", "[]")),
        "status": data.get("status", ""),
        "topic": data.get("topic", ""),
        "news_context": data.get("news_context", ""),
        "verdict": data.get("verdict", ""),
        "arguments": json.loads(data.get("arguments", "{}")),
        "rebuttals": json.loads(data.get("rebuttals", "{}")),
        "bias_scores": json.loads(data.get("bias_scores", "{}")),
    }


async def list_debates(pattern: str = "debate:*") -> list[dict]:
    keys = [key async for key in _pool.scan_iter(match=pattern)]
    result = []
    for offset in range(0, len(keys), 100):
        batch = keys[offset:offset + 100]
        pipe = _pool.pipeline(transaction=False)
        for key in batch:
            pipe.hmget(key, ["topic", "verdict"])
        for key, (topic, verdict) in zip(batch, await execute_batch(pipe)):
            if topic:
                _, day, slug = key.split(":", 2)
                result.append({"id": f"{day}:{slug}", "date": day,
                               "topic": topic, "verdict": verdict or ""})
    return sorted(result, key=lambda d: d["id"], reverse=True)


async def append_opinion(date: str, topic_slug: str, user_id: str, entry: dict) -> None:
    key = _opinions_key(date, topic_slug, user_id)
    pipe = _pool.pipeline()
    pipe.rpush(key, json.dumps(entry))
    pipe.expire(key, settings.OPINION_TTL_SECONDS)
    await execute_batch(pipe)


async def get_opinions(date: str, topic_slug: str, user_id: str) -> list[dict]:
    key = _opinions_key(date, topic_slug, user_id)
    raw = await _pool.lrange(key, 0, -1)
    return [json.loads(item) for item in raw]


async def edition(day: str):
    slug = await _pool.get(f"edition:{day}")
    if not slug:
        # Older installations have only the debate hash.
        async for key in _pool.scan_iter(match=f"debate:{day}:*"):
            slug = key.split(":", 2)[2]
            break
    if slug:
        data = await get_debate(day, slug)
        if data:
            return {"id": f"{day}:{slug}", **data}


async def allow_opinion(client: str) -> bool:
    count = await _pool.eval("""
        local n = redis.call('INCR', KEYS[1])
        if n == 1 then redis.call('EXPIRE', KEYS[1], 60) end
        return n
    """, 1, f"rate:opinion:{client}")
    return count <= 5
