"""Compatibility checks for daily editions and guest threads."""
import os
from secrets import token_hex
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.graph.nodes import fetcher
from backend.main import app
from backend.routers import opinion


def test_related_sources(monkeypatch):
    articles = [{"title": "Council approves transit budget", "url": f"https://{host}/news", "content": host}
                for host in ("a.example", "b.example", "a.example")]
    monkeypatch.setattr(fetcher, "_candidates", lambda seen: articles)
    result = fetcher.fetch_news_node({})
    assert [item["publisher"] for item in result["sources"]] == ["a.example", "b.example"]
    assert result["source_url"] == articles[0]["url"]
    assert "[S2]" in result["news_context"]


@pytest.mark.parametrize("returns_bytes", [False, True])
def test_guest_isolation(monkeypatch, returns_bytes):
    sessions = {}
    redis = AsyncMock()
    redis.set.side_effect = lambda key, value, **kw: sessions.update({key: value})

    def get_session(key):
        value = sessions.get(key)
        return value.encode() if returns_bytes and value is not None else value

    redis.get.side_effect = get_session
    monkeypatch.setattr(opinion, "get_redis", lambda: redis)
    monkeypatch.setattr(opinion, "_load", AsyncMock(return_value=("id", "2026-01-01", "budget", {})))
    monkeypatch.setattr("backend.routers.deps.rate_limit_allow", AsyncMock(return_value=True))
    monkeypatch.setattr(opinion, "handle_opinion", lambda *args: {
        "mode": "EXPAND", "response": "reply", "followup": "why?"})
    with patch.object(opinion, "append_opinion") as save:
        a, b = TestClient(app), TestClient(app)
        for client in (a, a, b):
            result = client.post("/api/opinion/latest", json={"opinion": "hello"})
            assert result.status_code == 200
        first, second, third = [call.args[2] for call in save.await_args_list]
        assert first == second and first != third and first != "guest"


@pytest.mark.skipif(not os.getenv("TEST_REDIS_URL"), reason="Requires a disposable Redis database")
async def test_real_storage(monkeypatch):
    from backend.services import redis_service as db

    suffix = token_hex(8)
    day = "2026-01-01"
    client = db.MonitoredRedis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    monkeypatch.setattr(db, "_redis", client)
    monkeypatch.setattr(db, "INDEX_KEY", "test-index:" + suffix)
    monkeypatch.setattr(db.settings, "DAILY_TTL_SECONDS", 0)
    key = f"debate:{day}:{suffix}"
    try:
        debate_id = await db.save_debate(day, suffix, {"topic": "Budget", "rebuttals": {"left": "saved"}})
        item = await db.get_debate(day, suffix)
        assert item and item["rebuttals"]["left"] == "saved"
        assert (await db.list_debates())[0]["id"] == debate_id
        assert await client.ttl(key) == -1
        for _ in range(5):
            assert await db.rate_limit_allow(suffix, 5, 60)
        assert not await db.rate_limit_allow(suffix, 5, 60)
    finally:
        await client.delete(key, db.INDEX_KEY, f"rate:{suffix}")
        await client.aclose()


def test_pending_daily_websocket():
    store = AsyncMock()
    store.get.return_value = None
    with patch("backend.routers.ws.get_redis", return_value=store), patch(
        "backend.routers.ws.resolve_debate_id", return_value=None
    ), TestClient(app).websocket_connect("/ws/debate/today") as ws:
        assert ws.receive_json() == {"status": "pending"}


def test_replay_keeps_second_round():
    debate = {"topic": "Budget", "arguments": {"left": "one"}, "rebuttals": {"left": "two"},
              "verdict": "summary", "bias_scores": {}, "crossfire": {"left": "three"}, "focus": "cost"}
    with patch("backend.routers.ws.resolve_debate_id", return_value="2026-01-01:budget"), patch(
        "backend.routers.ws.get_debate", return_value=debate
    ), TestClient(app).websocket_connect("/ws/debate/latest") as ws:
        events = [ws.receive_json() for _ in range(3)]
    assert [event["status"] for event in events] == ["debating", "rebuttal", "done"]
    assert events[-1]["crossfire"] == debate["crossfire"]


def test_fast_model_has_separate_price(monkeypatch):
    from types import SimpleNamespace

    from backend.services.metrics import Registry

    monkeypatch.setenv("GROQ_FAST_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("GROQ_FAST_OUTPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("GROQ_INPUT_USD_PER_MILLION", "4")
    monkeypatch.setenv("GROQ_OUTPUT_USD_PER_MILLION", "6")
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
    registry = Registry()
    assert registry.usage(usage, fast=True)["total_cost"] == pytest.approx(.0002)
    assert registry.usage(usage)["total_cost"] == pytest.approx(.0007)
