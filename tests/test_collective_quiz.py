import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from api.index import (
    CollectiveQuizSaveReq,
    _collective_question_snapshots,
    _collective_quiz_completion,
    _format_written_question,
    _prepare_collective_attempt_questions,
    create_collective_quiz,
    get_collective_quiz_participants,
    list_collective_quizzes,
)


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        self.params = params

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


class _ScriptedCursor(_Cursor):
    def __init__(self, one_rows, all_rows=()):
        super().__init__(all_rows)
        self.one_rows = list(one_rows)
        self.queries = []

    def execute(self, query, params=None):
        self.queries.append((query, params))

    def fetchone(self):
        return self.one_rows.pop(0)


class CollectiveQuizTests(unittest.TestCase):
    def test_written_questions_get_self_assessment_options(self):
        rows = [
            (7, "Essay prompt", "-", "-", "-", "-", None, 0, "", "written", "Model answer"),
            (8, "MCQ prompt", "A", "B", "-", "-", None, 1, "", "mcq", ""),
        ]
        req = CollectiveQuizSaveReq(
            title="Revision",
            bank_id=4,
            question_ids=[7, 8],
        )
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(rows))),
        ):
            _, questions = _collective_question_snapshots(req)

        self.assertEqual(questions[0]["q_type"], "written")
        self.assertEqual(
            questions[0]["options"],
            ["Yes, I solved it correctly", "No, I did not solve it"],
        )
        self.assertEqual(questions[0]["written_answer"], "Model answer")
        self.assertEqual(questions[1]["options"], ["A", "B"])
        self.assertEqual(questions[1]["correct_idx"], 1)
        written_message = _format_written_question("Essay & prompt", "Model <answer>")
        self.assertIn("Answer:", written_message)
        self.assertIn("<tg-spoiler>Model &lt;answer&gt;</tg-spoiler>", written_message)

    def test_shuffling_mcq_options_preserves_correct_answer_and_keeps_written_order(self):
        questions = [
            {
                "q_type": "mcq",
                "options": ["correct", "incorrect"],
                "correct_idx": 0,
            },
            {
                "q_type": "written",
                "options": ["Yes", "No"],
                "correct_idx": 0,
            },
        ]
        with patch("api.index.random.shuffle", side_effect=lambda values: values.reverse()):
            prepared = _prepare_collective_attempt_questions(
                questions,
                shuffle_questions=True,
                shuffle_options=True,
            )

        self.assertEqual(prepared[0]["q_type"], "written")
        self.assertEqual(prepared[0]["options"], ["Yes", "No"])
        self.assertEqual(prepared[1]["options"], ["incorrect", "correct"])
        self.assertEqual(prepared[1]["correct_idx"], 1)

    def test_creating_collective_quiz_requires_explicit_permission(self):
        req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[8])
        with (
            patch("api.index.verify_actor", return_value={"role": "admin", "can_manage_collective_quizzes": False}),
            patch("api.index._collective_question_snapshots") as snapshot_loader,
            patch("api.index._telegram_bot_username", new_callable=AsyncMock) as bot_username,
        ):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(create_collective_quiz(req, "valid-init-data"))

        self.assertEqual(raised.exception.status_code, 403)
        snapshot_loader.assert_not_called()
        bot_username.assert_not_awaited()

    def test_listing_collective_quizzes_requires_explicit_permission(self):
        with (
            patch("api.index.verify_actor", return_value={"role": "admin", "can_manage_collective_quizzes": False}),
            patch("api.index.PooledConn") as pooled_conn,
        ):
            with self.assertRaises(HTTPException) as raised:
                list_collective_quizzes("valid-init-data")

        self.assertEqual(raised.exception.status_code, 403)
        pooled_conn.assert_not_called()

    def test_quiz_question_timer_is_bounded_to_telegram_poll_limits(self):
        req = CollectiveQuizSaveReq(
            title="Revision",
            bank_id=4,
            question_ids=[8],
            question_timer=601,
        )
        with self.assertRaises(HTTPException) as raised:
            _collective_question_snapshots(req)

        self.assertEqual(raised.exception.status_code, 400)

    def test_completion_summary_uses_best_attempt_percentage(self):
        cursor = _ScriptedCursor(
            [
                (9, "Revision", 3, 2, 0, 5, 42),
                (10, 12, 8, 3, 0.75),
            ]
        )
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            result = _collective_quiz_completion(21)

        self.assertEqual(result["participants_completed"], 8)
        self.assertEqual(result["perfect_scores"], 3)
        self.assertEqual(result["average_best_score"], 0.75)
        self.assertIn(
            "correct_count::numeric / NULLIF(question_count, 0) DESC",
            cursor.queries[1][0],
        )
        self.assertIn("correct_count = question_count", cursor.queries[1][0])

    def test_participant_summary_keeps_best_attempt_question_count(self):
        started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        cursor = _ScriptedCursor(
            [(5,), (10, 9, 8, 2, 0.72)],
            [
                (
                    42,
                    "Participant",
                    "participant",
                    3,
                    4,
                    5,
                    started,
                    2,
                    "completed",
                    4,
                    1,
                    0,
                    started,
                    started,
                )
            ],
        )
        with (
            patch("api.index.verify_actor", return_value={
                "role": "admin",
                "can_manage_collective_quizzes": True,
            }),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
        ):
            result = get_collective_quiz_participants(9, "valid-init-data")

        self.assertEqual(result["stats"]["participants_completed"], 8)
        self.assertEqual(result["stats"]["attempts_completed"], 9)
        self.assertEqual(result["stats"]["average_best_score"], 0.72)
        self.assertEqual(result["participants"][0]["best_score"], 4)
        self.assertEqual(result["participants"][0]["question_count"], 5)
        self.assertIn(
            "correct_count::numeric / NULLIF(question_count, 0) DESC",
            cursor.queries[1][0],
        )


if __name__ == "__main__":
    unittest.main()
