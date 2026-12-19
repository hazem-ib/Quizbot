import gzip
import json
import pathlib
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import api.index as index


HTML = pathlib.Path("public/index.html").read_text(encoding="utf-8").replace(
    "/*__QUIZBOT_LOCALES__*/null",
    json.dumps(index._LOCALES, ensure_ascii=False), 1)


class CompressionAndStaticCacheTests(unittest.TestCase):
    def test_home_is_cached_precompressed_with_etag(self):
        client = TestClient(index.app, raise_server_exceptions=False)
        first = client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers.get("content-encoding"), "gzip")
        # httpx transparently decompresses; the wire bytes are the
        # pre-compressed entry, verified directly below.
        self.assertEqual(first.text, HTML)
        entry = index._load_home_page()
        self.assertLess(len(entry["gzip"]), len(entry["raw"]) // 3)
        self.assertEqual(gzip.decompress(entry["gzip"]).decode(), HTML)
        etag = first.headers.get("etag")
        self.assertTrue(etag)
        second = client.get("/", headers={"If-None-Match": etag})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.content, b"")

    def test_gzip_middleware_registered(self):
        names = [m.cls.__name__ for m in index.app.user_middleware]
        self.assertIn("GZipMiddleware", names)


class ActorCacheTests(unittest.TestCase):
    def setUp(self):
        index._invalidate_actor_cache()

    def tearDown(self):
        index._invalidate_actor_cache()

    def test_cached_actor_skips_db(self):
        actor = {"user_id": 42, "role": "admin"}
        index._actor_cache[42] = (time.monotonic(), dict(actor))
        parsed = {"user": '{"id": 42, "first_name": "A"}'}
        with patch.object(index, "BOT_TOKEN", "test-token"), \
             patch.object(index, "init_db", return_value=None), \
             patch.object(index, "_validate_telegram_init_data", return_value=parsed), \
             patch.object(index, "PooledConn") as pooled:
            result = index.verify_actor("signed")
        self.assertEqual(result["user_id"], 42)
        pooled.assert_not_called()

    def test_invalidate_clears_entry(self):
        index._actor_cache[42] = (time.monotonic(), {"user_id": 42})
        index._invalidate_actor_cache(42)
        self.assertNotIn(42, index._actor_cache)


class FrontendPerformanceTests(unittest.TestCase):
    def test_exact_glass_kept_for_capable_devices(self):
        # iPhone/iPad/desktop rendering must be pixel-identical.
        self.assertIn("--glass-bg: rgba(30, 31, 36, 0.78);", HTML)
        self.assertIn("--glass-blur: blur(28px) saturate(160%);", HTML)
        self.assertIn("--glass-shadow: 0 12px 34px rgba(0, 0, 0, .6);", HTML)

    def test_android_fake_glass_and_perf_mode(self):
        self.assertIn("html.android", HTML)
        self.assertIn("html.perf-mode", HTML)
        self.assertIn("__quizbotPerfMode", HTML)
        self.assertIn("quizbot_perf_mode", HTML)
        self.assertIn("SM-A3", HTML)  # Galaxy A32 family detection
        # Perf mode: no shimmer sweep, no transitions, opaque glass.
        self.assertIn("html.perf-mode .skeleton-card::after", HTML)
        self.assertIn("transition: none !important", HTML)

    def test_api_cache_and_debounced_search(self):
        self.assertIn("_apiCache", HTML)
        self.assertIn("invalidateApiCache", HTML)
        self.assertIn("scheduleRenderQuestions", HTML)
        self.assertIn("scheduleRenderCollectiveQuestionOptions", HTML)
        self.assertIn("_searchText", HTML)
        self.assertIn("syncCollectiveQuestionRow", HTML)
        self.assertNotIn("collectiveQuestionsSW?.refresh()", HTML)

    def test_no_zoom_lock(self):
        self.assertNotIn("user-scalable=no", HTML)
        self.assertNotIn("maximum-scale", HTML)


class IndexTests(unittest.TestCase):
    def test_hot_path_indexes_declared(self):
        src = pathlib.Path("api/index.py").read_text(encoding="utf-8")
        for name in (
            "idx_questions_bank_type",
            "idx_collective_quiz_questions_quiz_pos",
            "idx_collective_quiz_answers_attempt",
            "idx_publish_job_responses_job",
        ):
            self.assertIn(name, src)


if __name__ == "__main__":
    unittest.main()
