import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"] = "false"
os.environ.setdefault("GROQ_API_KEY", "offline")

from fastapi.testclient import TestClient
from backend.main import app
from backend.graph.graph import build_graph
from backend.graph.nodes import agents, fetcher, rebuttal
from backend.graph.validation import validate
from backend import scheduler

ID = "2026-01-01:budget"
ARTICLE = {"title": "City budget proposal", "url": "https://example.org/news"}


class Workflow(unittest.TestCase):
    def setUp(self):
        for target in ("agents", "moderator", "extractor", "rebuttal"):
            self.enterContext(patch(f"backend.graph.nodes.{target}.checked", side_effect=str))
        self.enterContext(patch.object(fetcher, "_fetch_newsapi", return_value=[ARTICLE]))
        self.enterContext(patch.object(fetcher, "_fetch_gnews", return_value=[]))
        self.guard = self.enterContext(patch.object(fetcher, "check_article", side_effect=str))
        self.model = self.enterContext(patch.object(agents.llm, "invoke", return_value="analysis"))
        self.graph = build_graph()

    def test_rounds(self):
        result = self.graph.invoke({"date": "2026-01-01", "arguments": {}})
        self.assertEqual(set(result["arguments"]), set(agents.PERSONAS))
        self.assertEqual(set(result["rebuttals"]), set(agents.PERSONAS))
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.model.call_count, 13)
        for key in ("left", "right", "geopolitical", "economist"):
            self.assertIn(key, self.model.call_args_list[5].kwargs["user"])

    def test_block_article(self):
        self.guard.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.graph.invoke({"arguments": {}})
        self.model.assert_not_called()

    def test_retries_stop(self):
        rebuttal.checked.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.graph.invoke({"arguments": {}})
        self.assertEqual(rebuttal.checked.call_count, 3)

    def test_redaction(self):
        guard = MagicMock()
        guard.validate.return_value = SimpleNamespace(validation_passed=True, validated_output="fixed")
        self.assertEqual(validate(guard, "raw"), "fixed")


class Routes(unittest.TestCase):
    client = TestClient(app)

    def test_invalid_id(self):
        self.assertEqual(self.client.get("/api/debate/2026-01-01").status_code, 422)
        self.assertEqual(self.client.post("/api/opinion/" + ID, json={"opinion": "  "}).status_code, 422)

    @patch("backend.routers.debate.get_debate", new_callable=AsyncMock)
    def test_archive(self, get):
        get.return_value = {"arguments": {}, "rebuttals": {"left": "saved"}, "status": "done"}
        with self.client.websocket_connect("/ws/debate/" + ID) as ws:
            self.assertEqual(ws.receive_json()["rebuttals"]["left"], "saved")
        self.assertEqual(self.client.get("/api/debate/" + ID).json()["id"], ID)
        get.assert_awaited_with("2026-01-01", "budget")

    @patch("backend.routers.opinion.allow_opinion", return_value=False)
    @patch("backend.routers.opinion.get_debate", return_value={"status": "done"})
    def test_limits(self, *_):
        self.assertEqual(self.client.post("/api/opinion/" + ID, json={"opinion": "hello"}).status_code, 429)


    def test_guest_isolation(self):
        from backend.routers import opinion
        pool = AsyncMock()
        sessions = {}
        pool.set.side_effect = lambda k, v, **kw: sessions.update({k: v})
        pool.get.side_effect = sessions.get
        self.enterContext(patch.object(opinion, "_pool", pool))
        self.enterContext(patch.object(opinion, "get_debate", return_value={"status": "done"}))
        self.enterContext(patch.object(opinion, "allow_opinion", return_value=True))
        self.enterContext(patch.object(opinion, "checked", return_value="clean"))
        self.enterContext(patch.object(opinion, "handle_opinion", return_value={
            "mode": "EXPAND", "response": "reply", "followup": "why?"}))
        save = self.enterContext(patch.object(opinion, "append_opinion"))
        a, b = TestClient(app), TestClient(app)
        for client in (a, a, b):
            result = client.post("/api/opinion/" + ID, json={"user_id": "guest", "opinion": "raw"})
            self.assertEqual(result.json()["user_opinion"], "clean")
        first, second, third = [call.args[2] for call in save.await_args_list]
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertNotEqual(first, "guest")


class Daily(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate(self):
        with patch.object(scheduler, "_pool", new_callable=MagicMock) as pool, patch("backend.graph.graph.build_graph") as graph:
            pool.lock.return_value = AsyncMock()
            pool.lock.return_value.acquire.return_value = False
            await scheduler.run_daily_debate()
            graph.assert_not_called()

    async def test_publish_once(self):
        async def states(*args, **kwargs):
            yield {"topic": "City Budget", "status": "done", "guardrail_output_pass": True}

        pool = MagicMock()
        pool.lock.return_value = AsyncMock()
        pool.set = pool.delete = AsyncMock()
        self.enterContext(patch.object(scheduler, "_pool", pool))
        self.enterContext(patch.object(scheduler, "edition", side_effect=[None, None, {"id": ID}]))
        save = self.enterContext(patch.object(scheduler, "save_debate"))
        graph = self.enterContext(patch("backend.graph.graph.build_graph"))
        graph.return_value.astream = states
        await scheduler.run_daily_debate()
        await scheduler.run_daily_debate()
        save.assert_awaited_once()
        self.assertEqual(save.await_args.args[1], "city-budget")
        graph.assert_called_once()


@unittest.skipUnless(os.getenv("TEST_REDIS_URL"), "Requires a disposable Redis database")
class Storage(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip(self):
        from backend.services import redis_service as db
        from secrets import token_hex
        day = "test-" + token_hex(8)
        pool = db.redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
        self.enterContext(patch.object(db, "_pool", pool))
        try:
            await db.save_debate(day, "budget", {"topic": "Budget", "rebuttals": {"left": "saved"}})
            item = await db.edition(day)
            self.assertEqual(item["rebuttals"]["left"], "saved")
            self.assertEqual((await db.list_debates(f"debate:{day}:*"))[0]["id"], item["id"])
            self.assertEqual(await pool.ttl(f"debate:{day}:budget"), -1)
            for _ in range(5):
                self.assertTrue(await db.allow_opinion(day))
            self.assertFalse(await db.allow_opinion(day))
        finally:
            await pool.delete(f"debate:{day}:budget", f"edition:{day}", f"rate:opinion:{day}")
            await pool.aclose()
