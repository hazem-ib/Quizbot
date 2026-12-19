import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from api.index import (
    AdminUpsertReq,
    _diagnostic_status,
    _run_database_diagnostic,
    _run_telegram_diagnostics,
    get_system_diagnostics,
    run_system_diagnostics,
    upsert_admin,
)


class _AdminCursor:
    def __init__(self, existing_permission):
        self.existing_permission = existing_permission
        self.insert_params = None
        self._selected = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        if query.startswith("SELECT can_create_bank"):
            self._selected = True
        elif query.startswith("INSERT INTO admins"):
            self.insert_params = params

    def fetchone(self):
        if not self._selected:
            return None
        self._selected = False
        if self.existing_permission is None:
            return None
        if isinstance(self.existing_permission, tuple):
            return self.existing_permission
        return (self.existing_permission,) * 8


class _AdminConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        pass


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
    def test_diagnostics_permission_defaults_to_disabled_for_admins(self):
        request = AdminUpsertReq(user_id=123)
        self.assertFalse(request.can_view_diagnostics)

    def test_admin_management_permission_does_not_grant_diagnostics_access(self):
        actor = {
            "role": "admin",
            "can_manage_admins": True,
            "can_view_diagnostics": False,
        }
        with patch("api.index.verify_actor", return_value=actor):
            with self.assertRaises(HTTPException) as raised:
                get_system_diagnostics(None, "valid-init-data")

        self.assertEqual(raised.exception.status_code, 403)

    async def test_running_diagnostics_requires_explicit_permission(self):
        actor = {
            "role": "admin",
            "can_manage_admins": True,
            "can_view_diagnostics": False,
        }
        with patch("api.index.verify_actor", return_value=actor):
            with self.assertRaises(HTTPException) as raised:
                await run_system_diagnostics(None, "valid-init-data")

        self.assertEqual(raised.exception.status_code, 403)

    def test_owner_can_grant_diagnostics_permission_in_admin_settings(self):
        cursor = _AdminCursor(existing_permission=False)
        connection = _AdminConnection(cursor)
        with (
            patch("api.index.verify_actor", return_value={"role": "owner", "user_id": 100}),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=123, can_view_diagnostics=True),
                "valid-init-data",
            )

        self.assertTrue(cursor.insert_params[-4])

    def test_admin_cannot_grant_diagnostics_permission_to_another_admin(self):
        cursor = _AdminCursor(existing_permission=None)
        connection = _AdminConnection(cursor)
        with (
            patch(
                "api.index.verify_actor",
                return_value={"role": "admin", "user_id": 200, "can_manage_admins": True},
            ),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=123, can_view_diagnostics=True),
                "valid-init-data",
            )

        self.assertFalse(cursor.insert_params[-4])

    def test_admin_cannot_revoke_existing_diagnostics_permission(self):
        cursor = _AdminCursor(existing_permission=True)
        connection = _AdminConnection(cursor)
        with (
            patch(
                "api.index.verify_actor",
                return_value={"role": "admin", "user_id": 200, "can_manage_admins": True},
            ),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=123, can_view_diagnostics=False),
                "valid-init-data",
            )

        self.assertTrue(cursor.insert_params[-4])

    def test_admin_manager_cannot_grant_themselves_publish_permission(self):
        cursor = _AdminCursor(existing_permission=(False,) * 9)
        connection = _AdminConnection(cursor)
        with (
            patch(
                "api.index.verify_actor",
                return_value={"role": "admin", "user_id": 200, "can_manage_admins": True},
            ),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=200, can_publish=True),
                "valid-init-data",
            )

        self.assertFalse(cursor.insert_params[6])

    def test_owner_can_grant_collective_quiz_management_permission(self):
        cursor = _AdminCursor(existing_permission=None)
        connection = _AdminConnection(cursor)
        with (
            patch("api.index.verify_actor", return_value={"role": "owner", "user_id": 100}),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=123, can_manage_collective_quizzes=True),
                "valid-init-data",
            )

        self.assertTrue(cursor.insert_params[-2])
        self.assertFalse(cursor.insert_params[-1])

    def test_admin_manager_cannot_grant_collective_quiz_permission(self):
        cursor = _AdminCursor(existing_permission=(False,) * 9)
        connection = _AdminConnection(cursor)
        with (
            patch(
                "api.index.verify_actor",
                return_value={"role": "admin", "user_id": 200, "can_manage_admins": True},
            ),
            patch("api.index.get_owner_id", return_value=100),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            upsert_admin(
                AdminUpsertReq(user_id=200, can_manage_collective_quizzes=True,
                               can_manage_online_exams=True),
                "valid-init-data",
            )

        self.assertFalse(cursor.insert_params[-2])
        self.assertFalse(cursor.insert_params[-1])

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
