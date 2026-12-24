import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from langsmith.run_trees import RunTree
from redis.exceptions import ConnectionError as RedisConnectionError

from backend.config import llm, settings
from backend.main import app
from backend.services.langsmith_service import trace_run
from backend.services.metrics import Registry, metrics, prometheus
from backend.services.redis_service import MonitoredRedis, get_redis

AUTH = ("admin", "test-only-password-123")


class Monitoring(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OBSERVABILITY_PASSWORD=AUTH[1]))
        self.client = TestClient(app)

    def test_access(self):
        for path in ("/metrics", "/observability", "/observability/data"):
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, auth=("admin", "wrong")).status_code, 401)
            result = self.client.get(path, auth=AUTH)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["cache-control"], "no-store")
        with patch.dict(os.environ, OBSERVABILITY_PASSWORD=""):
            self.assertEqual(self.client.get("/metrics", auth=AUTH).status_code, 404)

    def test_privacy(self):
        with patch("backend.routers.deps.rate_limit_allow", return_value=True):
            response = self.client.post("/api/opinion/secret-path", json={"opinion": "", "user_id": "secret-opinion"})
        self.assertEqual(response.status_code, 422)
        snapshot = self.client.get("/observability/data", auth=AUTH)
        self.assertIn(response.headers["x-request-id"], snapshot.text)
        for private in ("secret-path", "secret-opinion", AUTH[1]):
            self.assertNotIn(private, snapshot.text)
        result = self.client.get("/metrics", auth=AUTH)
        self.assertIn("POST /api/opinion/{debate_id}", result.text)
        self.assertIn("counterpoint_duration_seconds_bucket", result.text)

    def test_price_and_usage(self):
        registry = Registry()
        sample = SimpleNamespace(prompt_tokens=100, completion_tokens=50)
        with patch.dict(os.environ, GROQ_INPUT_USD_PER_MILLION="1", GROQ_OUTPUT_USD_PER_MILLION="2"):
            usage = registry.usage(sample)
            self.assertAlmostEqual(usage["total_cost"], .0002)
            self.assertEqual(usage["total_tokens"], 150)
        with patch.dict(os.environ, GROQ_INPUT_USD_PER_MILLION="nan"):
            self.assertNotIn("total_cost", registry.usage(sample))
        self.assertEqual(registry.usage(None), {})

    def test_export_failure_does_not_retry_provider(self):
        response = SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
        with patch("backend.services.langsmith_service.enabled", return_value=True), \
                patch("backend.services.langsmith_service._start", side_effect=RuntimeError), \
                patch.object(llm, "_get_client") as client:
            request = client.return_value.chat.completions.create
            request.return_value = response
            self.assertEqual(llm.invoke("private", "private"), "ok")
            request.assert_called_once()
            request.side_effect = TimeoutError("sensitive detail")
            with self.assertRaises(TimeoutError):
                llm.invoke("private", "private")
            self.assertNotIn("sensitive detail", str(metrics.snapshot()))

    def test_nested_metadata_only(self):
        with patch("backend.services.langsmith_service.enabled", return_value=True), \
                patch.object(RunTree, "post", autospec=True) as post, \
                patch.object(RunTree, "patch", autospec=True) as sent:
            with trace_run("daily", ["scheduler"], "workflow"):
                with trace_run("left", ["node"]):
                    with trace_run("opening.left", ["groq"], "llm") as details:
                        details["usage_metadata"] = {"input_tokens": 7, "output_tokens": 5}
            self.assertEqual(post.call_count, 3)
            self.assertEqual(sent.call_count, 3)
            root, node, model = (call.args[0] for call in post.call_args_list)
            self.assertEqual(node.parent_run_id, root.id)
            self.assertEqual(model.parent_run_id, node.id)
            self.assertEqual(model.inputs, {})
            self.assertEqual(model.outputs["usage_metadata"]["input_tokens"], 7)

    def test_concurrent_counters(self):
        registry = Registry()
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda i: registry.finish("api", "GET /", .01), range(500)))
        data = registry.snapshot()
        self.assertEqual(data["rows"][0]["calls"], 500)
        self.assertEqual(len(data["recent"]), 60)
        self.assertEqual(data["rows"][0]["p95_ms"], 10)
        self.assertIn('le="+Inf"} 500', "\n".join(prometheus(data)))


class IntegrationMetrics(unittest.IsolatedAsyncioTestCase):
    async def test_redis_failure(self):
        _pool = get_redis()
        self.assertIsInstance(_pool, MonitoredRedis)
        with patch("redis.asyncio.Redis.execute_command", new_callable=AsyncMock,
                   side_effect=RedisConnectionError("private-host")):
            with self.assertRaises(RedisConnectionError):
                await _pool.get("private-key")
        rows = metrics.snapshot()["rows"]
        self.assertTrue(any(r["kind"] == "redis" and r["errors"] for r in rows))
        self.assertNotIn("private-key", str(rows))

    async def test_full_daily_trace(self):
        from backend import scheduler
        self.enterContext(patch.object(settings, "SECOND_ROUND_ENABLED", True))
        self.enterContext(patch.object(settings, "GUARDRAILS_ENABLED", False))
        self.enterContext(patch.object(settings, "DAILY_RUN_ATTEMPTS", 1))
        for name in ("acquire_daily_lock", "mark_daily_done", "release_daily_lock"):
            self.enterContext(patch.object(scheduler, name, return_value=True))
        self.enterContext(patch.object(scheduler, "recent_source_urls", return_value=[]))
        save = self.enterContext(patch.object(scheduler, "save_debate", return_value="daily"))
        self.enterContext(patch("backend.graph.nodes.fetcher._fetch_newsapi",
                                return_value=[{"title": "private-story", "content": "body", "url": "https://example.org/"}]))
        self.enterContext(patch("backend.graph.nodes.fetcher._fetch_gnews", return_value=[]))
        response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
            choices=[SimpleNamespace(message=SimpleNamespace(content="private-answer"))])
        client = self.enterContext(patch.object(llm, "_get_client"))
        def respond(**kwargs):
            system = kwargs["messages"][0]["content"]
            if "bias auditor" in system:
                return SimpleNamespace(usage=response.usage, choices=[
                    SimpleNamespace(message=SimpleNamespace(content='{"left": 0.3}'))])
            return response
        client.return_value.chat.completions.create.side_effect = respond
        self.enterContext(patch("backend.services.langsmith_service.enabled", return_value=True))
        post = self.enterContext(patch.object(RunTree, "post", autospec=True))
        self.enterContext(patch.object(RunTree, "patch", autospec=True))
        await scheduler.run_daily_debate()
        save.assert_awaited_once()
        spans = [call.args[0] for call in post.call_args_list]
        self.assertEqual(len(spans), 25)
        self.assertEqual(len({run.trace_id for run in spans}), 1)
        calls = [r for r in spans if r.run_type == "llm"]
        self.assertEqual(len(calls), 14)
        self.assertEqual(sum(r.outputs["usage_metadata"]["total_tokens"] for r in calls), 140)
        for span in spans:
            self.assertEqual(span.inputs, {})
            self.assertNotIn("private-", str(span.outputs))
