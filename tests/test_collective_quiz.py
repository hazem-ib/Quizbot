import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from api.index import (
    CollectiveQuizSaveReq,
    _advance_collective_quiz_attempt,
    _create_collective_quiz_attempt,
    _collective_question_snapshots,
    _collective_quiz_completion,
    _collective_tag_keyboard,
    _collective_title_keyboard,
    _format_written_question,
    _get_expired_collective_quiz_questions,
    _prepare_collective_attempt_questions,
    _process_expired_collective_quiz_questions,
    _save_collective_quiz_poll,
    _send_collective_quiz_question,
    _split_telegram_message,
    _stop_latest_collective_quiz_attempt,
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
        self.query = query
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

    def commit(self):
        pass


class _ScriptedCursor(_Cursor):
    def __init__(self, one_rows, all_rows=()):
        super().__init__(all_rows)
        self.one_rows = list(one_rows)
        self.queries = []
        self.rowcount = 1

    def execute(self, query, params=None):
        self.queries.append((query, params))

    def fetchone(self):
        return self.one_rows.pop(0)


class CollectiveQuizTests(unittest.TestCase):
    def test_title_keyboard_shows_counts_first_and_uses_one_button_per_row(self):
        sections = [
            {"id": index, "title": f"Long lecture title {index}", "question_count": index + 1}
            for index in range(1, 13)
        ]

        markup = _collective_title_keyboard("quiz-token", sections)

        self.assertEqual(len(markup.inline_keyboard), 11)
        self.assertEqual(len(markup.inline_keyboard[0]), 1)
        self.assertTrue(markup.inline_keyboard[0][0].text.startswith("2 سؤال |"))
        self.assertEqual(markup.inline_keyboard[-1][0].text, "التالي ➡️")

    def test_tag_keyboard_paginates_ten_tags_as_single_button_rows(self):
        categories = [f"med{index}" for index in range(25)]
        state = {
            "categories": categories,
            "selected_categories": categories,
            "participant_configures_timing": False,
        }

        markup = _collective_tag_keyboard("quiz-token", 10, state)

        self.assertEqual(len(markup.inline_keyboard), 13)
        self.assertEqual(len(markup.inline_keyboard[0]), 1)
        self.assertIn("med0: ON", markup.inline_keyboard[0][0].text)
        self.assertEqual(markup.inline_keyboard[10][0].text, "ابدأ الاختبار 🚀")
        self.assertEqual(markup.inline_keyboard[11][0].text, "التالي ➡️")

    def test_unanswered_question_is_recorded_as_skip_and_advances(self):
        cursor = _ScriptedCursor(
            [(11, 4, 42, 0, 2, 123), (0, ["A", "B"])],
        )
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            result = _advance_collective_quiz_attempt("poll-id", None)

        self.assertEqual(result["position"], 1)
        self.assertFalse(result["is_complete"])
        self.assertEqual(cursor.queries[2][1], (11, 0, None, False))
        self.assertEqual(cursor.queries[3][1][2], 1)
        self.assertEqual(cursor.queries[3][1][3], 1)

    def test_timeout_advances_only_the_expected_active_question(self):
        cursor = _ScriptedCursor(
            [(11, 4, 42, 0, 2, 123), (0, ["A", "B"])],
        )
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            result = _advance_collective_quiz_attempt(
                "stale-poll-id",
                None,
                attempt_id=11,
                expected_position=0,
            )

        self.assertEqual(result["position"], 1)
        # Query now joins the quiz (active/tracking checks) and refuses to
        # advance while a delivery claim is held (resume/double-start race fix).
        self.assertIn("WHERE a.id = %s AND a.current_position = %s", cursor.queries[0][0])
        self.assertIn("delivery_claim_token IS NULL", cursor.queries[0][0])
        self.assertEqual(cursor.queries[0][1], (11, 0))

    def test_timeout_worker_advances_each_persistently_expired_question(self):
        with (
            patch(
                "api.index._handle_collective_quiz_poll",
                new_callable=AsyncMock,
            ) as advance,
        ):
            count = asyncio.run(_process_expired_collective_quiz_questions(
                "bot",
                [(11, 0, "poll-1"), (12, 3, "poll-2")],
            ))

        self.assertEqual(count, 2)
        self.assertEqual(advance.await_count, 2)
        self.assertEqual(advance.await_args_list[0].args, ("bot", "poll-1", None))
        self.assertEqual(advance.await_args_list[0].kwargs, {
            "attempt_id": 11,
            "expected_position": 0,
        })
        self.assertEqual(advance.await_args_list[1].kwargs, {
            "attempt_id": 12,
            "expected_position": 3,
        })

    def test_timeout_query_reads_only_due_active_polls(self):
        cursor = _Cursor([(11, 2, "poll-id")])
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            result = _get_expired_collective_quiz_questions()

        self.assertEqual(result, [(11, 2, "poll-id")])
        self.assertIn("current_question_expires_at <= NOW()", cursor.query)
        self.assertEqual(cursor.params, (25,))

    def test_saving_poll_persists_deadline_in_database(self):
        cursor = _ScriptedCursor([])
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            _save_collective_quiz_poll(11, 2, "poll-id", 123, 60)

        self.assertIn("current_question_expires_at = CASE", cursor.queries[0][0])
        self.assertEqual(cursor.queries[0][1], ("poll-id", 123, 60, 63, 11, 2))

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
            _, questions = _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(questions[0]["q_type"], "written")
        self.assertEqual(
            questions[0]["options"],
            ["Yes, I solved it", "No, I did not"],
        )
        self.assertEqual(questions[0]["written_answer"], "Model answer")
        self.assertEqual(questions[1]["options"], ["A", "B"])
        self.assertEqual(questions[1]["correct_idx"], 1)
        written_message = _format_written_question("Essay & prompt", "Model <answer>")
        self.assertIn("Answer:", written_message)
        self.assertIn("<tg-spoiler>Model &lt;answer&gt;</tg-spoiler>", written_message)

    def test_full_bank_questions_keep_section_and_category_metadata(self):
        title_row = (10, "Lecture 1", "-", "-", "-", "-", None, 0, "", "title", "", "")
        question_row = (11, "Question", "A", "B", "-", "-", None, 0, "", "mcq", "", "med66")
        req = CollectiveQuizSaveReq(
            title="Revision",
            bank_id=4,
            question_ids=[11],
            participant_selects_topics=True,
            participant_question_ids=[11],
        )
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor([title_row, question_row]))),
        ):
            _, questions = _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(questions[0]["section_id"], 10)
        self.assertEqual(questions[0]["section_title"], "Lecture 1")
        self.assertEqual(questions[0]["category"], "med66")
        self.assertTrue(questions[0]["participant_visible"])

    def test_long_mcq_options_are_accepted_for_collective_quizzes(self):
        long_option = "Long option " * 12
        rows = [(14414, "Question", long_option, "Short option", "-", "-", None, 0, "", "mcq", "")]
        req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[14414])
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(rows))),
        ):
            _, questions = _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(questions[0]["options"][0], long_option.strip())

    def test_long_option_message_chunks_preserve_all_text_within_telegram_limit(self):
        text = f"{'A' * 4000}\n{'B' * 4000}"
        chunks = _split_telegram_message(text)

        self.assertTrue(all(len(chunk) <= 3900 for chunk in chunks))
        self.assertEqual("".join(chunks), text)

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
            _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(raised.exception.status_code, 400)

    def test_quiz_can_be_created_without_a_timer(self):
        req = CollectiveQuizSaveReq(
            title="Revision",
            bank_id=4,
            question_ids=[8],
            question_timer=0,
        )
        rows = [(8, "MCQ prompt", "A", "B", "-", "-", None, 0, "", "mcq", "")]
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(rows))),
        ):
            _, questions = _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(questions[0]["question"], "MCQ prompt")

    def test_collective_attempt_questions_are_inserted_in_one_batch(self):
        cursor = _ScriptedCursor(
            [(4, "Revision", 60, 0, False, False, True, "classic", False, False, False), None, (50,)],
            [("Question", ["A", "B"], 1, "", "mcq", "", "")],
        )
        user = SimpleNamespace(id=42, first_name="Test", last_name="", username="tester")
        with (
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
            patch("api.index.execute_values") as execute_values_mock,
        ):
            attempt = _create_collective_quiz_attempt("quiz-token", user)

        self.assertEqual(attempt["attempt_id"], 50)
        execute_values_mock.assert_called_once()
        self.assertEqual(len(execute_values_mock.call_args.args[2]), 1)

    def test_participant_attempt_uses_only_selected_section_tags_and_timing(self):
        class SetupCursor(_ScriptedCursor):
            def __init__(self):
                super().__init__([
                    (4, "Revision", 60, 0, False, False, True, "classic", True, True, True),
                    None,
                    (10, ["med66"], 30, 2.0, "Lecture 1"),
                    (50,),
                ])
                self.all_rows = [
                    [("med66",), ("med67",)],
                    [("Selected question", ["A", "B"], 1, "", "mcq", "", "med66")],
                ]

            def fetchall(self):
                return self.all_rows.pop(0)

        cursor = SetupCursor()
        user = SimpleNamespace(id=42, first_name="Test", last_name="", username="tester")
        with (
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
            patch("api.index.execute_values") as execute_values_mock,
        ):
            attempt = _create_collective_quiz_attempt("quiz-token", user, setup_message_id=777)

        self.assertEqual(attempt["quiz_title"], "Revision — Lecture 1")
        self.assertEqual(attempt["question_timer"], 30)
        self.assertEqual(attempt["delay_sec"], 2.0)
        self.assertIn("category = ANY(%s)", cursor.queries[5][0])
        self.assertEqual(cursor.queries[5][1], (4, 10, ["med66"]))
        self.assertIn("section_id, section_title", cursor.queries[6][0])
        self.assertEqual(cursor.queries[6][1][4], "Revision — Lecture 1")
        self.assertEqual(cursor.queries[6][1][6:9], (30, 2.0, 10))
        self.assertEqual(execute_values_mock.call_args.args[2][0][2], "[med66] Selected question")

    def test_stop_marks_latest_active_attempt_stopped(self):
        cursor = _ScriptedCursor([(11, "Revision", 123, None)])
        with patch("api.index.PooledConn", return_value=_Connection(cursor)):
            stopped = _stop_latest_collective_quiz_attempt(42)

        self.assertEqual(stopped, {
            "attempt_id": 11,
            "quiz_title": "Revision",
            "message_id": 123,
            "poll_id": None,
        })
        self.assertIn("status = 'stopped'", cursor.queries[1][0])

    def test_long_questions_use_telegram_message_limit_not_poll_limit(self):
        long_question = "Q" * 301
        rows = [(7, long_question, "A", "B", "-", "-", None, 0, "", "mcq", "")]
        req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[7])
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(rows))),
        ):
            _, questions = _collective_question_snapshots(req, {"role": "owner"})

        self.assertEqual(questions[0]["question"], long_question)

        written_rows = [(8, long_question, "-", "-", "-", "-", None, 0, "", "written", "Model answer")]
        written_req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[8])
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(written_rows))),
        ):
            _, written_questions =             _collective_question_snapshots(written_req, {"role": "owner"})

        self.assertEqual(written_questions[0]["question"], long_question)

        too_long_req = CollectiveQuizSaveReq(title="Revision", bank_id=4, question_ids=[9])
        too_long_rows = [(9, "Q" * 4097, "A", "B", "-", "-", None, 0, "", "mcq", "")]
        with (
            patch("api.index.get_bank_record", return_value={"id": 4, "name": "Bank"}),
            patch("api.index.PooledConn", return_value=_Connection(_Cursor(too_long_rows))),
        ):
            with self.assertRaises(HTTPException) as raised:
                _collective_question_snapshots(too_long_req, {"role": "owner"})

        self.assertIn("4096", raised.exception.detail)

    def test_long_mcq_question_is_sent_before_short_telegram_poll(self):
        question = "What is the function of the mitochondria? " + ("Additional context. " * 15)
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        question_row = (
            42,
            "Revision",
            60,
            0,
            question,
            ["A", "B"],
            0,
            "",
            "mcq",
            "",
            "classic",
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ) as threadpool:
            asyncio.run(_send_collective_quiz_question(bot, 1, 6))

        bot.send_message.assert_awaited_once_with(chat_id=42, text=question)
        poll_question = bot.send_poll.await_args.kwargs["question"]
        self.assertLessEqual(len(poll_question), 300)
        self.assertIn("Question 7", poll_question)
        self.assertEqual(threadpool.await_args_list[1].args[1:], (1, 6, "poll-1", 123, 60))

    def test_long_mcq_options_are_shown_in_message_with_short_poll_choices(self):
        long_option = "A complete answer option that exceeds Telegram's poll limit. " * 3
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=456)),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        question_row = (
            42,
            "Revision",
            60,
            0,
            "Choose the best answer",
            [long_option, "Short option"],
            0,
            "",
            "mcq",
            "",
            "classic",
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        self.assertIn(long_option, bot.send_message.await_args.kwargs["text"])
        self.assertEqual(bot.send_poll.await_args.kwargs["options"], ["A", "B"])
        self.assertEqual(bot.send_poll.await_args.kwargs["correct_option_id"], 0)
        self.assertEqual(bot.send_poll.await_args.kwargs["reply_to_message_id"], 456)

    def test_classic_written_question_uses_quiz_poll_with_answer_explanation(self):
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=456)),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        question_row = (
            42,
            "Revision",
            60,
            0,
            "Essay prompt",
            ["Yes, I solved it", "No, I did not"],
            0,
            "",
            "written",
            "Reference answer",
            "classic",
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        sent = bot.send_poll.await_args.kwargs
        self.assertEqual(sent["question"], "Essay prompt")
        self.assertEqual(
            sent["description"],
            "Answer: <tg-spoiler>Reference answer</tg-spoiler>",
        )
        self.assertEqual(sent["description_parse_mode"], "HTML")
        self.assertEqual(sent["options"], ["Yes, I solved it", "No, I did not"])
        self.assertEqual(sent["type"], "quiz")
        self.assertEqual(sent["correct_option_id"], 0)
        self.assertNotIn("explanation", sent)
        self.assertEqual(sent["open_period"], 60)
        bot.send_message.assert_not_awaited()

    def test_reveal_written_question_also_blurs_answer_in_description(self):
        question_row = (
            42,
            "Essay prompt",
            60,
            0,
            "Question",
            ["Yes, I solved it", "No, I did not"],
            0,
            "",
            "written",
            "Model answer",
            "reveal",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=15)),
            send_poll=AsyncMock(),
        )
        calls = []

        async def threadpool_stub(function, *args, **kwargs):
            if function.__name__ == "_load_collective_quiz_attempt_question":
                return question_row
            calls.append((function.__name__, args))

        with (
            patch("api.index.run_in_threadpool", new=AsyncMock(side_effect=threadpool_stub)),
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        sent = bot.send_poll.await_args.kwargs
        self.assertEqual(sent["question"], "Question")
        self.assertEqual(
            sent["description"],
            "Answer: <tg-spoiler>Model answer</tg-spoiler>",
        )
        self.assertEqual(sent["description_parse_mode"], "HTML")
        self.assertEqual(sent["options"], ["Yes, I solved it", "No, I did not"])
        self.assertNotIn("explanation", sent)
        self.assertIn("<tg-spoiler>Model answer</tg-spoiler>", sent["description"])
        bot.send_message.assert_not_awaited()
        self.assertEqual(calls[0][0], "_save_collective_quiz_poll")

    def test_long_written_answer_is_preserved_when_description_limit_is_exceeded(self):
        long_answer = "Model answer " * 100
        question_row = (
            42,
            "Essay prompt",
            60,
            0,
            "Question",
            ["Yes, I solved it", "No, I did not"],
            0,
            "",
            "written",
            long_answer,
            "classic",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        self.assertEqual(
            bot.send_poll.await_args.kwargs["description"],
            "Answer: <tg-spoiler>Full answer is in the message below.</tg-spoiler>",
        )
        bot.send_message.assert_awaited_once_with(
            chat_id=42,
            text=f"Answer: <tg-spoiler>{long_answer.strip()}</tg-spoiler>",
            parse_mode="HTML",
        )

    def test_long_written_question_uses_description_fallback_and_preserves_full_text(self):
        long_question = "Essay prompt " * 100
        question_row = (
            42,
            "Revision",
            60,
            0,
            long_question,
            ["Yes, I solved it", "No, I did not"],
            0,
            "",
            "written",
            "Model answer",
            "classic",
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=456)),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        self.assertEqual(
            bot.send_poll.await_args.kwargs["description"],
            "Answer: <tg-spoiler>Model answer</tg-spoiler>",
        )
        self.assertEqual(bot.send_poll.await_args.kwargs["description_parse_mode"], "HTML")
        self.assertEqual(
            bot.send_poll.await_args.kwargs["question"],
            "Question 1: written question",
        )
        self.assertEqual(bot.send_message.await_args.kwargs["text"], long_question.strip())

    def test_poll_has_no_open_period_when_timer_is_disabled(self):
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_poll=AsyncMock(return_value=SimpleNamespace(
                poll=SimpleNamespace(id="poll-1"),
                message_id=123,
            )),
        )
        question_row = (
            42,
            "Revision",
            0,
            0,
            "Question",
            ["A", "B"],
            0,
            "",
            "mcq",
            "",
            "classic",
        )
        with patch(
            "api.index.run_in_threadpool",
            new_callable=AsyncMock,
            side_effect=[question_row, None],
        ):
            asyncio.run(_send_collective_quiz_question(bot, 1, 0))

        self.assertNotIn("open_period", bot.send_poll.await_args.kwargs)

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
        participant = (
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

        class ParticipantCursor(_ScriptedCursor):
            def __init__(self):
                super().__init__([(True,), (5,), (10, 9, 8, 2, 0.72)])
                self.all_rows = [
                    [],
                    [participant],
                    [],
                    [(42, 0, "started", 0, "Question", ["A", "B"], "mcq", 1, True)],
                ]

            def fetchall(self):
                return self.all_rows.pop(0)

        cursor = ParticipantCursor()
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
        self.assertEqual(result["participants"][0]["answers"][0]["answer"], "B")
        self.assertIn(
            "correct_count::numeric / NULLIF(question_count, 0) DESC",
            cursor.queries[2][0],
        )
        self.assertIn(
            "id, telegram_user_id, current_position, status",
            cursor.queries[-1][0],
        )

    def test_participant_endpoint_hides_individuals_when_tracking_is_disabled(self):
        class NoTrackingCursor(_ScriptedCursor):
            def __init__(self):
                super().__init__([(False,), (2,), (1, 1, 1, 0, 0.5)])
                self.all_rows = [[], [(42, "Participant", "participant", 1, 1, 2, None, 1,
                                       "completed", 1, 0, 0, None, None)], []]

            def fetchall(self):
                return self.all_rows.pop(0)

        cursor = NoTrackingCursor()
        with (
            patch("api.index.verify_actor", return_value={
                "role": "admin",
                "can_manage_collective_quizzes": True,
            }),
            patch("api.index.PooledConn", return_value=_Connection(cursor)),
        ):
            result = get_collective_quiz_participants(9, "valid-init-data")

        self.assertFalse(result["track_responses"])
        self.assertEqual(result["stats"]["participants_started"], 1)
        self.assertEqual(result["participants"], [])


if __name__ == "__main__":
    unittest.main()
