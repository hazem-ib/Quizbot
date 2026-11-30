import unittest
from unittest.mock import patch

from fastapi import HTTPException

from api.index import (
    BatchPublishReq,
    CommunityCreateReq,
    CommunityTestReq,
    add_community,
    delete_community,
    publish_batch,
    test_community,
    update_community,
)


class _Cursor:
    def __init__(self, row=None):
        self.row = row
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        self.statements.append((query, params))

    def fetchone(self):
        return self.row


class _Connection:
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


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)


class _BotApplication:
    def __init__(self):
        self.bot = _Bot()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


class CommunityAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def test_adding_a_destination_requires_destination_permission(self):
        with patch(
            "api.index.verify_actor",
            return_value={"role": "admin", "can_manage_destinations": False},
        ), patch("api.index.PooledConn") as pooled_conn:
            with self.assertRaises(HTTPException) as raised:
                add_community(CommunityCreateReq(title="Group", chat_id="-1001"), "valid")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    def test_editing_a_destination_requires_destination_permission(self):
        with patch(
            "api.index.verify_actor",
            return_value={"role": "admin", "can_manage_destinations": False},
        ), patch("api.index.PooledConn") as pooled_conn:
            with self.assertRaises(HTTPException) as raised:
                update_community(
                    7,
                    CommunityCreateReq(title="Updated", chat_id="-1001"),
                    "valid",
                )

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    def test_owner_can_update_saved_destination(self):
        cursor = _Cursor(row=("Old title",))
        connection = _Connection(cursor)
        with (
            patch("api.index.verify_actor", return_value={"role": "owner"}),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.write_audit_log"),
        ):
            update_community(
                7,
                CommunityCreateReq(title="Updated", chat_id="@new_target", topic_id=12),
                "valid",
            )

        self.assertEqual(
            cursor.statements[-1],
            (
                "UPDATE communities SET title = %s, chat_id = %s, topic_id = %s WHERE id = %s",
                ("Updated", "@new_target", 12, 7),
            ),
        )

    async def test_destination_test_uses_saved_destination_not_supplied_chat_id(self):
        cursor = _Cursor(row=("Trusted destination", "-10012345", 9))
        connection = _Connection(cursor)
        bot_app = _BotApplication()
        actor = {"role": "admin", "can_manage_destinations": True}

        with (
            patch("api.index.verify_actor", return_value=actor),
            patch("api.index.PooledConn", return_value=connection),
            patch("api.index.build_bot_app", return_value=bot_app),
            patch("api.index.write_audit_log"),
        ):
            await test_community(CommunityTestReq(comm_id=7), "valid")

        self.assertEqual(bot_app.bot.sent[0]["chat_id"], "-10012345")
        self.assertEqual(bot_app.bot.sent[0]["message_thread_id"], 9)

    async def test_destination_test_requires_destination_permission(self):
        actor = {"role": "admin", "can_manage_destinations": False}
        with (
            patch("api.index.verify_actor", return_value=actor),
            patch("api.index.PooledConn") as pooled_conn,
            patch("api.index.build_bot_app") as bot_app,
        ):
            with self.assertRaises(HTTPException) as raised:
                await test_community(CommunityTestReq(comm_id=7), "valid")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()
        bot_app.assert_not_called()

    def test_deleting_destination_requires_both_delete_and_management_permissions(self):
        actor = {
            "role": "admin",
            "can_delete": True,
            "can_manage_destinations": False,
        }
        with patch("api.index.verify_actor", return_value=actor), patch("api.index.PooledConn") as pooled_conn:
            with self.assertRaises(HTTPException) as raised:
                delete_community(7, "valid")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    async def test_publish_api_rejects_admin_without_publish_permission(self):
        with patch(
            "api.index.verify_actor",
            return_value={"role": "admin", "can_publish": False},
        ), patch("api.index.PooledConn") as pooled_conn:
            with self.assertRaises(HTTPException) as raised:
                await publish_batch(
                    BatchPublishReq(question_ids=[1], target_type="private"),
                    None,
                    "valid",
                )

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
