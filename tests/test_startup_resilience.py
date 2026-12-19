import asyncio
import pathlib
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import api.index as index

HTML = pathlib.Path("public/index.html").read_text(encoding="utf-8")
SOURCE = pathlib.Path("api/index.py").read_text(encoding="utf-8")


class SchemaVersionFastPathTests(unittest.TestCase):
    def setUp(self):
        self._was = index._db_initialized
        index._db_initialized = False

    def tearDown(self):
        index._db_initialized = self._was

    def test_current_schema_skips_all_ddl(self):
        with patch.object(index, "_schema_is_current", return_value=True), \
                patch.object(index, "PooledConn") as pooled:
            index.init_db()
        pooled.assert_not_called()
        self.assertTrue(index._db_initialized)

    def test_nonblocking_init_returns_while_another_thread_initializes(self):
        index._db_init_lock.acquire()
        try:
            started = time.monotonic()
            index.init_db(blocking=False)
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            index._db_init_lock.release()


class LifespanNonBlockingTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_serves_without_waiting_for_startup_work(self):
        async def slow_startup():
            await asyncio.sleep(30)

        with patch.object(index, "_startup_background", slow_startup), \
                patch.object(index, "BOT_TOKEN", ""):
            started = time.monotonic()
            async with index._lifespan(index.app):
                pass
            self.assertLess(time.monotonic() - started, 2)


class WebhookAckFastTests(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_acks_immediately_and_processes_concurrently(self):
        processed = []

        class FakeBotApp:
            bot = MagicMock()

            async def process_update(self, update):
                await asyncio.sleep(0.3)
                processed.append(update)

        def make_request(update_id):
            request = MagicMock()
            request.headers = {"x-telegram-bot-api-secret-token": "s"}
            request.json = AsyncMock(return_value={"update_id": update_id})
            return request

        with patch.object(index, "_is_valid_telegram_webhook_secret", return_value=True), \
                patch.object(index, "get_base_url", return_value="https://example.com"), \
                patch.object(index, "_get_shared_bot_app", AsyncMock(return_value=FakeBotApp())), \
                patch.object(index.Update, "de_json", side_effect=lambda data, bot: data["update_id"]):
            started = time.monotonic()
            results = await asyncio.gather(
                index.telegram_webhook(make_request(910001)),
                index.telegram_webhook(make_request(910002)),
            )
            elapsed = time.monotonic() - started
            self.assertEqual(results, [{"ok": True}, {"ok": True}])
            # Acked fast even though handling takes 0.3s each.
            self.assertLess(elapsed, 0.25)
            await asyncio.gather(*list(index._background_update_tasks))
        self.assertEqual(sorted(processed), [910001, 910002])


class TimeoutGuardTests(unittest.TestCase):
    def test_db_timeouts_applied_via_set_not_startup_options(self):
        # Regression (2026-12-14 lockout): libpq options="-c ..." is
        # rejected by the Neon/PgBouncer pooler as an unsupported
        # startup parameter, breaking every DB connection.
        self.assertNotIn('"-c statement_timeout', SOURCE)
        self.assertIn("SET statement_timeout = 60000", SOURCE)
        self.assertIn("SET lock_timeout = 10000", SOURCE)
        self.assertIn("maxconn=8", SOURCE)

    def test_frontend_auth_retries_with_short_timeout(self):
        self.assertIn('api("/api/me", { timeoutMs: 7000, fresh: true })', HTML)
        self.assertIn("جارٍ التحقق من حسابك", HTML)
        # Transient 503 auto-retries (8 attempts); 403 denied does not.
        self.assertIn("attempt < 8", HTML)
        self.assertIn("if (err.status && err.status < 500) throw err;", HTML)


class InitRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_init_retries_until_success(self):
        calls = {"init": 0}

        def flaky_init():
            calls["init"] += 1
            if calls["init"] < 3:
                raise RuntimeError("db waking")

        async def no_sleep(_delay):
            return None

        with patch.object(index, "init_db", flaky_init), \
                patch.object(index, "cleanup_old_logs", lambda: None), \
                patch.object(index, "_recover_orphaned_jobs", AsyncMock()), \
                patch.object(index.asyncio, "sleep", no_sleep):
            await index._startup_background()
        self.assertEqual(calls["init"], 3)

    def test_wait_for_db_init_is_bounded_while_init_in_progress(self):
        was = index._db_initialized
        index._db_initialized = False
        index._db_init_lock.acquire()
        try:
            started = time.monotonic()
            index._wait_for_db_init(timeout=0.3)
            elapsed = time.monotonic() - started
        finally:
            index._db_init_lock.release()
            index._db_initialized = was
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 1.5)

    def test_wait_for_db_init_returns_when_init_completes(self):
        import threading

        was = index._db_initialized
        index._db_initialized = False
        index._db_init_lock.acquire()

        def finish_init():
            time.sleep(0.2)
            index._db_initialized = True
            index._db_init_lock.release()

        threading.Thread(target=finish_init).start()
        try:
            started = time.monotonic()
            index._wait_for_db_init(timeout=5)
            self.assertLess(time.monotonic() - started, 2)
            self.assertTrue(index._db_initialized)
        finally:
            index._db_initialized = was


if __name__ == "__main__":
    unittest.main()


class StartCatalogTests(unittest.TestCase):
    def test_catalog_returns_existing_quizzes(self):
        class FakeCursor:
            def __init__(self):
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                self.calls += 1

            def fetchone(self):
                return (True,)

            def fetchall(self):
                return [("PMS Quiz", "https://t.me/bot?start=x", 2160),
                        ("Empty", "https://t.me/bot?start=y", 0)]

        class FakeConn:
            def cursor(self):
                return FakeCursor()

        class FakePooled:
            def __init__(self, readonly=False):
                pass

            def __enter__(self):
                return FakeConn()

            def __exit__(self, *args):
                return False

        with patch.object(index, "PooledConn", FakePooled):
            catalog = index._collective_start_catalog()
        self.assertTrue(catalog["enabled"])
        self.assertEqual(len(catalog["quizzes"]), 1)
        self.assertEqual(catalog["quizzes"][0]["question_count"], 2160)

    def test_catalog_failure_is_not_reported_as_empty(self):
        self.assertIn("catalog_error = True", SOURCE)
        self.assertIn("The quiz list could not be loaded right now", SOURCE)
        self.assertIn("start catalog retry failed", SOURCE)
