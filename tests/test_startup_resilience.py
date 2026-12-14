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
    def test_db_pool_has_statement_and_lock_timeouts(self):
        self.assertIn("statement_timeout=60000", SOURCE)
        self.assertIn("lock_timeout=10000", SOURCE)

    def test_frontend_auth_retries_with_short_timeout(self):
        self.assertIn('api("/api/me", { timeoutMs: 12000, fresh: true })', HTML)
        self.assertIn("الخادم يستيقظ الآن", HTML)


if __name__ == "__main__":
    unittest.main()
