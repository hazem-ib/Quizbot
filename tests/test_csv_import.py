import io
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from starlette.datastructures import UploadFile

from api.index import _insert_questions_into_bank, upload_csv


class _Cursor:
    def __init__(self, fetch_results=()):
        self.fetch_results = list(fetch_results)
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        self.queries.append((query, params))

    def fetchone(self):
        return self.fetch_results.pop(0) if self.fetch_results else None


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class CsvImportTests(unittest.TestCase):
    def test_csv_retry_returns_the_original_saved_result(self):
        upload = UploadFile(
            filename="questions.csv",
            file=io.BytesIO(
                b"question,option1,option2,answer\nFirst,A,B,A\nSecond,C,D,C\n"
            ),
        )
        saved = {
            "bank_id": 8,
            "added": 1,
            "mcq_added": 1,
            "written_added": 0,
            "titles_added": 0,
        }
        with (
            patch("api.index.verify_actor", return_value={"user_id": 42}),
            patch("api.index._insert_questions_into_bank", return_value=saved) as insert_mock,
        ):
            result = upload_csv(
                bank_name="Bank",
                bank_id=None,
                structure="auto",
                request_id="request-123456789",
                file=upload,
                x_telegram_init_data="valid",
            )

        self.assertEqual(result["added"], 1)
        self.assertEqual(result["mcq_added"], 1)
        self.assertEqual(result["bank_id"], 8)
        self.assertEqual(insert_mock.call_args.kwargs["import_request_id"], "request-123456789")

    def test_empty_csv_does_not_create_a_bank(self):
        upload = UploadFile(
            filename="empty.csv",
            file=io.BytesIO(b"question,option1,option2,answer\n,,,\n"),
        )
        with (
            patch("api.index.verify_actor", return_value={"user_id": 42}),
            patch("api.index._insert_questions_into_bank") as insert_mock,
        ):
            with self.assertRaises(HTTPException) as raised:
                upload_csv(
                    bank_name="Empty bank",
                    bank_id=None,
                    structure="auto",
                    request_id="",
                    file=upload,
                    x_telegram_init_data="valid",
                )

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("لم يتم العثور", raised.exception.detail)
        insert_mock.assert_not_called()

    def test_retrying_the_same_import_request_does_not_duplicate_rows(self):
        actor = {
            "user_id": 42,
            "name": "Owner",
            "tag": "Owner",
            "role": "owner",
        }
        bank = {"id": 8, "name": "Bank", "owner_id": 42}
        expected = {
            "bank_id": 8,
            "bank_name": "Bank",
            "added": 1,
            "mcq_added": 1,
            "written_added": 0,
            "titles_added": 0,
        }
        first_cursor = _Cursor(fetch_results=[("request-123456789",)])
        second_cursor = _Cursor(fetch_results=[
            None,
            (json.dumps(expected),),
        ])
        first_conn = _Connection(first_cursor)
        second_conn = _Connection(second_cursor)
        question = {
            "question": "Question",
            "options": ["A", "B"],
            "correct_idx": 0,
            "q_type": "mcq",
        }

        with (
            patch("api.index.PooledConn", side_effect=[first_conn, second_conn]),
            patch("api.index.get_bank_record", return_value=bank),
            patch("api.index.execute_values") as execute_values_mock,
        ):
            first_result = _insert_questions_into_bank(
                actor,
                [question],
                bank_id=8,
                import_request_id="request-123456789",
                import_result={"mcq_added": 1, "written_added": 0, "titles_added": 0},
                audit_description="CSV imported",
            )
            retry_result = _insert_questions_into_bank(
                actor,
                [question],
                bank_id=8,
                import_request_id="request-123456789",
                import_result={"mcq_added": 1, "written_added": 0, "titles_added": 0},
                audit_description="CSV imported",
            )

        self.assertEqual(first_result, expected)
        self.assertEqual(retry_result, expected)
        execute_values_mock.assert_called_once()
        self.assertEqual(first_conn.commits, 1)
        self.assertEqual(second_conn.commits, 1)

    def test_new_csv_bank_name_conflict_does_not_append_to_existing_bank(self):
        actor = {
            "user_id": 42,
            "name": "Owner",
            "tag": "Owner",
            "role": "owner",
        }
        cursor = _Cursor(fetch_results=[("request-123456789",), None])
        conn = _Connection(cursor)
        question = {
            "question": "Question",
            "options": ["A", "B"],
            "correct_idx": 0,
            "q_type": "mcq",
        }

        with (
            patch("api.index.PooledConn", return_value=conn),
            patch("api.index.execute_values") as execute_values_mock,
        ):
            with self.assertRaises(HTTPException) as raised:
                _insert_questions_into_bank(
                    actor,
                    [question],
                    bank_name="Existing bank",
                    import_request_id="request-123456789",
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("استخدم زر «دمج»", raised.exception.detail)
        execute_values_mock.assert_not_called()
        self.assertEqual(conn.rollbacks, 1)


if __name__ == "__main__":
    unittest.main()
