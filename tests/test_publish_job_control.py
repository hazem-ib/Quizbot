import unittest
from unittest.mock import patch

from api.index import (
    _job_controls,
    _format_written_question,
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


if __name__ == "__main__":
    unittest.main()
