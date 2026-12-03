import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Poll
from telegram.error import TimedOut

from api.index import (
    _answer_written_callback,
    _execute_publish_job,
    _record_publish_job_poll_answer,
)


class _Cursor:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        self.statements.append((query, params))

    def fetchone(self):
        return (1,)


class _Connection:
    def __init__(self):
        self.cursor_instance = _Cursor()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        pass


class PublishResponseTrackingTests(unittest.TestCase):
    def test_answers_are_upserted_and_withdrawn_votes_are_removed(self):
        answered_conn = _Connection()
        withdrawn_conn = _Connection()
        user = SimpleNamespace(id=42, first_name="Quiz", last_name="User", username="quiz_user")

        with patch(
            "api.index.PooledConn",
            side_effect=[answered_conn, withdrawn_conn],
        ):
            self.assertTrue(_record_publish_job_poll_answer("poll-1", user, [1]))
            self.assertTrue(_record_publish_job_poll_answer("poll-1", user, []))

        insert_sql, insert_params = answered_conn.cursor_instance.statements[1]
        self.assertIn("ON CONFLICT", insert_sql)
        self.assertEqual(insert_params[-1], 1)
        delete_sql, delete_params = withdrawn_conn.cursor_instance.statements[1]
        self.assertIn("DELETE FROM publish_job_responses", delete_sql)
        self.assertEqual(delete_params, ("poll-1", 42))

    def test_tracked_written_publish_uses_quiz_explanation_for_answer(self):
        question_row = (
            7, "Essay prompt", "-", "-", "-", "-", None, 0, "",
            "written", "", "Model answer",
        )
        question_message = SimpleNamespace(
            poll=SimpleNamespace(id="poll-written"),
            message_id=15,
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            send_poll=AsyncMock(return_value=question_message),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        registrations = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {7: question_row}
            if function.__name__ == "_register_publish_job_poll":
                registrations.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    100,
                    [7],
                    -123,
                    "Test group",
                    None,
                    0,
                    False,
                    False,
                    False,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                    track_responses=True,
                )

        asyncio.run(run_publish())

        poll_kwargs = bot.send_poll.await_args.kwargs
        self.assertEqual(poll_kwargs["question"], "Essay prompt")
        self.assertEqual(
            poll_kwargs["description"],
            "Answer: <tg-spoiler>Model answer</tg-spoiler>",
        )
        self.assertEqual(poll_kwargs["description_parse_mode"], "HTML")
        self.assertEqual(poll_kwargs["options"], ["Yes, I solved it", "No, I did not"])
        self.assertEqual(poll_kwargs["type"], Poll.QUIZ)
        self.assertEqual(poll_kwargs["correct_option_id"], 0)
        self.assertNotIn("explanation", poll_kwargs)
        self.assertEqual(registrations[0][1], 7)
        self.assertEqual(registrations[0][2], "poll-written")
        self.assertEqual(registrations[0][5], "written")

    def test_written_publish_in_quiz_mode_also_puts_answer_in_explanation(self):
        question_row = (
            7, "Essay prompt", "-", "-", "-", "-", None, 0, "",
            "written", "", "Private reference answer",
        )
        poll_message = SimpleNamespace(
            poll=SimpleNamespace(id="poll-written"),
            message_id=15,
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            send_poll=AsyncMock(return_value=poll_message),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        registrations = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {7: question_row}
            if function.__name__ == "_register_publish_job_poll":
                registrations.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    102,
                    [7],
                    -123,
                    "Test group",
                    9,
                    0,
                    False,
                    False,
                    True,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                    written_delivery_method="reveal",
                    track_responses=True,
                )

        asyncio.run(run_publish())

        poll_kwargs = bot.send_poll.await_args.kwargs
        self.assertEqual(poll_kwargs["question"], "Essay prompt")
        self.assertEqual(
            poll_kwargs["description"],
            "Answer: <tg-spoiler>Private reference answer</tg-spoiler>",
        )
        self.assertEqual(poll_kwargs["description_parse_mode"], "HTML")
        self.assertEqual(poll_kwargs["options"], ["Yes, I solved it", "No, I did not"])
        self.assertNotIn("explanation", poll_kwargs)
        self.assertEqual(poll_kwargs["message_thread_id"], 9)
        registration = registrations[0]
        self.assertEqual(registration[1], 7)
        self.assertEqual(registration[2], "poll-written")
        self.assertEqual(registration[3], "Essay prompt")
        self.assertEqual(registration[5], "written")
        self.assertEqual(len(registration), 7)

    def test_long_answer_fallback_sends_only_to_clicking_user(self):
        answer = "Reference answer " * 20
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            answer=AsyncMock(),
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        context = SimpleNamespace(bot=bot)

        asyncio.run(_answer_written_callback(query, context, answer))

        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], 42)
        self.assertEqual(bot.send_message.await_args.kwargs["text"], answer)
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])

    def test_tracked_mcq_publish_uses_named_poll_and_saves_options(self):
        question_row = (
            8, "MCQ prompt", "First", "Second", "-", "-", None, 1, "",
            "mcq", "", "",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-mcq"),
                message_id=15,
            )),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        registrations = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {8: question_row}
            if function.__name__ == "_register_publish_job_poll":
                registrations.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    101,
                    [8],
                    -123,
                    "Test group",
                    None,
                    0,
                    False,
                    False,
                    True,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                    track_responses=True,
                )

        asyncio.run(run_publish())

        self.assertEqual(bot.send_poll.await_count, 1)
        self.assertEqual(bot.send_poll.await_args.kwargs["type"], Poll.QUIZ)
        self.assertFalse(bot.send_poll.await_args.kwargs["is_anonymous"])
        self.assertEqual(registrations[0][2], "poll-mcq")
        self.assertEqual(registrations[0][4], ["First", "Second"])
        self.assertEqual(registrations[0][6], 1)

    def test_sent_question_is_not_counted_failed_when_tracking_storage_fails(self):
        question_row = (
            8, "MCQ prompt", "First", "Second", "-", "-", None, 1, "",
            "mcq", "", "",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-mcq"),
                message_id=15,
            )),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        finalized = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {8: question_row}
            if function.__name__ == "_register_publish_job_poll":
                raise RuntimeError("database unavailable")
            if function.__name__ == "_finalize_publish_job":
                finalized.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    103,
                    [8],
                    -123,
                    "Test group",
                    None,
                    0,
                    False,
                    False,
                    True,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                    track_responses=True,
                )

        asyncio.run(run_publish())

        self.assertEqual(finalized[0][1:6], ("completed", 1, 0, [], []))

    def test_timed_out_poll_is_uncertain_and_not_added_to_retry_failures(self):
        question_row = (
            8, "MCQ prompt", "First", "Second", "-", "-", None, 1, "",
            "mcq", "", "",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
            send_poll=AsyncMock(side_effect=TimedOut("request timed out")),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        finalized = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {8: question_row}
            if function.__name__ == "_finalize_publish_job":
                finalized.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    104,
                    [8],
                    -123,
                    "Test group",
                    None,
                    0,
                    False,
                    False,
                    True,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                )

        asyncio.run(run_publish())

        self.assertEqual(finalized[0][1:6], ("uncertain", 0, 0, [], [8]))

    def test_sent_written_poll_is_not_failed_when_followup_answer_message_fails(self):
        question_row = (
            9, "Essay prompt", "-", "-", "-", "-", None, 0, "",
            "written", "", "Reference answer " * 100,
        )

        async def send_message(**kwargs):
            if kwargs["chat_id"] == 42:
                return SimpleNamespace(message_id=10)
            raise RuntimeError("destination unavailable")

        bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=send_message),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-written"),
                message_id=15,
            )),
            edit_message_text=AsyncMock(),
        )

        class BotApplication:
            def __init__(self):
                self.bot = bot

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                return False

        finalized = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_publish_job_rows":
                return {9: question_row}
            if function.__name__ == "_finalize_publish_job":
                finalized.append(args)

        async def run_publish():
            with (
                patch("api.index.build_bot_app", return_value=BotApplication()),
                patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
            ):
                await _execute_publish_job(
                    105,
                    [9],
                    -123,
                    "Test group",
                    None,
                    0,
                    False,
                    False,
                    True,
                    None,
                    "",
                    {"user_id": 42, "name": "Owner", "tag": "Owner"},
                )

        asyncio.run(run_publish())

        self.assertEqual(finalized[0][1:6], ("completed", 1, 0, [], []))


if __name__ == "__main__":
    unittest.main()
