import unittest
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException

from api.index import (
    RetryFailedReq,
    _job_controls,
    _format_live_job_card,
    _format_written_question,
    _can_control_publish_job,
    _prepare_failed_publish_retry,
    _set_job_control,
    retry_failed_questions,
    execute_publish_job,
)


class _RetryCursor:
    def __init__(self, job_row, question_rows):
        self.job_row = job_row
        self.question_rows = question_rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        pass

    def fetchone(self):
        return self.job_row

    def fetchall(self):
        return self.question_rows


class _RetryConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def cursor(self):
        return self._cursor


class PublishJobControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_endpoint_offloads_database_work_and_queues_job(self):
        actor = {
            "role": "admin",
            "user_id": 25,
            "name": "Admin",
            "tag": "مشرف",
            "can_publish": True,
        }
        retry = {
            "bank_id": 4,
            "target_type": "private",
            "comm_id": None,
            "target_label": "المحادثة الخاصة",
            "topic_id": None,
            "target_chat": 25,
            "quiz_title": "مراجعة",
            "valid_failed_ids": [31],
            "delay_sec": 0,
            "shuffle_options": False,
            "open_period": None,
            "shuffle_questions": False,
            "is_anonymous": True,
            "track_responses": False,
            "written_delivery_method": "classic",
            "show_question_category": False,
            "show_section_counts": False,
            "send_titles": False,
        }
        offloaded_calls = []

        async def run_in_threadpool_stub(function, *args):
            offloaded_calls.append(function)
            return function(*args)

        background_tasks = BackgroundTasks()
        with (
            patch("api.index.verify_actor", return_value=actor),
            patch("api.index._prepare_failed_publish_retry", return_value=retry),
            patch("api.index._create_failed_publish_retry_job", return_value=99),
            patch("api.index.run_in_threadpool", side_effect=run_in_threadpool_stub),
            patch("api.index._set_job_control") as set_job_control,
        ):
            result = await retry_failed_questions(
                RetryFailedReq(job_id=12),
                background_tasks,
                "valid-init-data",
            )

        self.assertEqual(result["job_id"], 99)
        self.assertEqual(result["retried_count"], 1)
        self.assertEqual(len(offloaded_calls), 3)
        self.assertEqual(len(background_tasks.tasks), 1)
        set_job_control.assert_called_once_with(99, "running")

    async def test_worker_preserves_early_pause_and_clears_control_state(self):
        job_id = 912345
        _set_job_control(job_id, "paused")

        async def execute_stub(received_job_id, *args, **kwargs):
            self.assertEqual(received_job_id, job_id)
            self.assertEqual(_job_controls[job_id], "paused")

        with patch("api.index._execute_publish_job", new=execute_stub):
            await execute_publish_job(job_id, [])

        self.assertNotIn(job_id, _job_controls)

    async def test_worker_clears_control_state_when_execution_fails(self):
        job_id = 912346
        _set_job_control(job_id, "running")

        async def execute_stub(received_job_id, *args, **kwargs):
            raise RuntimeError("execution failed")

        with patch("api.index._execute_publish_job", new=execute_stub):
            with self.assertRaisesRegex(RuntimeError, "execution failed"):
                await execute_publish_job(job_id, [])

        self.assertNotIn(job_id, _job_controls)

    def test_retry_job_preparation_keeps_only_failed_questions_that_still_exist(self):
        job_row = (
            12, 25, 4, "private", None, "المحادثة الخاصة", "مراجعة",
            [31, 32], 0, False, None, False, True, False, "classic",
            False, False, False,
        )
        cursor = _RetryCursor(job_row, [(31,)])
        actor = {"role": "admin", "user_id": 25}

        with patch("api.index.PooledConn", return_value=_RetryConnection(cursor)):
            retry = _prepare_failed_publish_retry(12, actor)

        self.assertEqual(retry["valid_failed_ids"], [31])
        self.assertEqual(retry["target_chat"], 25)
        self.assertEqual(retry["target_label"], "المحادثة الخاصة")
        self.assertFalse(retry["track_responses"])

    def test_retry_job_preparation_rejects_missing_failed_questions(self):
        job_row = (
            12, 25, 4, "private", None, "المحادثة الخاصة", "مراجعة",
            [31], 0, False, None, False, True, False, "classic",
            False, False, False,
        )
        cursor = _RetryCursor(job_row, [])
        actor = {"role": "admin", "user_id": 25}

        with patch("api.index.PooledConn", return_value=_RetryConnection(cursor)):
            with self.assertRaisesRegex(HTTPException, "لم تعد موجودة"):
                _prepare_failed_publish_retry(12, actor)


class WrittenQuestionFormattingTests(unittest.TestCase):
    def test_formats_question_with_three_blank_lines_and_spoiler_answer(self):
        self.assertEqual(
            _format_written_question("What is the function of mitochondria?", "Produces energy"),
            "Written Question:\nWhat is the function of mitochondria?\n\n\n\nAnswer:\n"
            "<tg-spoiler>Produces energy</tg-spoiler>",
        )

    def test_escapes_html_and_omits_answer_label_when_answer_is_empty(self):
        self.assertEqual(
            _format_written_question("<b>Question</b>", ""),
            "Written Question:\n&lt;b&gt;Question&lt;/b&gt;",
        )


class PublishStatusMarkupTests(unittest.TestCase):
    def test_user_controlled_title_and_destination_are_escaped_for_telegram_html(self):
        text, _ = _format_live_job_card(
            job_id=1,
            target_label="<a href=\"javascript:alert(1)\">Destination</a>",
            quiz_title="<b>Injected title</b>",
            sent_count=0,
            failed_count=0,
            total_count=1,
            status="queued",
            shuffle_questions=False,
            shuffle_options=False,
            is_anonymous=True,
            open_period=None,
            delay_sec=0,
            elapsed_sec=0,
        )

        self.assertIn("&lt;b&gt;Injected title&lt;/b&gt;", text)
        self.assertIn("&lt;a href=&quot;javascript:alert(1)&quot;&gt;Destination&lt;/a&gt;", text)


class PublishAuthorizationTests(unittest.TestCase):
    def test_revoked_publisher_cannot_resume_existing_job_but_can_refresh(self):
        actor = {"role": "admin", "user_id": 25, "can_publish": False}
        job = {"actor_id": 25}

        self.assertFalse(_can_control_publish_job(actor, job, "resume"))
        self.assertTrue(_can_control_publish_job(actor, job, "refresh"))

    def test_admin_without_publish_permission_cannot_control_other_jobs(self):
        actor = {"role": "admin", "user_id": 25, "can_publish": False, "can_manage_admins": True}
        job = {"actor_id": 30}

        self.assertFalse(_can_control_publish_job(actor, job, "cancel"))


if __name__ == "__main__":
    unittest.main()
