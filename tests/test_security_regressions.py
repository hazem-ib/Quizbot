import unittest
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from starlette.requests import Request

from api.index import (
    BatchPublishReq,
    CollectiveQuizSaveReq,
    ExportCsvReq,
    ExportPdfReq,
    QuestionCreate,
    QuestionOrderUpdate,
    TransferQuestionReq,
    _collective_question_snapshots,
    _load_publish_job_rows,
    add_question,
    app,
    copy_question,
    export_bank_pdf_pair,
    export_questions_csv,
    get_communities,
    get_questions,
    publish_batch,
    setup_webhook,
    update_question_order,
)


class _Cursor:
    def __init__(self, row=None, rows=()):
        self.row = row
        self.rows = list(rows)
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        self.queries.append((query, params))

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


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


class BankAccessRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor = {"role": "admin", "user_id": 42, "can_publish": True}
        self.bank = {"id": 4, "name": "Private bank", "owner_id": 99, "owner_name": "Another admin"}

    def test_questions_endpoint_denies_access_to_another_admins_bank(self):
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value=self.bank),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                get_questions(4, "valid")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    def test_questions_endpoint_denies_non_owner_access_to_legacy_unowned_banks(self):
        # Behaviour change (bug-audit fix): legacy unowned banks used to be
        # editable by every admin. init_db now backfills owner_id from the
        # configured owner, and any bank still unowned is owner-only, so a
        # non-owner admin must get 403 here.
        cursor = _Cursor(rows=[])
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Legacy bank", "owner_id": None}),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
        ):
            with self.assertRaises(HTTPException) as raised:
                get_questions(4, "valid")

        self.assertEqual(raised.exception.status_code, 403)

    def test_question_order_update_saves_the_complete_requested_order(self):
        cursor = _Cursor(rows=[(7,), (9,), (11,)])
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Own bank", "owner_id": 42}),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
            patch("api.index.write_audit_log"),
        ):
            result = update_question_order(4, QuestionOrderUpdate(question_ids=[11, 7, 9]), "valid")

        updates = [params for query, params in cursor.queries if query.startswith("UPDATE questions")]
        self.assertEqual(result, {"status": "ok"})
        # One batched UPDATE for the whole order (array_position), not one per question.
        self.assertEqual(updates, [([11, 7, 9], 4, [11, 7, 9])])

    def test_question_order_update_rejects_duplicate_ids(self):
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Own bank", "owner_id": 42}),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                update_question_order(4, QuestionOrderUpdate(question_ids=[7, 7]), "valid")

        self.assertEqual(raised.exception.status_code, 400)
        pooled_conn.assert_not_called()

    def test_new_question_can_be_inserted_after_an_existing_bank_item(self):
        cursor = _Cursor(row=(12,), rows=[(7,), (9,)])
        request = QuestionCreate(
            bank_id=4,
            question="New item",
            options=["A", "B"],
            insert_after_id=7,
        )
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Own bank", "owner_id": 42}),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
            patch("api.index.write_audit_log"),
        ):
            result = add_question(request, "valid")

        updates = [params for query, params in cursor.queries if query.startswith("UPDATE questions")]
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(updates, [(1, 7, 4), (2, 12, 4), (3, 9, 4)])

    async def test_csv_export_denies_access_to_another_admins_bank(self):
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value=self.bank),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                await export_questions_csv(ExportCsvReq(bank_id=4), "valid")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    async def test_pdf_export_denies_access_to_another_admins_bank(self):
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value=self.bank),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                await export_bank_pdf_pair(
                    ExportPdfReq(bank_id=4),
                    BackgroundTasks(),
                    "valid",
                )

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    def test_copy_question_denies_access_to_source_bank(self):
        cursor = _Cursor(row=(4, "Question", "A", "B", "-", "-", None, 0, "", "mcq", "", ""))
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
            patch("api.index.get_bank_record", return_value=self.bank),
        ):
            with self.assertRaises(HTTPException) as raised:
                copy_question(7, TransferQuestionReq(target_bank_id=5), "valid")

        self.assertEqual(raised.exception.status_code, 403)

    def test_collective_quiz_creation_checks_bank_access(self):
        req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[7])
        with (
            patch("api.index.get_bank_record", return_value=self.bank),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                _collective_question_snapshots(req, self.actor)

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    async def test_publishing_rejects_questions_outside_the_selected_bank(self):
        cursor = _Cursor(rows=[])
        with (
            patch("api.index.verify_actor", return_value=self.actor),
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Own bank", "owner_id": 42}),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
        ):
            with self.assertRaises(HTTPException) as raised:
                await publish_batch(
                    BatchPublishReq(question_ids=[7], bank_id=4, target_type="private"),
                    BackgroundTasks(),
                    "valid",
                )

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("bank_id = %s", cursor.queries[0][0])

    def test_publish_worker_reloads_only_questions_from_the_job_bank(self):
        cursor = _Cursor(rows=[])
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            self.assertEqual(_load_publish_job_rows(12, [7]), {})

        self.assertIn("SELECT bank_id FROM publish_jobs WHERE id = %s", cursor.queries[1][0])
        self.assertEqual(cursor.queries[1][1], ([7], 12))


class CommunityAndWebhookSecurityTests(unittest.IsolatedAsyncioTestCase):
    def test_webhook_setup_is_exposed_as_post_only(self):
        setup_route = next(
            route for route in app.routes
            if getattr(route, "path", None) == "/api/setup_webhook"
        )

        self.assertIn("POST", setup_route.methods)
        self.assertNotIn("GET", setup_route.methods)

    def test_community_list_hides_telegram_identifiers_from_non_managers(self):
        cursor = _Cursor(rows=[(3, "Study group", "-100123", 8)])
        with (
            patch("api.index.verify_actor", return_value={"role": "admin"}),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
        ):
            communities = get_communities("valid")

        self.assertEqual(communities, [{"id": 3, "title": "Study group"}])

    async def test_webhook_setup_rejects_non_owner_before_initializing(self):
        request = Request({"type": "http", "headers": []})
        with (
            patch("api.index.verify_actor", return_value={"role": "admin"}),
            patch("api.index.init_db") as init_db,
        ):
            with self.assertRaises(HTTPException) as raised:
                await setup_webhook(request, "valid")

        self.assertEqual(raised.exception.status_code, 403)
        init_db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
