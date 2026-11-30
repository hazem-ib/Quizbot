import unittest
from unittest.mock import patch

from api.index import (
    _job_controls,
    _format_live_job_card,
    _format_written_question,
    _can_control_publish_job,
    _set_job_control,
    execute_publish_job,
)


class PublishJobControlTests(unittest.IsolatedAsyncioTestCase):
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
