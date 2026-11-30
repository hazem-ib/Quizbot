import unittest
from types import SimpleNamespace
from unittest.mock import patch

from api.index import (
    _diagnostic_status,
    _run_database_diagnostic,
    _run_telegram_diagnostics,
)


class _FakeBot:
    async def get_me(self):
        return SimpleNamespace(username="quizbot")

    async def get_webhook_info(self):
        return SimpleNamespace(
            url="https://quizbot.example.com/api/webhook",
            last_error_message=None,
            pending_update_count=0,
        )


class _FakeBotApplication:
    bot = _FakeBot()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


class SystemDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_diagnostics_report_bot_and_matching_webhook(self):
        with patch("api.index.BOT_TOKEN", "test-token"), patch(
            "api.index.build_bot_app", return_value=_FakeBotApplication()
        ):
            checks = await _run_telegram_diagnostics(
                "https://quizbot.example.com/api/webhook"
            )

        self.assertEqual([check["status"] for check in checks], ["passed", "passed"])
        self.assertIn("@quizbot", checks[0]["message"])
        self.assertIn("0", checks[1]["message"])

    async def test_telegram_diagnostics_warn_when_webhook_does_not_match(self):
        with patch("api.index.BOT_TOKEN", "test-token"), patch(
            "api.index.build_bot_app", return_value=_FakeBotApplication()
        ):
            checks = await _run_telegram_diagnostics(
                "https://another.example.com/api/webhook"
            )

        self.assertEqual(checks[1]["status"], "warning")

    async def test_telegram_diagnostics_explain_missing_token(self):
        with patch("api.index.BOT_TOKEN", ""):
            checks = await _run_telegram_diagnostics(
                "https://quizbot.example.com/api/webhook"
            )

        self.assertEqual([check["status"] for check in checks], ["failed", "warning"])
        self.assertIn("BOT_TOKEN", checks[0]["message"])

    def test_overall_status_prioritizes_failures_then_warnings(self):
        self.assertEqual(_diagnostic_status([{"status": "passed"}]), "passed")
        self.assertEqual(
            _diagnostic_status([{"status": "warning"}, {"status": "passed"}]),
            "warning",
        )
        self.assertEqual(
            _diagnostic_status([{"status": "failed"}, {"status": "warning"}]),
            "failed",
        )

    def test_database_check_returns_readable_failure_without_leaking_details(self):
        with self.assertLogs("api.index", level="ERROR"):
            with patch(
                "api.index.PooledConn",
                side_effect=RuntimeError("private connection detail"),
            ):
                check = _run_database_diagnostic()

        self.assertEqual(check["status"], "failed")
        self.assertNotIn("private connection detail", check["message"])


if __name__ == "__main__":
    unittest.main()
