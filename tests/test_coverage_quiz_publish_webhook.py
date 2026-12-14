"""Coverage tests for area B: collective quizzes, batch publish jobs,
webhook dedupe/secret handling, and bot commands/callbacks/poll answers.

Everything is mocked (scripted DB cursors, fake Telegram objects); no
network or real database is touched. Parametrised matrices use subTest.
A few tests are marked @unittest.expectedFailure: they encode the desired
behaviour for real bugs found while writing this suite (see the module
docstring notes in those tests) so the suite stays green until fixed,
then fails loudly as an unexpected success.
"""

import asyncio
import json
import math
import os
import re
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

import api.index as index


# --------------------------------------------------------------------------
# Fakes / helpers
# --------------------------------------------------------------------------

class FakeCursor:
    """Scripted cursor: queued fetchone/fetchall results and rowcounts."""

    def __init__(self, one=(), all_rows=(), rowcounts=()):
        self.one = list(one)
        self.all_rows = list(all_rows)
        self.rowcounts = list(rowcounts)
        self.queries = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.queries.append((query, params))
        if self.rowcounts:
            self.rowcount = self.rowcounts.pop(0)

    def fetchone(self):
        return self.one.pop(0) if self.one else None

    def fetchall(self):
        return self.all_rows.pop(0) if self.all_rows else []


class FakeConn:
    def __init__(self, cursor=None):
        self.cursor_instance = cursor or FakeCursor()
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def pooled(conn):
    """PooledConn replacement returning one conn (or a queue of conns)."""
    if isinstance(conn, (list, tuple)):
        queue = list(conn)
        return lambda readonly=False: queue.pop(0)
    return lambda readonly=False: conn


class Dispatch:
    """run_in_threadpool replacement dispatching on the function name.

    Values are queues; an Exception instance is raised, anything else is
    returned. Every call is recorded as (name, args, kwargs).
    """

    def __init__(self, mapping=None):
        self.mapping = {k: list(v) for k, v in (mapping or {}).items()}
        self.calls = []

    async def __call__(self, function, *args, **kwargs):
        name = getattr(function, "__name__", str(function))
        self.calls.append((name, args, kwargs))
        queue = self.mapping.get(name)
        if not queue:
            raise AssertionError(f"unexpected threadpool call: {name}{args}")
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def names(self):
        return [c[0] for c in self.calls]


class StateIsolation:
    """Save/restore the module-level mutable state these areas share."""

    def setUp(self):
        super().setUp()
        self._saved_controls = dict(index._job_controls)
        self._saved_active = set(index._active_publish_jobs)
        self._saved_processed = dict(index._processed_update_ids)
        self._saved_inflight = dict(index._inflight_update_ids)
        self._saved_prune = index._dedupe_last_prune
        index._job_controls.clear()
        index._active_publish_jobs.clear()
        index._processed_update_ids.clear()
        index._inflight_update_ids.clear()

    def tearDown(self):
        index._job_controls.clear()
        index._job_controls.update(self._saved_controls)
        index._active_publish_jobs.clear()
        index._active_publish_jobs.update(self._saved_active)
        index._processed_update_ids.clear()
        index._processed_update_ids.update(self._saved_processed)
        index._inflight_update_ids.clear()
        index._inflight_update_ids.update(self._saved_inflight)
        index._dedupe_last_prune = self._saved_prune
        super().tearDown()


def make_user(user_id=42, first_name="Test", last_name="", username="tester"):
    return SimpleNamespace(
        id=user_id, first_name=first_name, last_name=last_name, username=username
    )


def make_message(chat_type="private", chat_id=42, message_id=99, thread_id=None,
                 title=None):
    return SimpleNamespace(
        reply_text=AsyncMock(),
        chat=SimpleNamespace(type=chat_type, id=chat_id, title=title),
        chat_id=chat_id,
        message_id=message_id,
        message_thread_id=thread_id,
    )


def make_query(data="cq:start:abcdefghij", user=None, message=None):
    return SimpleNamespace(
        data=data,
        from_user=user if user is not None else make_user(),
        message=message if message is not None else make_message(),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


def make_update(message=None, user=None, chat=None, callback_query=None,
                poll_answer=None, poll=None):
    return SimpleNamespace(
        effective_message=message,
        effective_user=user,
        effective_chat=chat,
        callback_query=callback_query,
        poll_answer=poll_answer,
        poll=poll,
        message=message,
    )


def make_bot():
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=555)),
        send_poll=AsyncMock(return_value=SimpleNamespace(
            poll=SimpleNamespace(id="poll-1"), message_id=123)),
        stop_poll=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


def make_context(args=None, bot=None):
    return SimpleNamespace(args=list(args or []), bot=bot or make_bot())


_HANDLERS_CACHE = {}


def bot_handlers(webapp_url="https://example.com"):
    """Extract the real handler callbacks registered by build_bot_app.

    Proxy env vars are cleared while building: httpx chokes on the
    bracketed IPv6 entries in this environment's no_proxy, which is
    unrelated to the code under test.
    """
    if webapp_url not in _HANDLERS_CACHE:
        proxy_vars = {
            k: "" for k in (
                "http_proxy", "https_proxy", "all_proxy", "no_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            )
        }
        with patch.dict(os.environ, proxy_vars), patch.object(
            index, "BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
        ):
            app = index.build_bot_app(webapp_url)
        handlers = {}
        for group in app.handlers.values():
            for handler in group:
                handlers[handler.callback.__name__] = handler
        handlers["_error_handler"] = next(iter(app.error_handlers))
        handlers["_app"] = app
        _HANDLERS_CACHE[webapp_url] = handlers
    return _HANDLERS_CACHE[webapp_url]


def handler(name, webapp_url="https://example.com"):
    return bot_handlers(webapp_url)[name].callback


OWNER = {"role": "owner", "user_id": 1, "name": "Owner", "tag": "owner"}
ADMIN = {
    "role": "admin", "user_id": 25, "name": "Admin", "tag": "admin",
    "can_publish": True, "can_manage_admins": False,
    "can_manage_collective_quizzes": True, "can_edit_others_banks": False,
}


def mcq_row(qid=8, question="Q?", options=("A", "B"), correct=0, q_type="mcq",
            explanation="", written_answer="", category="", options_json=None):
    opts = list(options) + ["-"] * (4 - len(options))
    return (qid, question, opts[0], opts[1], opts[2], opts[3], options_json,
            correct, explanation, q_type, written_answer, category)


def snapshot_req(**overrides):
    data = {"title": "Revision", "bank_id": 4, "question_ids": [8]}
    data.update(overrides)
    return index.CollectiveQuizSaveReq(**data)


def run_snapshots(req, actor=None, rows=None, bank=None):
    conn = FakeConn(FakeCursor(all_rows=[rows if rows is not None else [mcq_row()]]))
    with patch.object(index, "get_bank_record",
                      return_value=bank if bank is not None else
                      {"id": 4, "name": "Bank", "owner_id": 1}), \
            patch.object(index, "PooledConn", pooled(conn)):
        return index._collective_question_snapshots(req, actor or dict(OWNER))


# --------------------------------------------------------------------------
# Collective quiz creation validation
# --------------------------------------------------------------------------

class CollectiveCreateValidationTests(StateIsolation, unittest.TestCase):
    def test_question_timer_bounds_matrix(self):
        for timer in (0, 5, 6, 60, 599, 600):
            with self.subTest(timer=timer, valid=True):
                _, questions = run_snapshots(snapshot_req(question_timer=timer))
                self.assertEqual(len(questions), 1)
        for timer in (1, 4, -1, -600, 601, 10000):
            with self.subTest(timer=timer, valid=False):
                with patch.object(index, "get_bank_record") as bank_lookup:
                    with self.assertRaises(HTTPException) as raised:
                        index._collective_question_snapshots(
                            snapshot_req(question_timer=timer), dict(OWNER))
                self.assertEqual(raised.exception.status_code, 400)
                bank_lookup.assert_not_called()

    def test_delay_bounds_matrix(self):
        for delay in (0, 1, 2, 3, 5, 0.0, 2.0, 5.0):
            with self.subTest(delay=delay, valid=True):
                run_snapshots(snapshot_req(delay_sec=delay))
        for delay in (0.5, 1.5, 4, 6, -1, 60):
            with self.subTest(delay=delay, valid=False):
                with self.assertRaises(HTTPException) as raised:
                    index._collective_question_snapshots(
                        snapshot_req(delay_sec=delay), dict(OWNER))
                self.assertEqual(raised.exception.status_code, 400)

    def test_title_bounds_matrix(self):
        for title in ("x", "x" * 120, "  padded title  "):
            with self.subTest(title_len=len(title), valid=True):
                run_snapshots(snapshot_req(title=title))
        for title in ("", "   ", "x" * 121, "x" * 500):
            with self.subTest(title_len=len(title), valid=False):
                with self.assertRaises(HTTPException) as raised:
                    index._collective_question_snapshots(
                        snapshot_req(title=title), dict(OWNER))
                self.assertEqual(raised.exception.status_code, 400)

    def test_question_count_bounds(self):
        cases = [
            # (question_ids, participant_selects, participant_ids, valid)
            ([], False, [], False),
            ([8], False, [], True),
            (list(range(1, 201)), False, [], True),          # classic max 200
            (list(range(1, 202)), False, [], False),         # classic 201
            (list(range(1, 202)), True, [1], True),          # topics raises cap
            (list(range(1, 10002)), True, [1], False),       # topics max 10000
        ]
        for qids, selects, participant_ids, valid in cases:
            with self.subTest(count=len(qids), selects=selects, valid=valid):
                req = snapshot_req(
                    question_ids=qids,
                    participant_selects_topics=selects,
                    participant_question_ids=participant_ids,
                )
                if not valid:
                    with self.assertRaises(HTTPException) as raised:
                        index._collective_question_snapshots(req, dict(OWNER))
                    self.assertEqual(raised.exception.status_code, 400)
                else:
                    rows = [mcq_row(qid=q) for q in qids]
                    _, questions = run_snapshots(req, rows=rows)
                    self.assertEqual(len(questions), len(qids))

    def test_duplicate_and_participant_subset_validation(self):
        cases = [
            ({"question_ids": [8, 8]}, False),
            ({"question_ids": [8, 9, 8]}, False),
            ({"participant_selects_topics": True,
              "participant_question_ids": []}, False),
            ({"participant_selects_topics": True,
              "participant_question_ids": [99]}, False),
            ({"participant_selects_topics": True,
              "participant_question_ids": [8, 8]}, False),
            ({"participant_configures_timing": True}, False),  # needs topics
            ({"participant_selects_topics": True,
              "participant_configures_timing": True,
              "participant_question_ids": [8]}, True),
            # participant ids are ignored (but dedup-checked) without topics
            ({"participant_question_ids": [99]}, True),
        ]
        for overrides, valid in cases:
            with self.subTest(overrides=overrides, valid=valid):
                req = snapshot_req(**overrides)
                if valid:
                    run_snapshots(req)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        index._collective_question_snapshots(req, dict(OWNER))
                    self.assertEqual(raised.exception.status_code, 400)

    def test_bank_access_matrix(self):
        banks = {
            "missing": None,
            "owner_bank": {"id": 4, "name": "B", "owner_id": 1, "owner_name": "O"},
            "admin_own": {"id": 4, "name": "B", "owner_id": 25, "owner_name": "A"},
            "other_admin": {"id": 4, "name": "B", "owner_id": 30, "owner_name": "X"},
            "legacy_unowned": {"id": 4, "name": "B", "owner_id": None},
        }
        actors = {
            "owner": dict(OWNER),
            "admin": dict(ADMIN),
            "admin_editor": dict(ADMIN, can_edit_others_banks=True),
        }
        expected = {
            ("missing", "owner"): 404, ("missing", "admin"): 404,
            ("missing", "admin_editor"): 404,
            ("owner_bank", "owner"): None, ("owner_bank", "admin"): 403,
            ("owner_bank", "admin_editor"): None,
            ("admin_own", "owner"): None, ("admin_own", "admin"): None,
            ("admin_own", "admin_editor"): None,
            ("other_admin", "owner"): None, ("other_admin", "admin"): 403,
            ("other_admin", "admin_editor"): None,
            ("legacy_unowned", "owner"): None,
            ("legacy_unowned", "admin"): 403,
            ("legacy_unowned", "admin_editor"): 403,
        }
        for (bank_name, actor_name), status in expected.items():
            with self.subTest(bank=bank_name, actor=actor_name):
                conn = FakeConn(FakeCursor(all_rows=[[mcq_row()]]))
                with patch.object(index, "get_bank_record",
                                  return_value=banks[bank_name]), \
                        patch.object(index, "PooledConn", pooled(conn)):
                    if status is None:
                        index._collective_question_snapshots(
                            snapshot_req(), actors[actor_name])
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index._collective_question_snapshots(
                                snapshot_req(), actors[actor_name])
                        self.assertEqual(raised.exception.status_code, status)

    def test_question_row_validation_matrix(self):
        cases = [
            ("missing_from_bank", [mcq_row(qid=9)], 400),
            ("title_row_selected",
             [mcq_row(qid=8, q_type="title", options=("-", "-"))], 400),
            ("unknown_type", [mcq_row(q_type="essay")], 400),
            ("one_option", [mcq_row(options=("A",))], 400),
            ("no_options", [mcq_row(options=("-", "-"))], 400),
            ("empty_text", [mcq_row(question="   ")], 400),
            ("correct_negative", [mcq_row(correct=-1)], 400),
            ("correct_out_of_range", [mcq_row(correct=2)], 400),
            ("correct_none", [mcq_row(correct=None)], 400),
            ("correct_string", [mcq_row(correct="0")], 400),
            ("question_4097", [mcq_row(question="Q" * 4097)], 400),
            ("question_4096", [mcq_row(question="Q" * 4096)], None),
            ("written_no_answer",
             [mcq_row(q_type="written", options=("-", "-"))], None),
            ("written_too_long_classic",
             [mcq_row(q_type="written", options=("-", "-"),
                      question="Q" * 4000, written_answer="A" * 200)], 400),
            ("written_long_reveal_ok",
             [mcq_row(q_type="written", options=("-", "-"),
                      question="Q" * 4000, written_answer="A" * 200)], None),
            ("long_explanation_accepted",
             [mcq_row(explanation="E" * 500)], None),
            ("uppercase_type", [mcq_row(q_type="MCQ")], None),
        ]
        for name, rows, status in cases:
            with self.subTest(case=name):
                overrides = {}
                if name == "written_long_reveal_ok":
                    overrides["written_delivery_method"] = "reveal"
                req = snapshot_req(**overrides)
                if status is None:
                    _, questions = run_snapshots(req, rows=rows)
                    self.assertEqual(len(questions), 1)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        run_snapshots(req, rows=rows)
                    self.assertEqual(raised.exception.status_code, status)

    def test_options_sources_and_participant_visibility(self):
        json_options = json.dumps(["x", "y", "z"])
        cases = [
            ("options_json_string", mcq_row(options_json=json_options, correct=2),
             ["x", "y", "z"], 2),
            ("options_json_list", mcq_row(options_json=["x", "y"]), ["x", "y"], 0),
            ("options_json_too_few_falls_back",
             mcq_row(options_json=["only"], options=("A", "B")), ["A", "B"], 0),
            ("legacy_columns_trimmed",
             mcq_row(options=(" A ", "B", "-", "")), ["A", "B"], 0),
        ]
        for name, row, options, correct in cases:
            with self.subTest(case=name):
                _, questions = run_snapshots(snapshot_req(), rows=[row])
                self.assertEqual(questions[0]["options"], options)
                self.assertEqual(questions[0]["correct_idx"], correct)

        rows = [mcq_row(qid=8), mcq_row(qid=9)]
        for selects, participant_ids, expected in (
            (False, [], [True, True]),
            (True, [9], [False, True]),
            (True, [8, 9], [True, True]),
        ):
            with self.subTest(selects=selects, participant_ids=participant_ids):
                req = snapshot_req(question_ids=[8, 9],
                                   participant_selects_topics=selects,
                                   participant_question_ids=participant_ids)
                _, questions = run_snapshots(req, rows=rows)
                self.assertEqual(
                    [q["participant_visible"] for q in questions], expected)

    def test_section_metadata_follows_title_rows(self):
        rows = [
            mcq_row(qid=8, category="med1"),
            mcq_row(qid=10, question="Lecture 2", q_type="title",
                    options=("-", "-")),
            mcq_row(qid=9, category="med2"),
            mcq_row(qid=11, question="  ", q_type="title", options=("-", "-")),
            mcq_row(qid=12),
        ]
        req = snapshot_req(question_ids=[12, 8, 9])  # request order preserved
        _, questions = run_snapshots(req, rows=rows)
        self.assertEqual([q["source_question_id"] for q in questions], [12, 8, 9])
        by_id = {q["source_question_id"]: q for q in questions}
        self.assertEqual(by_id[8]["section_id"], 0)
        self.assertEqual(by_id[9]["section_title"], "Lecture 2")
        self.assertEqual(by_id[9]["category"], "med2")
        self.assertEqual(by_id[12]["section_id"], 11)
        self.assertNotEqual(by_id[12]["section_title"], "")

    @unittest.expectedFailure
    def test_eleven_options_are_rejected_not_silently_truncated(self):
        # BUG: unpack_row_options truncates to 10, so the explicit
        # ">10 options" validation in _collective_question_snapshots is
        # dead code and an 11-option question is silently altered.
        row = mcq_row(options_json=[f"o{i}" for i in range(11)], correct=0)
        with self.assertRaises(HTTPException):
            run_snapshots(snapshot_req(), rows=[row])


class CollectiveQuizEndpointTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def test_create_permission_and_success_matrix(self):
        for actor, status in (
            (dict(OWNER), None),
            (dict(ADMIN), None),
            (dict(ADMIN, can_manage_collective_quizzes=False), 403),
            ({"role": "admin", "user_id": 9}, 403),
        ):
            with self.subTest(role=actor["role"], status=status):
                conn = FakeConn(FakeCursor(one=[(77,)]))
                with patch.object(index, "verify_actor", return_value=actor), \
                        patch.object(index, "_collective_question_snapshots",
                                     return_value=({"id": 4, "name": "Bank"},
                                                   [{"q": 1}])) as snapshots, \
                        patch.object(index, "_telegram_bot_username",
                                     new=AsyncMock(return_value="quizbot")), \
                        patch.object(index, "PooledConn", pooled(conn)), \
                        patch.object(index, "_insert_collective_quiz_questions") as insert, \
                        patch.object(index, "write_audit_log") as audit:
                    if status is None:
                        result = await index.create_collective_quiz(
                            snapshot_req(title="  Revision  "), "init")
                        self.assertEqual(result["id"], 77)
                        self.assertRegex(
                            result["share_url"],
                            r"^https://t\.me/quizbot\?start=cq_[A-Za-z0-9_-]{10,50}$")
                        insert.assert_called_once()
                        audit.assert_called_once()
                        # title is stripped before storage
                        self.assertEqual(conn.cursor_instance.queries[0][1][2],
                                         "Revision")
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            await index.create_collective_quiz(
                                snapshot_req(), "init")
                        self.assertEqual(raised.exception.status_code, status)
                        snapshots.assert_not_called()

    async def test_create_rejects_bad_delivery_method_bypassing_model(self):
        req = index.CollectiveQuizSaveReq.model_construct(
            title="T", bank_id=4, question_ids=[8],
            written_delivery_method="bogus")
        with patch.object(index, "verify_actor", return_value=dict(OWNER)):
            with self.assertRaises(HTTPException) as raised:
                await index.create_collective_quiz(req, "init")
        self.assertEqual(raised.exception.status_code, 400)
        # The pydantic model itself also rejects it at the API boundary.
        with self.assertRaises(ValidationError):
            snapshot_req(written_delivery_method="bogus")

    async def test_bot_username_cache_and_missing_username(self):
        bot_app = SimpleNamespace(bot=SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="quizbot"))))
        with patch.object(index, "_bot_username_cache", ""), \
                patch.object(index, "_get_shared_bot_app",
                             new=AsyncMock(return_value=bot_app)):
            self.assertEqual(await index._telegram_bot_username(), "quizbot")
            self.assertEqual(index._bot_username_cache, "quizbot")
        with patch.object(index, "_bot_username_cache", "cached"), \
                patch.object(index, "_get_shared_bot_app",
                             new=AsyncMock()) as get_app:
            self.assertEqual(await index._telegram_bot_username(), "cached")
            get_app.assert_not_awaited()
        bot_app.bot.get_me = AsyncMock(
            return_value=SimpleNamespace(username=None))
        with patch.object(index, "_bot_username_cache", ""), \
                patch.object(index, "_get_shared_bot_app",
                             new=AsyncMock(return_value=bot_app)):
            with self.assertRaises(HTTPException) as raised:
                await index._telegram_bot_username()
        self.assertEqual(raised.exception.status_code, 503)

    def test_update_delete_status_get_list_settings_matrix(self):
        actor = dict(OWNER)
        # update: missing quiz / success
        for existing, status in ((None, 404), (("Old",), None)):
            with self.subTest(op="update", existing=bool(existing)):
                conn = FakeConn(FakeCursor(one=[existing]))
                with patch.object(index, "verify_actor", return_value=actor), \
                        patch.object(index, "_collective_question_snapshots",
                                     return_value=({"id": 4, "name": "B"}, [])), \
                        patch.object(index, "PooledConn", pooled(conn)), \
                        patch.object(index, "_insert_collective_quiz_questions"), \
                        patch.object(index, "write_audit_log"):
                    if status:
                        with self.assertRaises(HTTPException) as raised:
                            index.update_collective_quiz(9, snapshot_req(), "i")
                        self.assertEqual(raised.exception.status_code, status)
                    else:
                        self.assertEqual(
                            index.update_collective_quiz(9, snapshot_req(), "i"),
                            {"status": "ok"})
                        self.assertEqual(conn.commits, 1)
        # delete / status toggle: missing / success
        for op in ("delete", "status"):
            for row, status in ((None, 404), (("Quiz",), None)):
                with self.subTest(op=op, found=bool(row)):
                    conn = FakeConn(FakeCursor(one=[row]))
                    with patch.object(index, "verify_actor", return_value=actor), \
                            patch.object(index, "PooledConn", pooled(conn)), \
                            patch.object(index, "write_audit_log"):
                        call = (lambda: index.delete_collective_quiz(9, "i")
                                if op == "delete" else
                                index.set_collective_quiz_status(
                                    9, index.CollectiveQuizStatusReq(
                                        is_active=False), "i"))
                        if status:
                            with self.assertRaises(HTTPException) as raised:
                                call()
                            self.assertEqual(raised.exception.status_code, status)
                        else:
                            self.assertEqual(call(), {"status": "ok"})
        # get one: missing / full mapping
        quiz_row = (9, "Quiz", 4, "Bank", 2, 60, True, False, True,
                    "https://t.me/b?start=cq_x", True, None, True, False,
                    True, False)
        for one, all_rows, status in (
            ([None], [], 404),
            ([quiz_row], [[(8,), (9,)], [(9,)]], None),
        ):
            with self.subTest(op="get", status=status):
                conn = FakeConn(FakeCursor(one=one, all_rows=all_rows))
                with patch.object(index, "verify_actor", return_value=actor), \
                        patch.object(index, "PooledConn", pooled(conn)):
                    if status:
                        with self.assertRaises(HTTPException):
                            index.get_collective_quiz(9, "i")
                    else:
                        result = index.get_collective_quiz(9, "i")
                        self.assertEqual(result["question_ids"], [8, 9])
                        self.assertEqual(result["participant_question_ids"], [9])
                        self.assertEqual(result["written_delivery_method"],
                                         "classic")
        # list mapping incl. None created_at / delivery method
        created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [
            (9, "Quiz", 4, "Bank", 0, 60, False, False, True, "url", created,
             10, 5, 3, 4, 1, True, "reveal", True, True, True, False),
            (8, "Old", 4, "Bank", 0, 0, False, False, False, "url2", None,
             0, 0, 0, 0, 0, False, None, False, False, False, False),
        ]
        conn = FakeConn(FakeCursor(all_rows=[rows]))
        with patch.object(index, "verify_actor", return_value=actor), \
                patch.object(index, "PooledConn", pooled(conn)):
            listed = index.list_collective_quizzes("i")
        self.assertEqual(listed[0]["participants_started"], 5)
        self.assertEqual(listed[0]["created_at"], created.isoformat())
        self.assertIsNone(listed[1]["created_at"])
        self.assertEqual(listed[1]["written_delivery_method"], "classic")
        # settings get default / stored, update round-trip
        for row, expected in ((None, True), ((False,), False), ((True,), True)):
            with self.subTest(op="settings_get", row=row):
                conn = FakeConn(FakeCursor(one=[row]))
                with patch.object(index, "verify_actor", return_value=actor), \
                        patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index.get_collective_quiz_settings("i"),
                        {"show_start_catalog": expected})
        for enabled in (True, False):
            with self.subTest(op="settings_put", enabled=enabled):
                conn = FakeConn(FakeCursor())
                with patch.object(index, "verify_actor", return_value=actor), \
                        patch.object(index, "PooledConn", pooled(conn)), \
                        patch.object(index, "write_audit_log"):
                    self.assertEqual(
                        index.update_collective_quiz_settings(
                            index.CollectiveQuizSettingsReq(
                                show_start_catalog=enabled), "i"),
                        {"show_start_catalog": enabled})
                    self.assertEqual(conn.commits, 1)

    def test_endpoints_require_collective_permission(self):
        denied = dict(ADMIN, can_manage_collective_quizzes=False)
        calls = [
            ("list", lambda: index.list_collective_quizzes("i")),
            ("get", lambda: index.get_collective_quiz(9, "i")),
            ("participants",
             lambda: index.get_collective_quiz_participants(9, "i")),
            ("delete", lambda: index.delete_collective_quiz(9, "i")),
            ("settings", lambda: index.get_collective_quiz_settings("i")),
        ]
        for name, call in calls:
            with self.subTest(endpoint=name):
                with patch.object(index, "verify_actor", return_value=denied), \
                        patch.object(index, "PooledConn") as pooled_conn:
                    with self.assertRaises(HTTPException) as raised:
                        call()
                self.assertEqual(raised.exception.status_code, 403)
                pooled_conn.assert_not_called()


# --------------------------------------------------------------------------
# Collective attempt lifecycle: create / resume / advance / stop / expiry
# --------------------------------------------------------------------------

QUIZ_ROW = (4, "Revision", 60, 0, False, False, True, "classic",
            False, False, False)


def create_attempt(one, all_rows=(), user=None, setup_message_id=None,
                   rowcounts=()):
    conn = FakeConn(FakeCursor(one=one, all_rows=all_rows, rowcounts=rowcounts))
    with patch.object(index, "PooledConn", pooled(conn)), \
            patch.object(index, "execute_values") as execute_values:
        result = index._create_collective_quiz_attempt(
            "quiz-token", user or make_user(),
            setup_message_id=setup_message_id)
    return result, conn, execute_values


class CollectiveAttemptCreateTests(StateIsolation, unittest.TestCase):
    def test_missing_or_inactive_quiz_returns_none(self):
        for quiz in (None, QUIZ_ROW[:6] + (False,) + QUIZ_ROW[7:]):
            with self.subTest(quiz=bool(quiz)):
                result, conn, execute_values = create_attempt([quiz])
                self.assertIsNone(result)
                execute_values.assert_not_called()

    def test_resume_existing_attempt_is_double_start_safe(self):
        active = (11, 3, "poll-9", 321, 30, 2.0, "Revision — Lec", 10, "Lec")
        result, conn, execute_values = create_attempt([QUIZ_ROW, active])
        self.assertTrue(result["resumed"])
        self.assertEqual(result["attempt_id"], 11)
        self.assertEqual(result["position"], 3)
        self.assertEqual(result["previous_poll_id"], "poll-9")
        self.assertEqual(result["previous_message_id"], 321)
        self.assertEqual(result["question_timer"], 30)
        self.assertEqual(conn.commits, 1)
        execute_values.assert_not_called()
        # advisory lock serialises concurrent starts for (token, user)
        self.assertIn("pg_advisory_xact_lock", conn.cursor_instance.queries[0][0])
        self.assertEqual(conn.cursor_instance.queries[0][1], ("quiz-token", "42"))

    def test_topics_quiz_requires_valid_setup_session(self):
        quiz = QUIZ_ROW[:8] + (True, True, False)
        cases = [
            ("no_setup_message", [quiz, None], [], None, None),
            ("setup_missing", [quiz, None, None], [], 777, None),
            ("no_categories_selected",
             [quiz, None, (10, [], 30, 2.0, "Lec")], [], 777, None),
            ("category_not_available",
             [quiz, None, (10, ["nope"], 30, 2.0, "Lec")],
             [[("med66",)]], 777, None),
            ("no_questions_for_selection",
             [quiz, None, (10, ["med66"], 30, 2.0, "Lec")],
             [[("med66",)], []], 777, None),
        ]
        for name, one, all_rows, setup_id, expected in cases:
            with self.subTest(case=name):
                result, _, execute_values = create_attempt(
                    one, all_rows, setup_message_id=setup_id)
                self.assertEqual(result, expected)
                execute_values.assert_not_called()

    def test_setup_timing_only_applies_when_participant_configures_it(self):
        question = ("Q", ["A", "B"], 0, "", "mcq", "", "med66")
        for configures, expected_timer, expected_delay in (
            (True, 30, 2.0), (False, 60, 0),
        ):
            with self.subTest(configures_timing=configures):
                quiz = QUIZ_ROW[:8] + (True, configures, False)
                result, conn, _ = create_attempt(
                    [quiz, None, (10, ["med66"], 30, 2.0, "Lec"), (50,)],
                    [[("med66",)], [question]],
                    setup_message_id=777)
                self.assertEqual(result["question_timer"], expected_timer)
                self.assertEqual(result["delay_sec"], expected_delay)
                self.assertFalse(result["resumed"])
                # setup session is consumed on a successful topics start
                self.assertIn("DELETE FROM collective_quiz_setup_sessions",
                              conn.cursor_instance.queries[-1][0])

    def test_classic_attempt_details_and_name_truncation(self):
        questions = [
            ("Q1", '["A", "B"]', 1, "why", "mcq", "", "med66"),
            ("Essay", ["Yes", "No"], 0, "", "written", "Answer", ""),
        ]
        user = make_user(first_name="N" * 200, username="u" * 100)
        quiz = QUIZ_ROW[:10] + (True,)  # show_question_category
        result, conn, execute_values = create_attempt(
            [quiz, None, (50,)], [questions], user=user)
        self.assertEqual(result["position"], 0)
        self.assertIsNone(result["previous_poll_id"])
        insert_params = conn.cursor_instance.queries[4][1]
        self.assertEqual(len(insert_params[2]), 128)   # participant_name
        self.assertEqual(len(insert_params[3]), 64)    # username
        rows = execute_values.call_args.args[2]
        self.assertEqual(rows[0][2], "[med66] Q1")     # category prefix
        self.assertEqual(json.loads(rows[0][3]), ["A", "B"])
        self.assertEqual(json.loads(rows[1][3]),
                         ["Yes, I solved it", "No, I did not"])
        # no setup-session delete for a classic quiz
        self.assertNotIn("DELETE FROM collective_quiz_setup_sessions",
                         conn.cursor_instance.queries[-1][0])

    def test_no_questions_classic_returns_none(self):
        result, _, execute_values = create_attempt([QUIZ_ROW, None], [[]])
        self.assertIsNone(result)
        execute_values.assert_not_called()

    def test_prepare_questions_shuffle_matrix(self):
        base = [
            {"q_type": "mcq", "options": ["a", "b", "c", "d"], "correct_idx": i}
            for i in range(4)
        ] + [{"q_type": "written", "options": ["Yes", "No"], "correct_idx": 0}]
        # no shuffle: order kept, deep-enough copy of options
        prepared = index._prepare_collective_attempt_questions(
            base, shuffle_questions=False, shuffle_options=False)
        self.assertEqual([q["correct_idx"] for q in prepared], [0, 1, 2, 3, 0])
        prepared[0]["options"].append("mutated")
        self.assertEqual(base[0]["options"], ["a", "b", "c", "d"])
        # deterministic option reversal tracks the correct answer each time
        with patch.object(index.random, "shuffle",
                          side_effect=lambda v: v.reverse()):
            prepared = index._prepare_collective_attempt_questions(
                base, shuffle_questions=False, shuffle_options=True)
        for original, shuffled in zip(base, prepared):
            self.assertEqual(
                shuffled["options"][shuffled["correct_idx"]],
                original["options"][original["correct_idx"]])
        self.assertEqual(prepared[4]["options"], ["Yes", "No"])
        # question shuffle only
        with patch.object(index.random, "shuffle",
                          side_effect=lambda v: v.reverse()):
            prepared = index._prepare_collective_attempt_questions(
                base, shuffle_questions=True, shuffle_options=False)
        self.assertEqual(prepared[0]["q_type"], "written")
        self.assertEqual(prepared[-1]["correct_idx"], 0)


class CollectiveAdvanceTests(StateIsolation, unittest.TestCase):
    def advance(self, selected, correct=1, position=0, count=3, track=True,
                active=True, rowcounts=(), question=(1, ["A", "B"]),
                attempt=(11, 4, 42, 0, 3, 123, True, True), **kwargs):
        if attempt is not None:
            attempt = (attempt[0], attempt[1], attempt[2], position, count,
                       attempt[5], active, track)
            question = (correct, question[1]) if question else None
        conn = FakeConn(FakeCursor(one=[attempt, question],
                                   rowcounts=rowcounts))
        with patch.object(index, "PooledConn", pooled(conn)):
            result = index._advance_collective_quiz_attempt(
                kwargs.pop("poll_id", "poll-1"), selected, **kwargs)
        return result, conn

    def test_scoring_and_tracking_matrix(self):
        # (selected, correct_idx, track) -> stored answer + count deltas
        cases = []
        for track in (True, False):
            cases += [
                (1, 1, track, (11, 0, 1 if track else None,
                               True if track else None), (1, 0, 0)),
                (0, 1, track, (11, 0, 0 if track else None,
                               False if track else None), (0, 1, 0)),
                (None, 1, track, (11, 0, None,
                                  False if track else None), (0, 0, 1)),
            ]
        for selected, correct, track, stored, deltas in cases:
            with self.subTest(selected=selected, track=track):
                result, conn = self.advance(selected, correct=correct,
                                            track=track)
                self.assertEqual(result["position"], 1)
                self.assertFalse(result["is_complete"])
                queries = conn.cursor_instance.queries
                self.assertEqual(queries[2][1], stored)
                self.assertEqual(queries[3][1][:3], deltas)
                self.assertEqual(conn.commits, 1)

    def test_completion_at_last_question(self):
        for position, count, complete in ((0, 1, True), (2, 3, True),
                                          (1, 3, False)):
            with self.subTest(position=position, count=count):
                result, conn = self.advance(1, position=position, count=count)
                self.assertEqual(result["is_complete"], complete)
                update = conn.cursor_instance.queries[3][1]
                self.assertEqual(update[4], "completed" if complete else "started")
                self.assertEqual(update[5], complete)

    def test_unknown_duplicate_and_invalid_answers_do_not_advance(self):
        # unknown poll
        result, conn = self.advance(1, attempt=None)
        self.assertIsNone(result)
        self.assertEqual(len(conn.cursor_instance.queries), 1)
        # question row vanished
        result, _ = self.advance(1, question=None)
        self.assertIsNone(result)
        # out-of-range selections
        for selected in (-1, 2, 99):
            with self.subTest(selected=selected):
                result, conn = self.advance(selected)
                self.assertIsNone(result)
                self.assertEqual(len(conn.cursor_instance.queries), 2)
        # duplicate answer: INSERT ... ON CONFLICT DO NOTHING hits rowcount 0
        result, conn = self.advance(1, rowcounts=[1, 1, 0])
        self.assertIsNone(result)
        self.assertEqual(len(conn.cursor_instance.queries), 3)
        self.assertEqual(conn.commits, 0)

    def test_deactivated_quiz_stops_attempt_without_scoring(self):
        result, conn = self.advance(1, active=False)
        self.assertTrue(result["deactivated"])
        self.assertFalse(result["is_complete"])
        self.assertIn("status = 'stopped'", conn.cursor_instance.queries[1][0])
        self.assertEqual(len(conn.cursor_instance.queries), 2)
        self.assertEqual(conn.commits, 1)

    def test_timeout_path_requires_attempt_and_position(self):
        result, conn = self.advance(None, attempt_id=11, expected_position=0)
        self.assertEqual(result["position"], 1)
        self.assertEqual(conn.cursor_instance.queries[0][1], (11, 0))
        # only one of the pair: falls back to the poll-id lookup
        result, conn = self.advance(None, attempt_id=11)
        self.assertIn("current_poll_id", conn.cursor_instance.queries[0][0])
        self.assertEqual(conn.cursor_instance.queries[0][1], ("poll-1",))


class CollectiveAttemptStateHelperTests(StateIsolation, unittest.TestCase):
    def test_stop_latest_matrix(self):
        for row, rowcounts, expected in (
            (None, (), None),
            ((11, "Quiz", 123, "poll-1"), (), "stopped"),
            ((11, "Quiz", None, None), (1, 0), None),  # lost the race
        ):
            with self.subTest(row=row, rowcounts=rowcounts):
                conn = FakeConn(FakeCursor(one=[row], rowcounts=rowcounts))
                with patch.object(index, "PooledConn", pooled(conn)):
                    result = index._stop_latest_collective_quiz_attempt(42)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result["attempt_id"], 11)
                    self.assertEqual(result["poll_id"], "poll-1")

    def test_latest_poll_and_rowcount_helpers(self):
        for row, expected in ((None, None), (("poll-9",), "poll-9"),
                              ((12345,), "12345")):
            with self.subTest(row=row):
                conn = FakeConn(FakeCursor(one=[row]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._latest_collective_quiz_poll(42), expected)
        for rowcount, expected in ((1, True), (0, False), (2, False)):
            with self.subTest(rowcount=rowcount):
                conn = FakeConn(FakeCursor(rowcounts=[rowcount]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._clear_collective_current_poll(11, "p"), expected)
                conn = FakeConn(FakeCursor(rowcounts=[rowcount]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._collective_attempt_still_active(11, 0, "tok"),
                        expected)
                conn = FakeConn(FakeCursor(rowcounts=[rowcount]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._save_collective_quiz_poll(11, 0, "p", 1, 60),
                        expected)

    def test_mark_failed_and_save_poll_claim_variants(self):
        for claim in (None, "claim-token"):
            with self.subTest(claim=claim):
                conn = FakeConn(FakeCursor())
                with patch.object(index, "PooledConn", pooled(conn)):
                    index._mark_collective_quiz_attempt_failed(11, claim)
                query, params = conn.cursor_instance.queries[0]
                self.assertIn("status = 'failed'", query)
                self.assertEqual(params, (11, claim) if claim else (11,))
                conn = FakeConn(FakeCursor())
                with patch.object(index, "PooledConn", pooled(conn)):
                    index._save_collective_quiz_poll(
                        11, 2, "poll", 123, 0, claim)
                query, params = conn.cursor_instance.queries[0]
                # timer 0 is stored as-is; SQL turns it into a NULL deadline
                self.assertEqual(params[:4], ("poll", 123, 0, 3))
                if claim:
                    self.assertIn("delivery_claim_token", query)
                    self.assertEqual(params[-1], claim)

    def test_load_attempt_question_claim_matrix(self):
        row = (42, "Quiz", 60, 0, "Q", ["A", "B"], 0, "", "mcq", "",
               "classic")
        # claim lost (concurrent deliverer) -> None + rollback, no SELECT
        conn = FakeConn(FakeCursor(one=[row], rowcounts=[0]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._load_collective_quiz_attempt_question(11, 0))
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(len(conn.cursor_instance.queries), 1)
        self.assertIn("90 seconds", conn.cursor_instance.queries[0][0])
        # claim won but question row gone -> None + rollback
        conn = FakeConn(FakeCursor(one=[None], rowcounts=[1]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._load_collective_quiz_attempt_question(11, 0))
        self.assertEqual(conn.rollbacks, 1)
        # success appends a claim token as the 12th element
        conn = FakeConn(FakeCursor(one=[row], rowcounts=[1]))
        with patch.object(index, "PooledConn", pooled(conn)):
            loaded = index._load_collective_quiz_attempt_question(11, 0)
        self.assertEqual(loaded[:11], row)
        self.assertEqual(len(loaded[11]), 32)
        self.assertEqual(conn.commits, 1)


class CollectiveSendAndHandleTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def question_row(self, **overrides):
        row = [42, "Quiz", 60, 0, "Question?", ["A", "B"], 0, "",
               "mcq", "", "classic"]
        keys = ["user_id", "title", "timer", "delay", "question", "options",
                "correct", "explanation", "q_type", "written_answer", "method"]
        for key, value in overrides.items():
            row[keys.index(key)] = value
        return tuple(row)

    async def test_send_no_row_and_delay_guard(self):
        bot = make_bot()
        dispatch = Dispatch({"_load_collective_quiz_attempt_question": [None]})
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await index._send_collective_quiz_question(bot, 11, 0)
        bot.send_poll.assert_not_awaited()
        # stopped during the inter-question delay: nothing is sent
        dispatch = Dispatch({
            "_load_collective_quiz_attempt_question":
                [self.question_row(delay=2.0) + ("tok",)],
            "_collective_attempt_still_active": [False],
        })
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index.asyncio, "sleep", new=AsyncMock()) as sleep:
            await index._send_collective_quiz_question(
                bot, 11, 0, delay_before=True)
        sleep.assert_awaited_once_with(2.0)
        bot.send_poll.assert_not_awaited()

    async def test_send_timer_explanation_and_option_bounds(self):
        for timer in (0, 5, 600):
            with self.subTest(timer=timer):
                bot = make_bot()
                dispatch = Dispatch({
                    "_load_collective_quiz_attempt_question":
                        [self.question_row(timer=timer,
                                           explanation="E" * 250)],
                    "_save_collective_quiz_poll": [True],
                })
                with patch.object(index, "run_in_threadpool", new=dispatch):
                    await index._send_collective_quiz_question(bot, 11, 0)
                kwargs = bot.send_poll.await_args.kwargs
                if timer:
                    self.assertEqual(kwargs["open_period"], timer)
                else:
                    self.assertNotIn("open_period", kwargs)
                self.assertEqual(len(kwargs["explanation"]), 200)
                self.assertFalse(kwargs["is_anonymous"])
        for length, long_path in ((300, False), (301, True)):
            with self.subTest(question_len=length):
                bot = make_bot()
                dispatch = Dispatch({
                    "_load_collective_quiz_attempt_question":
                        [self.question_row(question="Q" * length)],
                    "_save_collective_quiz_poll": [True],
                })
                with patch.object(index, "run_in_threadpool", new=dispatch):
                    await index._send_collective_quiz_question(bot, 11, 0)
                self.assertEqual(bot.send_message.await_count,
                                 1 if long_path else 0)
                self.assertLessEqual(
                    len(bot.send_poll.await_args.kwargs["question"]), 300)

    async def test_send_superseded_poll_is_closed(self):
        for stop_fails in (False, True):
            with self.subTest(stop_fails=stop_fails):
                bot = make_bot()
                if stop_fails:
                    bot.stop_poll = AsyncMock(side_effect=RuntimeError("closed"))
                dispatch = Dispatch({
                    "_load_collective_quiz_attempt_question":
                        [self.question_row()],
                    "_save_collective_quiz_poll": [False],
                })
                with patch.object(index, "run_in_threadpool", new=dispatch):
                    await index._send_collective_quiz_question(bot, 11, 0)
                bot.stop_poll.assert_awaited_once_with(
                    chat_id=42, message_id=123)

    async def test_send_failure_marks_attempt_failed_and_notifies(self):
        for notify_fails in (False, True):
            with self.subTest(notify_fails=notify_fails):
                bot = make_bot()
                bot.send_poll = AsyncMock(side_effect=RuntimeError("tg down"))
                if notify_fails:
                    bot.send_message = AsyncMock(
                        side_effect=RuntimeError("blocked"))
                dispatch = Dispatch({
                    "_load_collective_quiz_attempt_question":
                        [self.question_row() + ("tok",)],
                    "_mark_collective_quiz_attempt_failed": [None],
                })
                with patch.object(index, "run_in_threadpool", new=dispatch):
                    await index._send_collective_quiz_question(bot, 11, 0)
                self.assertIn("_mark_collective_quiz_attempt_failed",
                              dispatch.names())
                self.assertEqual(dispatch.calls[-1][1], (11, "tok"))

    async def test_handle_poll_matrix(self):
        base = {"attempt_id": 11, "quiz_id": 4, "user_id": 42,
                "message_id": 123, "position": 1, "is_complete": False,
                "delay_sec": 0}
        cases = [
            ("unknown", None, 1, "poll-1", False),
            ("incomplete", dict(base), 1, "poll-1", True),
            ("complete", dict(base, is_complete=True), 0, "poll-1", True),
            ("skip", dict(base), None, "poll-1", True),
            ("deactivated", dict(base, deactivated=True), 1, "poll-1", True),
            ("written_callback", dict(base), 0, "cqcb_token", True),
        ]
        for name, advanced, selected, poll_id, expected in cases:
            with self.subTest(case=name):
                bot = make_bot()
                query = make_query()
                dispatch = Dispatch(
                    {"_advance_collective_quiz_attempt": [advanced]})
                with patch.object(index, "run_in_threadpool", new=dispatch), \
                        patch.object(index, "_finish_collective_quiz",
                                     new=AsyncMock()) as finish, \
                        patch.object(index, "_send_collective_quiz_question",
                                     new=AsyncMock()) as send_next:
                    result = await index._handle_collective_quiz_poll(
                        bot, poll_id, selected, callback_query=query)
                self.assertEqual(result, expected)
                if name == "unknown":
                    query.answer.assert_awaited_once()
                    self.assertTrue(query.answer.await_args.kwargs["show_alert"])
                    finish.assert_not_awaited()
                    send_next.assert_not_awaited()
                elif name == "complete":
                    finish.assert_awaited_once_with(bot, 11)
                elif name in ("incomplete", "skip", "written_callback"):
                    send_next.assert_awaited_once_with(
                        bot, 11, 1, delay_before=True)
                if name == "written_callback":
                    bot.edit_message_reply_markup.assert_awaited_once()
                    bot.stop_poll.assert_not_awaited()
                if name == "deactivated":
                    bot.stop_poll.assert_awaited_once()
                    bot.send_message.assert_awaited_once()

    async def test_handle_poll_stop_failure_is_swallowed(self):
        bot = make_bot()
        bot.stop_poll = AsyncMock(side_effect=RuntimeError("already closed"))
        advanced = {"attempt_id": 11, "user_id": 42, "message_id": 123,
                    "position": 1, "is_complete": False}
        dispatch = Dispatch({"_advance_collective_quiz_attempt": [advanced]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_send_collective_quiz_question",
                             new=AsyncMock()):
            self.assertTrue(await index._handle_collective_quiz_poll(
                bot, "poll-1", None))

    async def test_finish_summary_percentages_and_failure(self):
        for correct, total, average in ((0, 5, 0), (1, 3, 0.333),
                                        (2, 3, 0.5), (5, 5, 1.0)):
            with self.subTest(correct=correct, total=total):
                bot = make_bot()
                result = {"title": "<Quiz>", "correct": correct,
                          "wrong": total - correct, "skipped": 0,
                          "total": total, "participants": 4,
                          "participants_completed": 3,
                          "attempts_completed": 6, "perfect_scores": 1,
                          "average_best_score": average, "user_id": 42}
                dispatch = Dispatch({"_collective_quiz_completion": [result]})
                with patch.object(index, "run_in_threadpool", new=dispatch):
                    await index._finish_collective_quiz(bot, 11)
                text = bot.send_message.await_args.kwargs["text"]
                self.assertIn("&lt;Quiz&gt;", text)
                self.assertIn(f"{round(correct * 100 / total)}", text)
                self.assertEqual(bot.send_message.await_args.kwargs["chat_id"],
                                 42)
        # no completion row / send failure: both silent
        bot = make_bot()
        dispatch = Dispatch({"_collective_quiz_completion": [None]})
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await index._finish_collective_quiz(bot, 11)
        bot.send_message.assert_not_awaited()
        bot.send_message = AsyncMock(side_effect=RuntimeError("blocked"))
        result = {"title": "Q", "correct": 1, "wrong": 0, "skipped": 0,
                  "total": 1, "participants": 1, "participants_completed": 1,
                  "attempts_completed": 1, "perfect_scores": 1,
                  "average_best_score": None, "user_id": 42}
        # average None would crash formatting; completion() normalises to 0,
        # so feed the normalised shape here and check the send swallow.
        result["average_best_score"] = 0
        dispatch = Dispatch({"_collective_quiz_completion": [result]})
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await index._finish_collective_quiz(bot, 11)

    def test_completion_mapping_and_missing_attempt(self):
        conn = FakeConn(FakeCursor(one=[None]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._collective_quiz_completion(11))
        conn = FakeConn(FakeCursor(one=[(4, "Quiz", 3, 1, 1, 5, 42),
                                        (10, 12, 8, 2, None)]))
        with patch.object(index, "PooledConn", pooled(conn)):
            result = index._collective_quiz_completion(11)
        self.assertEqual(result["average_best_score"], 0)
        self.assertEqual(result["participants"], 10)
        self.assertEqual(result["user_id"], 42)


class CollectiveExpiryTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def test_expired_query_limit_passthrough(self):
        for limit in (1, 25, 100):
            with self.subTest(limit=limit):
                conn = FakeConn(FakeCursor(all_rows=[[(11, 0, "p")]]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    rows = index._get_expired_collective_quiz_questions(limit)
                self.assertEqual(rows, [(11, 0, "p")])
                self.assertEqual(conn.cursor_instance.queries[0][1], (limit,))

    async def test_process_expired_matrix(self):
        bot = make_bot()
        with patch.object(index, "_handle_collective_quiz_poll",
                          new=AsyncMock()) as handle:
            self.assertEqual(
                await index._process_expired_collective_quiz_questions(bot, []),
                0)
            handle.assert_not_awaited()
        # one failure does not stop the rest; count is attempts processed
        handle = AsyncMock(side_effect=[RuntimeError("boom"), True, True])
        with patch.object(index, "_handle_collective_quiz_poll", new=handle):
            count = await index._process_expired_collective_quiz_questions(
                bot, [(11, 0, "p1"), (12, 1, "p2"), (13, 2, 999)])
        self.assertEqual(count, 3)
        self.assertEqual(handle.await_count, 3)
        self.assertEqual(handle.await_args_list[2].args[1], "999")
        # expired=None fetches first
        dispatch = Dispatch(
            {"_get_expired_collective_quiz_questions": [[(11, 0, "p")]]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_handle_collective_quiz_poll",
                             new=AsyncMock()):
            self.assertEqual(
                await index._process_expired_collective_quiz_questions(bot), 1)

    async def test_timeout_worker_iterations(self):
        # empty poll -> sleep -> cancelled
        dispatch = Dispatch({"_get_expired_collective_quiz_questions": [[]]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index.asyncio, "sleep",
                             new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await index._collective_quiz_timeout_worker()
        # expired rows -> shared bot app -> process
        dispatch = Dispatch(
            {"_get_expired_collective_quiz_questions": [[(11, 0, "p")]]})
        bot_app = SimpleNamespace(bot=make_bot())
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_get_shared_bot_app",
                             new=AsyncMock(return_value=bot_app)), \
                patch.object(index, "_process_expired_collective_quiz_questions",
                             new=AsyncMock(return_value=1)) as process, \
                patch.object(index.asyncio, "sleep",
                             new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await index._collective_quiz_timeout_worker()
        process.assert_awaited_once()
        # DB failure in an iteration is logged, worker keeps looping
        dispatch = Dispatch(
            {"_get_expired_collective_quiz_questions":
             [RuntimeError("db down")]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index.asyncio, "sleep",
                             new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await index._collective_quiz_timeout_worker()


# --------------------------------------------------------------------------
# Collective setup sessions, keyboards, start info / catalog
# --------------------------------------------------------------------------

class CollectiveSetupTests(StateIsolation, unittest.TestCase):
    def test_setup_state_matrix(self):
        session = (4, 10, ["med66"], 99, "Lec", 30, 2.0, True)
        for row, message_id, expected in (
            (None, 99, None),
            (session, 100, None),          # stale message
            (session, 99, "ok"),
            ((4, 10, '["med66"]', 99, None, 0, 0, False), 99, "ok"),
        ):
            with self.subTest(row=bool(row), message_id=message_id):
                conn = FakeConn(FakeCursor(
                    one=[row], all_rows=[[("med66",), (None,)]]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    state = index._collective_quiz_setup_state(
                        "tok", 42, message_id)
                if expected is None:
                    self.assertIsNone(state)
                else:
                    self.assertEqual(state["selected_categories"], ["med66"])
                    self.assertEqual(state["categories"], ["med66", ""])
                    self.assertTrue(state["section_title"])

    def test_set_setup_section_matrix(self):
        cases = [
            ("quiz_missing", [None], [], None),
            ("no_categories", [(4, 60, 0, True)], [[]], None),
            ("ok", [(4, 60, 0, True), ("Lec",)], [[("med66",), ("",)]], "ok"),
            ("no_section_title", [(4, 30, 1, False), None],
             [[("med66",)]], "ok"),
        ]
        for name, one, all_rows, expected in cases:
            with self.subTest(case=name):
                conn = FakeConn(FakeCursor(one=one, all_rows=all_rows))
                with patch.object(index, "PooledConn", pooled(conn)):
                    state = index._set_collective_quiz_setup_section(
                        "tok", 42, 99, 10)
                if expected is None:
                    self.assertIsNone(state)
                else:
                    self.assertEqual(state["selected_categories"],
                                     state["categories"])
                    self.assertEqual(conn.commits, 1)
                    upsert = conn.cursor_instance.queries[-1]
                    self.assertIn("ON CONFLICT", upsert[0])

    def test_toggle_category_matrix(self):
        session = (4, ["med66"], "Lec", 30, 2.0, True)
        cases = [
            ("session_missing", [None], [], 0, None),
            ("index_too_big", [session], [[("med66",)]], 5, None),
            ("index_negative", [session], [[("med66",)]], -1, None),
            ("toggle_off", [session], [[("med66",), ("med67",)]], 0, []),
            ("toggle_on", [(4, [], "Lec", 30, 2.0, True)],
             [[("med66",), ("med67",)]], 1, ["med67"]),
            ("selected_as_json", [(4, '["med67"]', "Lec", 30, 2.0, True)],
             [[("med66",), ("med67",)]], 0, ["med67", "med66"]),
        ]
        for name, one, all_rows, idx, expected in cases:
            with self.subTest(case=name):
                conn = FakeConn(FakeCursor(one=one, all_rows=all_rows))
                with patch.object(index, "PooledConn", pooled(conn)):
                    state = index._toggle_collective_quiz_setup_category(
                        "tok", 42, 99, 10, idx)
                if expected is None:
                    self.assertIsNone(state)
                else:
                    self.assertEqual(state["selected_categories"], expected)
                    self.assertEqual(conn.commits, 1)

    def test_update_timing_matrix(self):
        for setting, idx in (("bogus", 0), ("timer", -1), ("timer", 8),
                             ("delay", 5), ("delay", -1)):
            with self.subTest(setting=setting, idx=idx):
                with patch.object(index, "PooledConn") as pooled_conn:
                    self.assertIsNone(
                        index._update_collective_quiz_setup_timing(
                            "tok", 42, 99, 10, setting, idx))
                pooled_conn.assert_not_called()
        for setting, idx, column, value in (
            ("timer", 0, "question_timer", 0),
            ("timer", 7, "question_timer", 300),
            ("delay", 4, "delay_sec", 5),
        ):
            with self.subTest(setting=setting, idx=idx):
                update_conn = FakeConn(FakeCursor(one=[(4,)]))
                state_conn = FakeConn(FakeCursor(
                    one=[(4, 10, [], 99, "Lec", 30, 2.0, True)],
                    all_rows=[[("med66",)]]))
                with patch.object(index, "PooledConn",
                                  pooled([update_conn, state_conn])):
                    state = index._update_collective_quiz_setup_timing(
                        "tok", 42, 99, 10, setting, idx)
                self.assertIsNotNone(state)
                query, params = update_conn.cursor_instance.queries[1]
                self.assertIn(column, query)
                self.assertEqual(params[0], value)
        # session gone
        conn = FakeConn(FakeCursor(one=[None]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._update_collective_quiz_setup_timing(
                "tok", 42, 99, 10, "timer", 1))

    def test_clear_setup_rowcount(self):
        for rowcount, expected in ((1, True), (0, False)):
            with self.subTest(rowcount=rowcount):
                conn = FakeConn(FakeCursor(rowcounts=[rowcount]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._clear_collective_quiz_setup("tok", 42, 99),
                        expected)

    def test_keyboards_pagination_and_callbacks(self):
        sections = [{"id": i, "title": "T" * 40, "question_count": i}
                    for i in range(25)]
        for page, first_id, nav in ((-5, 0, 1), (0, 0, 1), (1, 10, 2),
                                    (2, 20, 1), (99, 20, 1)):
            with self.subTest(page=page):
                markup = index._collective_title_keyboard("tok", sections, page)
                first = markup.inline_keyboard[0][0]
                self.assertEqual(first.callback_data, f"cq:title:tok:{first_id}")
                self.assertLessEqual(len(first.text.split("| ")[1]), 32)
                self.assertEqual(len(markup.inline_keyboard[-1]), nav)
        self.assertFalse(
            index._collective_title_keyboard("tok", []).inline_keyboard)
        # tag keyboard: timing vs begin, empty category label, page clamp
        state = {"categories": ["", "med66"], "selected_categories": ["med66"],
                 "participant_configures_timing": True}
        markup = index._collective_tag_keyboard("tok", 10, state, page=99)
        callbacks = [row[0].callback_data for row in markup.inline_keyboard]
        self.assertIn("cq:timing:tok:10", callbacks)
        self.assertIn("cq:back:tok", callbacks)
        state["participant_configures_timing"] = False
        markup = index._collective_tag_keyboard("tok", 10, state)
        callbacks = [row[0].callback_data for row in markup.inline_keyboard]
        self.assertIn("cq:begin:tok:10", callbacks)
        self.assertIn("OFF", markup.inline_keyboard[0][0].text)
        self.assertIn("ON", markup.inline_keyboard[1][0].text)
        # timing keyboard marks current selections
        markup = index._collective_timing_keyboard(
            "tok", 10, {"question_timer": 60, "delay_sec": 2})
        flat = [b for row in markup.inline_keyboard for b in row]
        checked = [b.callback_data for b in flat if b.text.startswith("✅")]
        self.assertEqual(sorted(checked),
                         ["cq:delay:tok:10:2", "cq:timer:tok:10:4"])
        self.assertIn("cq:begin:tok:10", [b.callback_data for b in flat])

    def test_start_info_catalog_sections_mapping(self):
        for row, expected in (
            (None, None),
            ((4, "Quiz", True, True, 12), True),
            ((4, "Quiz", False, False, 0), False),
        ):
            with self.subTest(row=row):
                conn = FakeConn(FakeCursor(one=[row]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    info = index._collective_quiz_start_info("tok")
                if expected is None:
                    self.assertIsNone(info)
                else:
                    self.assertEqual(info["is_active"], expected)
                    self.assertEqual(info["question_count"], row[4])
        # catalog disabled short-circuits before listing quizzes
        conn = FakeConn(FakeCursor(one=[(False,)]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertEqual(index._collective_start_catalog(),
                             {"enabled": False, "quizzes": []})
        self.assertEqual(len(conn.cursor_instance.queries), 1)
        # missing settings row defaults to enabled; zero-count quizzes hidden
        conn = FakeConn(FakeCursor(
            one=[None],
            all_rows=[[("A", "https://t.me/b?start=cq_a", 5),
                       ("B", "https://t.me/b?start=cq_b", 0)]]))
        with patch.object(index, "PooledConn", pooled(conn)):
            catalog = index._collective_start_catalog()
        self.assertTrue(catalog["enabled"])
        self.assertEqual([q["title"] for q in catalog["quizzes"]], ["A"])
        # sections mapping
        conn = FakeConn(FakeCursor(all_rows=[[(10, "Lec", 0, 7),
                                              (0, None, 8, 2)]]))
        with patch.object(index, "PooledConn", pooled(conn)):
            sections = index._collective_quiz_sections("tok")
        self.assertEqual(sections[0],
                         {"id": 10, "title": "Lec", "question_count": 7})


class CollectiveParticipantsTests(StateIsolation, unittest.TestCase):
    def participants(self, one, all_rows, actor=None):
        conn = FakeConn(FakeCursor(one=one, all_rows=all_rows))
        with patch.object(index, "verify_actor",
                          return_value=actor or dict(ADMIN)), \
                patch.object(index, "PooledConn", pooled(conn)):
            return index.get_collective_quiz_participants(9, "i"), conn

    def test_missing_quiz_and_zero_questions(self):
        for one in ([None], [(True,), (0,)], [(True,), None]):
            with self.subTest(one=one):
                with self.assertRaises(HTTPException) as raised:
                    self.participants(one, [])
                self.assertEqual(raised.exception.status_code, 404)

    def test_tracking_on_answer_states_matrix(self):
        started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        participant = (42, "P", "p", 2, 3, 5, started, 1, "started",
                       1, 1, 0, started, None)
        # current_position=2: pos0 answered, pos1 unrecorded (tracking was
        # off then), pos2 current unanswered, pos3 not shown yet,
        # pos4 selected out of range
        answers = [
            (42, 2, "started", 0, "Q0", ["A", "B"], "mcq", 1, True),
            (42, 2, "started", 1, "Q1", ["A", "B"], "mcq", None, None),
            (42, 2, "started", 2, "Q2", ["A", "B"], "mcq", None, False),
            (42, 2, "started", 3, "Q3", ["A", "B"], "mcq", None, None),
            (42, 2, "started", 4, "Q4", ["A", "B"], "mcq", 9, False),
        ]
        result, _ = self.participants(
            [(True,), (5,), (1, 1, 1, 0, 0.6)],
            [[(0, "All", 1, 1, 1, 0, None)],
             [participant],
             [(42, 0, "All", 2, 1, 3, 5, "started", 1, 5, started)],
             answers])
        self.assertTrue(result["track_responses"])
        self.assertEqual(result["stats"]["average_best_score"], 0.6)
        self.assertEqual(result["section_stats"][0]["average_best_score"], 0)
        person = result["participants"][0]
        self.assertEqual(person["best_score"], 3)
        self.assertIsNone(person["latest_completed"])
        self.assertEqual(person["section_results"][0]["best_score"], 3)
        states = [(a["position"], a["is_correct"]) for a in person["answers"]]
        self.assertEqual(states, [(1, True), (2, None), (3, False),
                                  (4, None), (5, False)])
        self.assertEqual(person["answers"][0]["answer"], "B")
        # unrecorded / current-unanswered / not-shown render distinct
        # labels; the out-of-range selection falls back to not-shown
        labels = {a["answer"] for a in person["answers"][1:]}
        self.assertEqual(len(labels), 3)

    def test_tracking_off_hides_people_but_keeps_aggregates(self):
        participant = (42, "P", "p", 1, 1, 2, None, 1, "completed",
                       1, 0, 0, None, None)
        result, conn = self.participants(
            [(False,), (2,), (3, 2, 2, 1, 0.75)],
            [[], [participant], []])
        self.assertFalse(result["track_responses"])
        self.assertEqual(result["participants"], [])
        self.assertEqual(result["stats"]["participants_started"], 3)
        self.assertEqual(result["stats"]["perfect_scores"], 1)
        # no per-answer query is issued when tracking is off
        self.assertEqual(len(conn.cursor_instance.queries), 6)


# --------------------------------------------------------------------------
# Publish jobs: state transitions, control endpoint, cards, authorisation
# --------------------------------------------------------------------------

PUBLISH_STATES = ["queued", "running", "paused", "cancelled", "completed",
                  "partial_failed", "partial_uncertain", "uncertain",
                  "failed", None, "weird"]
# action -> (valid from-states, target); repeating the target is idempotent
EXPECTED_TRANSITIONS = {
    "pause": ({"queued", "running"}, "paused"),
    "resume": ({"paused"}, "running"),
    "cancel": ({"queued", "running", "paused"}, "cancelled"),
}


class PublishTransitionMatrixTests(StateIsolation, unittest.TestCase):
    def test_every_from_state_times_every_action(self):
        for action, (valid_from, target) in EXPECTED_TRANSITIONS.items():
            for state in PUBLISH_STATES:
                current = state or "queued"
                with self.subTest(action=action, from_state=state):
                    index._job_controls.clear()
                    conn = FakeConn(FakeCursor(one=[(state,)]))
                    with patch.object(index, "PooledConn", pooled(conn)):
                        ok, status = index._transition_publish_job(7, action)
                    queries = conn.cursor_instance.queries
                    if current == target:
                        self.assertTrue(ok)
                        self.assertEqual(status, current)
                        self.assertEqual(len(queries), 1)  # no UPDATE
                        self.assertEqual(index._job_controls[7], target)
                    elif current in valid_from:
                        self.assertTrue(ok)
                        self.assertEqual(status, target)
                        self.assertEqual(queries[1][1], (target, 7, current))
                        self.assertEqual(index._job_controls[7], target)
                        self.assertEqual(conn.commits, 1)
                    else:
                        self.assertFalse(ok)
                        self.assertEqual(status, current)
                        self.assertEqual(len(queries), 1)
                        self.assertNotIn(7, index._job_controls)
                        self.assertEqual(conn.rollbacks, 1)

    def test_missing_job_and_lost_update_race(self):
        for action in EXPECTED_TRANSITIONS:
            with self.subTest(action=action, case="missing"):
                conn = FakeConn(FakeCursor(one=[None]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(index._transition_publish_job(7, action),
                                     (False, None))
        conn = FakeConn(FakeCursor(one=[("running",)], rowcounts=[1, 0]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertEqual(index._transition_publish_job(7, "pause"),
                             (False, "running"))
        self.assertEqual(conn.rollbacks, 1)
        self.assertNotIn(7, index._job_controls)

    def test_unknown_action_raises_key_error(self):
        for action in ("refresh", "delete", "", "PAUSE"):
            with self.subTest(action=action):
                with self.assertRaises(KeyError):
                    index._transition_publish_job(7, action)

    def test_job_control_memory_helpers(self):
        self.assertEqual(index._get_job_control(123), "running")  # default
        index._set_job_control(123, "paused")
        self.assertEqual(index._get_job_control(123), "paused")
        index._clear_job_control(123)
        index._clear_job_control(123)  # idempotent
        self.assertEqual(index._get_job_control(123), "running")

    def test_can_control_publish_job_matrix(self):
        job = {"actor_id": 25}
        actors = {
            "none": None,
            "owner": {"role": "owner", "user_id": 1},
            "owner_also_actor": {"role": "owner", "user_id": 25},
            "publisher_own": {"role": "admin", "user_id": 25,
                              "can_publish": True},
            "publisher_other": {"role": "admin", "user_id": 30,
                                "can_publish": True},
            "manager_other": {"role": "admin", "user_id": 30,
                              "can_publish": True, "can_manage_admins": True},
            "manager_no_publish": {"role": "admin", "user_id": 30,
                                   "can_publish": False,
                                   "can_manage_admins": True},
            "revoked_own": {"role": "admin", "user_id": 25,
                            "can_publish": False},
            "plain_other": {"role": "admin", "user_id": 30},
        }
        # action -> set of actor names allowed
        expected = {
            "pause": {"owner", "owner_also_actor", "publisher_own",
                       "manager_other"},
            "resume": {"owner", "owner_also_actor", "publisher_own",
                       "manager_other"},
            "cancel": {"owner", "owner_also_actor", "publisher_own",
                       "manager_other"},
            "refresh": {"owner", "owner_also_actor", "publisher_own",
                        "manager_other", "manager_no_publish", "revoked_own"},
            "delete": set(),
            "": set(),
        }
        for action, allowed in expected.items():
            for name, actor in actors.items():
                with self.subTest(action=action, actor=name):
                    self.assertEqual(
                        index._can_control_publish_job(actor, job, action),
                        name in allowed)

    def test_live_job_card_status_keyboard_matrix(self):
        def card(status, sent=1, failed=1, total=4, uncertain=0):
            return index._format_live_job_card(
                job_id=7, target_label="Group", quiz_title="Quiz",
                sent_count=sent, failed_count=failed, total_count=total,
                status=status, shuffle_questions=True, shuffle_options=False,
                is_anonymous=False, open_period=60, delay_sec=2,
                elapsed_sec=65.9, uncertain_count=uncertain)
        expected_callbacks = {
            "queued": {"job:pause:7", "job:cancel:7", "job:refresh:7"},
            "running": {"job:pause:7", "job:cancel:7", "job:refresh:7"},
            "paused": {"job:resume:7", "job:cancel:7", "job:refresh:7"},
            "cancelled": {"job:refresh:7"},
            "completed": {"job:refresh:7"},
            "partial_failed": {"job:refresh:7"},
            "partial_uncertain": {"job:refresh:7"},
            "uncertain": {"job:refresh:7"},
            "failed": {"job:refresh:7"},
            "mystery": {"job:refresh:7"},
        }
        for status, callbacks in expected_callbacks.items():
            with self.subTest(status=status):
                text, markup = card(status)
                actual = {b.callback_data for row in markup.inline_keyboard
                          for b in row}
                self.assertEqual(actual, callbacks)
                self.assertIn("50.0%", text)
                self.assertIn("65s", text)
        for sent, failed, uncertain, total, pct in (
            (0, 0, 0, 0, "0.0%"), (1, 0, 0, 3, "33.3%"),
            (3, 0, 0, 3, "100.0%"), (0, 0, 2, 4, "50.0%"),
        ):
            with self.subTest(sent=sent, total=total):
                text, _ = card("running", sent, failed, total, uncertain)
                self.assertIn(pct, text)


class PublishControlEndpointTests(StateIsolation, unittest.TestCase):
    def control(self, action="pause", actor=None, snap=None, transition=(True, "paused"),
                payload=None, worker_active=False, job_id=7):
        actor = actor if actor is not None else dict(ADMIN)
        snap = snap if snap is not None else {
            "id": job_id, "actor_id": 25, "status": "running"}
        background = BackgroundTasks()
        if worker_active:
            index._active_publish_jobs.add(job_id)
        with patch.object(index, "verify_actor", return_value=actor), \
                patch.object(index, "_read_job_snapshot",
                             return_value=snap) as read_snap, \
                patch.object(index, "_load_publish_job_payload",
                             return_value=payload) as load_payload, \
                patch.object(index, "_transition_publish_job",
                             return_value=transition) as transition_mock, \
                patch.object(index, "_schedule_publish_job") as schedule:
            try:
                result = index.control_publish_job(
                    index.JobControlReq(job_id=job_id, action=action),
                    background, "init")
            finally:
                index._active_publish_jobs.discard(job_id)
        return result, background, read_snap, load_payload, transition_mock, schedule

    def test_action_parsing_and_permission(self):
        for action in ("refresh", "delete", "", "  ", "pause now"):
            with self.subTest(action=action):
                with self.assertRaises(HTTPException) as raised:
                    self.control(action=action)
                self.assertEqual(raised.exception.status_code, 400)
        for action, normalised in (("PAUSE", "pause"), (" pause ", "pause"),
                                   ("Cancel", "cancel")):
            with self.subTest(action=action):
                result, *_rest, transition_mock, _s = self.control(
                    action=action, transition=(True, "x"))
                transition_mock.assert_called_once_with(7, normalised)
        # no can_publish: blocked before snapshot lookup (owner bypasses)
        with patch.object(index, "verify_actor",
                          return_value=dict(ADMIN, can_publish=False)), \
                patch.object(index, "_read_job_snapshot") as read_snap:
            with self.assertRaises(HTTPException) as raised:
                index.control_publish_job(
                    index.JobControlReq(job_id=7, action="pause"),
                    BackgroundTasks(), "init")
        self.assertEqual(raised.exception.status_code, 403)
        read_snap.assert_not_called()
        result, *_ = self.control(actor=dict(OWNER), transition=(True, "paused"))
        self.assertEqual(result["status"], "paused")

    def test_missing_and_foreign_job(self):
        with self.assertRaises(HTTPException) as raised:
            self.control(snap=False)
        self.assertEqual(raised.exception.status_code, 404)
        foreign = {"id": 7, "actor_id": 30, "status": "running"}
        with self.assertRaises(HTTPException) as raised:
            self.control(snap=foreign)
        self.assertEqual(raised.exception.status_code, 403)
        for actor in (dict(OWNER), dict(ADMIN, can_manage_admins=True)):
            with self.subTest(role=actor["role"]):
                result, *_ = self.control(actor=actor, snap=foreign)
                self.assertEqual(result["job_id"], 7)

    def test_transition_rejection_is_409(self):
        for action, status in (("pause", "completed"), ("resume", "queued"),
                               ("cancel", "failed")):
            with self.subTest(action=action, status=status):
                with self.assertRaises(HTTPException) as raised:
                    self.control(action=action,
                                 snap={"id": 7, "actor_id": 25,
                                       "status": status},
                                 transition=(False, status))
                self.assertEqual(raised.exception.status_code, 409)

    def test_resume_paths(self):
        paused = {"id": 7, "actor_id": 25, "status": "paused"}
        running = {"id": 7, "actor_id": 25, "status": "running"}
        # paused, worker gone, no payload: legacy job cannot resume
        with self.assertRaises(HTTPException) as raised:
            self.control(action="resume", snap=paused, payload=None)
        self.assertEqual(raised.exception.status_code, 409)
        # paused with payload: scheduled via background task (sync context)
        result, background, _r, load_payload, _t, schedule = self.control(
            action="resume", snap=paused, payload={"question_ids": [1]},
            transition=(True, "running"))
        self.assertEqual(result["status"], "running")
        self.assertEqual(len(background.tasks), 1)
        schedule.assert_not_called()
        # worker still active: payload is not even loaded
        result, background, _r, load_payload, _t, _s = self.control(
            action="resume", snap=paused, worker_active=True,
            transition=(True, "running"))
        load_payload.assert_not_called()
        self.assertEqual(len(background.tasks), 0)
        # running, worker gone, payload present: rescheduled
        result, background, *_ = self.control(
            action="resume", snap=running, payload={"question_ids": [1]},
            transition=(True, "running"))
        self.assertEqual(len(background.tasks), 1)
        # queued resume never loads a payload (transition decides) -> 409
        with self.assertRaises(HTTPException) as raised:
            self.control(
                action="resume",
                snap={"id": 7, "actor_id": 25, "status": "queued"},
                transition=(False, "queued"))
        self.assertEqual(raised.exception.status_code, 409)

    @unittest.expectedFailure
    def test_resume_running_legacy_job_without_payload_is_not_fake_success(self):
        # BUG: resume on a 'running' job whose worker died and which has no
        # persisted payload returns 200 {"status": "running"} (idempotent
        # transition) but schedules nothing, so the job is stuck forever
        # while the UI reports success. Paused legacy jobs correctly 409.
        running = {"id": 7, "actor_id": 25, "status": "running"}
        with self.assertRaises(HTTPException):
            self.control(action="resume", snap=running, payload=None,
                         transition=(True, "running"))


# --------------------------------------------------------------------------
# Publish jobs: claim / heartbeat / recovery / scheduling
# --------------------------------------------------------------------------

class PublishClaimHeartbeatTests(StateIsolation, unittest.TestCase):
    def test_update_job_status_only_rowcount_matrix(self):
        for rowcount, expected in ((1, True), (0, False)):
            with self.subTest(rowcount=rowcount):
                conn = FakeConn(FakeCursor(rowcounts=[rowcount]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._update_job_status_only(7, "running"), expected)
                query, params = conn.cursor_instance.queries[0]
                self.assertIn("heartbeat_at = NOW()", query)
                self.assertIn("'queued', 'running', 'paused'", query)
                self.assertEqual(params, ("running", 7))

    def test_poll_control_heartbeat_and_claim_matrix(self):
        # heartbeat update matched: we own the claim
        conn = FakeConn(FakeCursor(one=[("paused",)]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertEqual(index._poll_publish_job_control(7),
                             {"status": "paused", "claimed": True})
        self.assertEqual(conn.cursor_instance.queries[0][1],
                         (7, index._WORKER_ID))
        # heartbeat missed: fall back to reading owner
        for worker_id, claimed in ((None, True), (index._WORKER_ID, True),
                                   ("other-worker", False)):
            with self.subTest(worker_id=worker_id):
                conn = FakeConn(FakeCursor(one=[None, ("running", worker_id)]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    self.assertEqual(
                        index._poll_publish_job_control(7),
                        {"status": "running", "claimed": claimed})
        # job row gone
        conn = FakeConn(FakeCursor(one=[None, None]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._poll_publish_job_control(7))
        self.assertEqual(conn.rollbacks, 1)

    def test_load_job_rows_claim_matrix(self):
        rows = [(8, "Q", "A", "B", "-", "-", None, 0, "", "mcq", "", "")]
        conn = FakeConn(FakeCursor(all_rows=[rows], rowcounts=[1]))
        with patch.object(index, "PooledConn", pooled(conn)):
            q_map = index._load_publish_job_rows(7, [8])
        self.assertEqual(list(q_map), [8])
        claim_query, claim_params = conn.cursor_instance.queries[0]
        self.assertIn("180 seconds", claim_query)
        self.assertIn("WHEN status = 'paused'", claim_query)
        self.assertEqual(claim_params, (index._WORKER_ID, 7, index._WORKER_ID))
        # another live worker owns it / terminal: no question load
        conn = FakeConn(FakeCursor(rowcounts=[0]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._load_publish_job_rows(7, [8]))
        self.assertEqual(len(conn.cursor_instance.queries), 1)
        self.assertEqual(conn.rollbacks, 1)

    def test_load_payload_resume_state_matrix(self):
        cases = [
            (None, None),
            ((None, [], [], [], 0, 0, 0), None),
            (({"question_ids": [1]}, [1], "[2]", None, 3, None, 9), "dict"),
            ((json.dumps({"question_ids": [1]}), None, None, None,
              None, None, None), "json"),
        ]
        for row, kind in cases:
            with self.subTest(kind=kind):
                conn = FakeConn(FakeCursor(one=[row]))
                with patch.object(index, "PooledConn", pooled(conn)):
                    payload = index._load_publish_job_payload(7)
                if kind is None:
                    self.assertIsNone(payload)
                elif kind == "dict":
                    self.assertEqual(payload["_resume"], {
                        "sent_ids": [1], "failed_ids": [2],
                        "uncertain_ids": [], "sent_count": 3,
                        "failed_count": 0, "total_count": 9})
                else:
                    self.assertEqual(payload["_resume"]["sent_ids"], [])
                    self.assertEqual(payload["_resume"]["total_count"], 0)

    def test_persist_and_finalize_params(self):
        conn = FakeConn(FakeCursor())
        with patch.object(index, "PooledConn", pooled(conn)):
            index._persist_publish_progress(7, 3, 1, [9], [10, 11], [8])
        query, params = conn.cursor_instance.queries[0]
        self.assertIn("heartbeat_at = NOW()", query)
        self.assertEqual(params[:2], (3, 1))
        self.assertEqual(json.loads(params[2]), [9])
        self.assertEqual(params[3], 2)
        conn = FakeConn(FakeCursor())
        with patch.object(index, "PooledConn", pooled(conn)):
            index._finalize_publish_job(7, "cancelled", 3, 1, [9], [])
        query, params = conn.cursor_instance.queries[0]
        self.assertIn("status = 'cancelled' AND %s = 'cancelled'", query)
        self.assertEqual(params[0], "cancelled")
        self.assertEqual(params[-1], "cancelled")
        self.assertEqual(json.loads(params[5]), [])


class PublishRecoveryTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def collect(self, publish_rows, pdf_rows=(), rowcounts=()):
        conn = FakeConn(FakeCursor(all_rows=[list(publish_rows),
                                             list(pdf_rows)],
                                   rowcounts=rowcounts))
        with patch.object(index, "PooledConn", pooled(conn)):
            result = index._collect_orphaned_jobs()
        return result, conn

    def test_collect_orphaned_publish_matrix(self):
        payload = {"question_ids": [1]}
        cases = [
            # (row, rowcounts, requeued?, update_kind)
            ((1, "queued", payload, 0, False), (), True, "requeue"),
            ((2, "running", payload, 4, True), (), True, "requeue"),
            ((3, "running", payload, 5, True), (), False, "fail"),
            ((4, "running", payload, 5, False), (), False, None),
            ((5, "queued", None, 0, True), (), False, "fail"),
            ((6, "queued", None, 0, False), (), False, None),
            ((7, "queued", payload, None, False), (1, 0), False, "requeue"),
        ]
        for row, rowcounts, requeued, update_kind in cases:
            with self.subTest(job=row[0]):
                (publish, pdf), conn = self.collect([row], rowcounts=rowcounts)
                self.assertEqual(publish, [row[0]] if requeued else [])
                self.assertEqual(pdf, [])
                updates = [q for q, _ in conn.cursor_instance.queries
                           if q.strip().upper().startswith("UPDATE")]
                if update_kind is None:
                    self.assertEqual(updates, [])
                else:
                    self.assertEqual(len(updates), 1)
                    if update_kind == "requeue":
                        self.assertIn("recovery_attempts = recovery_attempts + 1",
                                      updates[0])
                    else:
                        self.assertIn("status = 'failed'", updates[0])

    def test_collect_orphaned_pdf_matrix(self):
        payload = {"request": {}}
        cases = [
            ((1, "queued", payload, 0, 0, 0, False), True, "requeue"),
            ((2, "failed", payload, 2, 1, 0, True), True, "requeue"),
            ((3, "running", None, 0, 0, 0, True), False, "fail"),
            ((4, "failed", None, 0, 1, 0, True), False, None),
            ((5, "running", payload, 9, 0, 0, False), False, None),
        ]
        for row, requeued, update_kind in cases:
            with self.subTest(job=row[0]):
                (publish, pdf), conn = self.collect([], [row])
                self.assertEqual(pdf, [row[0]] if requeued else [])
                updates = [q for q, _ in conn.cursor_instance.queries
                           if "pdf_export_jobs" in q
                           and q.strip().upper().startswith("UPDATE")]
                self.assertEqual(len(updates),
                                 0 if update_kind is None else 1)

    async def test_recover_schedules_only_jobs_with_payloads(self):
        dispatch = Dispatch({
            "_collect_orphaned_jobs": [([1, 2], [3, 4])],
            "_load_publish_job_payload": [{"question_ids": [1]}, None],
            "_load_pdf_export_payload": [None, {"request": {}}],
        })
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_schedule_publish_job") as schedule_pub, \
                patch.object(index, "_schedule_pdf_export_job") as schedule_pdf:
            await index._recover_orphaned_jobs()
        schedule_pub.assert_called_once_with(1, {"question_ids": [1]})
        schedule_pdf.assert_called_once_with(4, {"request": {}})
        # nothing orphaned: no payload loads
        dispatch = Dispatch({"_collect_orphaned_jobs": [([], [])]})
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await index._recover_orphaned_jobs()
        self.assertEqual(dispatch.names(), ["_collect_orphaned_jobs"])

    async def test_schedule_filters_done_ids_and_defaults(self):
        payload = {
            "question_ids": [1, 2, 3, 4, 5],
            "target_chat": -100, "actor": {"user_id": 25},
            "_resume": {"sent_ids": [1], "failed_ids": [2],
                        "uncertain_ids": [3], "sent_count": 1},
        }
        with patch.object(index, "execute_publish_job",
                          new=AsyncMock()) as execute:
            self.assertTrue(index._schedule_publish_job(7, payload))
            await asyncio.gather(*list(index._background_job_tasks))
        args, kwargs = execute.call_args
        self.assertEqual(args[0], 7)
        self.assertEqual(args[1], [4, 5])
        self.assertEqual(args[3], "المحادثة الخاصة")  # default label
        self.assertEqual(kwargs["_resume_state"], payload["_resume"])
        self.assertEqual(index._job_controls[7], "running")
        # already active in this process: refused, control untouched
        index._active_publish_jobs.add(8)
        index._job_controls[8] = "paused"
        with patch.object(index, "execute_publish_job",
                          new=AsyncMock()) as execute:
            self.assertFalse(index._schedule_publish_job(8, payload))
            execute.assert_not_called()
        self.assertEqual(index._job_controls[8], "paused")

    async def test_execute_wrapper_active_guard_and_cleanup(self):
        index._active_publish_jobs.add(7)
        with patch.object(index, "_execute_publish_job",
                          new=AsyncMock()) as execute:
            await index.execute_publish_job(7, [])
            execute.assert_not_awaited()
        index._active_publish_jobs.discard(7)
        for fails in (False, True):
            with self.subTest(fails=fails):
                index._set_job_control(9, "paused")
                stub = AsyncMock(
                    side_effect=RuntimeError("boom") if fails else None)
                with patch.object(index, "_execute_publish_job", new=stub):
                    if fails:
                        with self.assertRaises(RuntimeError):
                            await index.execute_publish_job(9, [])
                    else:
                        await index.execute_publish_job(9, [])
                self.assertNotIn(9, index._active_publish_jobs)
                self.assertNotIn(9, index._job_controls)


# --------------------------------------------------------------------------
# Publish jobs: retry-failed preparation / creation / endpoint
# --------------------------------------------------------------------------

def retry_job_row(**overrides):
    row = [12, 25, 4, "private", None, "Private", "Quiz", [31, 32], 0,
           False, None, False, True, False, "classic", False, False, False]
    keys = ["id", "actor_id", "bank_id", "target_type", "comm_id",
            "target_label", "quiz_title", "failed_ids", "delay_sec",
            "shuffle_options", "open_period", "shuffle_questions",
            "is_anonymous", "track_responses", "written_delivery_method",
            "show_question_category", "show_section_counts", "send_titles"]
    for key, value in overrides.items():
        row[keys.index(key)] = value
    return tuple(row)


def prepare_retry(row, actor=None, existing=((31,), (32,)), comm=None):
    one = [row] + ([comm] if comm is not ... else [])
    if comm is ...:
        one = [row]
    conn = FakeConn(FakeCursor(one=one, all_rows=[list(existing)]))
    with patch.object(index, "PooledConn", pooled(conn)):
        return index._prepare_failed_publish_retry(
            12, actor or dict(ADMIN)), conn


class PublishRetryTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def test_prepare_authorisation_and_missing_matrix(self):
        cases = [
            ("missing", None, dict(ADMIN), 404),
            ("other_admin", retry_job_row(), dict(ADMIN, user_id=30), 403),
            ("manager_other", retry_job_row(),
             dict(ADMIN, user_id=30, can_manage_admins=True), 403),
            ("owner_other", retry_job_row(), dict(OWNER), None),
            ("own", retry_job_row(), dict(ADMIN), None),
        ]
        for name, row, actor, status in cases:
            with self.subTest(case=name):
                if status is None:
                    retry, _ = prepare_retry(row, actor=actor)
                    self.assertEqual(retry["valid_failed_ids"], [31, 32])
                else:
                    with self.assertRaises(HTTPException) as raised:
                        prepare_retry(row, actor=actor)
                    self.assertEqual(raised.exception.status_code, status)

    def test_prepare_failed_ids_matrix(self):
        for failed_ids, existing, status in (
            (None, (), 400), ([], (), 400), ("[]", (), 400),
            ([31, 99], ((31,),), None),          # partially vanished
            ([99], (), 400),                      # all vanished
            ("[31, 32]", ((32,), (31,)), None),   # JSON string, order kept
        ):
            with self.subTest(failed_ids=failed_ids):
                row = retry_job_row(failed_ids=failed_ids)
                if status is None:
                    retry, _ = prepare_retry(row, existing=existing)
                    expected = [31] if failed_ids == [31, 99] else [31, 32]
                    self.assertEqual(retry["valid_failed_ids"], expected)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        prepare_retry(row, existing=existing)
                    self.assertEqual(raised.exception.status_code, status)

    def test_prepare_target_matrix(self):
        # saved community: label/chat/topic come from the community row
        retry, _ = prepare_retry(
            retry_job_row(target_type="saved_comm", comm_id=5),
            comm=("Group", " -100123 ", 9))
        self.assertEqual(retry["target_chat"], "-100123")
        self.assertEqual(retry["target_label"], "Group")
        self.assertEqual(retry["topic_id"], 9)
        # saved community deleted since
        with self.assertRaises(HTTPException) as raised:
            prepare_retry(retry_job_row(target_type="saved_comm", comm_id=5),
                          comm=None)
        self.assertEqual(raised.exception.status_code, 404)
        # private ignores comm_id; unknown target types fall back to private
        for target_type in ("private", "saved_comm", "mystery"):
            with self.subTest(target_type=target_type):
                retry, _ = prepare_retry(retry_job_row(
                    target_type=target_type, comm_id=None))
                self.assertEqual(retry["target_chat"], 25)
                self.assertIsNone(retry["topic_id"])

    def test_prepare_stored_settings_bounds(self):
        for overrides, status in (
            ({"delay_sec": -1}, 400), ({"delay_sec": 61}, 400),
            ({"delay_sec": float("inf")}, 400),
            ({"delay_sec": float("nan")}, 400),
            ({"delay_sec": 60}, None), ({"delay_sec": None}, None),
            ({"open_period": 4}, 400), ({"open_period": 601}, 400),
            ({"open_period": 5}, None), ({"open_period": 600}, None),
            ({"written_delivery_method": "bogus"}, 500),
            ({"written_delivery_method": None}, None),
            ({"is_anonymous": None}, None),
        ):
            with self.subTest(overrides=overrides):
                row = retry_job_row(**overrides)
                if status is None:
                    retry, _ = prepare_retry(row)
                    if overrides.get("is_anonymous") is None and \
                            "is_anonymous" in overrides:
                        self.assertTrue(retry["is_anonymous"])
                    if overrides.get("written_delivery_method") is None and \
                            "written_delivery_method" in overrides:
                        self.assertEqual(retry["written_delivery_method"],
                                         "classic")
                else:
                    with self.assertRaises(HTTPException) as raised:
                        prepare_retry(row)
                    self.assertEqual(raised.exception.status_code, status)

    def create_retry(self, retry=None, actor=None, one=((None,), (99,)),
                     bank=None, rowcounts=()):
        retry = retry or {
            "source_job_id": 12, "bank_id": 4, "target_type": "private",
            "comm_id": None, "target_label": "Private", "topic_id": None,
            "target_chat": 25, "quiz_title": "Quiz",
            "valid_failed_ids": [31], "delay_sec": 0,
            "shuffle_options": False, "open_period": None,
            "shuffle_questions": False, "is_anonymous": True,
            "track_responses": False, "written_delivery_method": "classic",
            "show_question_category": False, "show_section_counts": False,
            "send_titles": False,
        }
        conn = FakeConn(FakeCursor(one=list(one), rowcounts=rowcounts))
        with patch.object(index, "PooledConn", pooled(conn)), \
                patch.object(index, "get_bank_record",
                             return_value=bank if bank is not None else
                             {"id": 4, "name": "B", "owner_id": 25}):
            result = index._create_failed_publish_retry_job(
                actor or dict(ADMIN), retry)
        return result, conn

    def test_create_retry_claim_matrix(self):
        cases = [
            ("source_missing", (None,), 404),
            ("already_retried", ((55,),), 409),
            ("ok", ((None,), (99,)), None),
            ("claim_race_lost", ((None,), (99,)), 409),
        ]
        for name, one, status in cases:
            with self.subTest(case=name):
                rowcounts = (1, 1, 0) if name == "claim_race_lost" else ()
                if status is None:
                    job_id, conn = self.create_retry(one=one)
                    self.assertEqual(job_id, 99)
                    self.assertEqual(conn.commits, 1)
                    insert = conn.cursor_instance.queries[1]
                    payload = json.loads(insert[1][-2])
                    self.assertTrue(payload["is_retry"])
                    self.assertEqual(payload["question_ids"], [31])
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.create_retry(one=one, rowcounts=rowcounts)
                    self.assertEqual(raised.exception.status_code, status)
        # bank vanished / bank access revoked since the original job
        with self.assertRaises(HTTPException) as raised:
            self.create_retry(bank=False)
        self.assertEqual(raised.exception.status_code, 404)
        with self.assertRaises(HTTPException) as raised:
            self.create_retry(bank={"id": 4, "name": "B", "owner_id": 30})
        self.assertEqual(raised.exception.status_code, 403)
        # anonymous flag is forced off in storage when tracking responses
        retry = {"source_job_id": None, "bank_id": 4,
                 "target_type": "private", "comm_id": None,
                 "target_label": "P", "topic_id": None, "target_chat": 25,
                 "quiz_title": "", "valid_failed_ids": [31], "delay_sec": 0,
                 "shuffle_options": False, "open_period": None,
                 "shuffle_questions": False, "is_anonymous": True,
                 "track_responses": True,
                 "written_delivery_method": "classic",
                 "show_question_category": False,
                 "show_section_counts": False, "send_titles": True}
        job_id, conn = self.create_retry(retry=retry, one=((99,),))
        insert_params = conn.cursor_instance.queries[0][1]
        self.assertFalse(insert_params[12])  # is_anonymous column
        self.assertTrue(insert_params[13])   # track_responses column

    async def test_retry_endpoint_matrix(self):
        retry = {
            "bank_id": 4, "target_type": "private", "comm_id": None,
            "target_label": "Private", "topic_id": None, "target_chat": 25,
            "quiz_title": "Quiz", "valid_failed_ids": [31, 32],
            "delay_sec": 0, "shuffle_options": False, "open_period": None,
            "shuffle_questions": False, "is_anonymous": True,
            "track_responses": False, "written_delivery_method": "classic",
            "show_question_category": False, "show_section_counts": True,
            "send_titles": False,
        }
        # no publish permission
        dispatch = Dispatch({"verify_actor": [dict(ADMIN, can_publish=False)]})
        with patch.object(index, "run_in_threadpool", new=dispatch):
            with self.assertRaises(HTTPException) as raised:
                await index.retry_failed_questions(
                    index.RetryFailedReq(job_id=12), BackgroundTasks(), "i")
        self.assertEqual(raised.exception.status_code, 403)
        # tracked retry to a channel is refused; group is fine
        for chat_type, status in (("channel", 400), ("supergroup", None),
                                  ("group", None)):
            with self.subTest(chat_type=chat_type):
                tracked = dict(retry, track_responses=True,
                               target_type="saved_comm", target_chat="-100")
                dispatch = Dispatch({
                    "verify_actor": [dict(ADMIN)],
                    "_prepare_failed_publish_retry": [tracked],
                    "_create_failed_publish_retry_job": [99],
                })
                bot_app = MagicMock()
                bot_app.bot.get_chat = AsyncMock(
                    return_value=SimpleNamespace(type=chat_type))
                bot_app.__aenter__ = AsyncMock(return_value=bot_app)
                bot_app.__aexit__ = AsyncMock(return_value=False)
                background = BackgroundTasks()
                with patch.object(index, "run_in_threadpool", new=dispatch), \
                        patch.object(index, "build_bot_app",
                                     return_value=bot_app):
                    if status is None:
                        result = await index.retry_failed_questions(
                            index.RetryFailedReq(job_id=12), background, "i")
                        self.assertEqual(result["retried_count"], 2)
                        self.assertEqual(len(background.tasks), 1)
                        self.assertEqual(index._job_controls[99], "running")
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            await index.retry_failed_questions(
                                index.RetryFailedReq(job_id=12), background,
                                "i")
                        self.assertEqual(raised.exception.status_code, status)
        # get_chat failure while verifying a tracked destination
        tracked = dict(retry, track_responses=True,
                       target_type="saved_comm", target_chat="-100")
        dispatch = Dispatch({
            "verify_actor": [dict(ADMIN)],
            "_prepare_failed_publish_retry": [tracked],
        })
        bot_app = MagicMock()
        bot_app.bot.get_chat = AsyncMock(side_effect=RuntimeError("no chat"))
        bot_app.__aenter__ = AsyncMock(return_value=bot_app)
        bot_app.__aexit__ = AsyncMock(return_value=False)
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "build_bot_app", return_value=bot_app):
            with self.assertRaises(HTTPException) as raised:
                await index.retry_failed_questions(
                    index.RetryFailedReq(job_id=12), BackgroundTasks(), "i")
        self.assertEqual(raised.exception.status_code, 400)


# --------------------------------------------------------------------------
# Batch publish input bounds + endpoint validation
# --------------------------------------------------------------------------

def batch_req(**overrides):
    data = {"bank_id": 4, "question_ids": [8], "target_type": "private"}
    data.update(overrides)
    return index.BatchPublishReq(**data)


def publish_question_row(qid=8, q_type="mcq", question="Q?", options=("A", "B"),
                         correct=0, explanation="", category="",
                         options_json=None):
    opts = list(options) + ["-"] * (4 - len(options))
    return (qid, q_type, question, opts[0], opts[1], opts[2], opts[3],
            options_json, correct, explanation, category)


class BatchPublishBoundsTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def test_request_model_bounds_matrix(self):
        valid = [
            {}, {"question_ids": list(range(500))}, {"delay_sec": 60},
            {"delay_sec": 0}, {"open_period": 5}, {"open_period": 600},
            {"open_period": None}, {"limit_count": 1},
            {"limit_count": 500}, {"quiz_title": "x" * 500},
            {"written_delivery_method": "reveal"},
        ]
        for overrides in valid:
            with self.subTest(overrides=list(overrides), valid=True):
                batch_req(**overrides)
        invalid = [
            {"question_ids": []}, {"question_ids": list(range(501))},
            {"delay_sec": -0.1}, {"delay_sec": 60.1},
            {"delay_sec": float("inf")}, {"delay_sec": float("nan")},
            {"open_period": 4}, {"open_period": 601}, {"open_period": 0},
            {"limit_count": 0}, {"limit_count": 501},
            {"quiz_title": "x" * 501},
            {"written_delivery_method": "bogus"},
        ]
        for overrides in invalid:
            with self.subTest(overrides=list(overrides), valid=False):
                with self.assertRaises(ValidationError):
                    batch_req(**overrides)

    async def publish(self, req, actor=None, bank=None, conn=None):
        background = BackgroundTasks()
        with patch.object(index, "verify_actor",
                          return_value=actor or dict(ADMIN)), \
                patch.object(index, "get_bank_record",
                             return_value=bank if bank is not None else
                             {"id": 4, "name": "B", "owner_id": 25}), \
                patch.object(index, "PooledConn",
                             pooled(conn or FakeConn(FakeCursor(
                                 one=[(99,)],
                                 all_rows=[[publish_question_row()]])))):
            result = await index.publish_batch(req, background, "init")
        return result, background

    async def test_endpoint_pre_db_validation_matrix(self):
        cases = [
            ("no_permission", batch_req(), dict(ADMIN, can_publish=False), 403),
            ("duplicate_ids", batch_req(question_ids=[8, 8]), None, 400),
            ("no_bank", batch_req(bank_id=None), None, 400),
            ("bad_method", index.BatchPublishReq.model_construct(
                bank_id=4, question_ids=[8], target_type="private",
                written_delivery_method="bogus", track_responses=False,
                comm_id=None), None, 400),
        ]
        for name, req, actor, status in cases:
            with self.subTest(case=name):
                with self.assertRaises(HTTPException) as raised:
                    await self.publish(req, actor=actor)
                self.assertEqual(raised.exception.status_code, status)
        with self.assertRaises(HTTPException) as raised:
            await self.publish(batch_req(), bank=False)
        self.assertEqual(raised.exception.status_code, 404)
        with self.assertRaises(HTTPException) as raised:
            await self.publish(
                batch_req(),
                bank={"id": 4, "name": "B", "owner_id": 30,
                      "owner_name": "X"})
        self.assertEqual(raised.exception.status_code, 403)

    async def test_endpoint_target_and_question_validation_matrix(self):
        def conn_for(rows, one=()):
            return FakeConn(FakeCursor(one=list(one), all_rows=[rows]))
        cases = [
            ("question_not_in_bank", batch_req(question_ids=[8, 9]),
             conn_for([publish_question_row(8)]), 400),
            ("saved_comm_without_id",
             batch_req(target_type="saved_comm", comm_id=None),
             conn_for([publish_question_row()]), 400),
            ("saved_comm_missing",
             batch_req(target_type="saved_comm", comm_id=5),
             conn_for([publish_question_row()], one=[None]), 404),
            ("unknown_target", batch_req(target_type="carrier_pigeon"),
             conn_for([publish_question_row()]), 400),
            ("only_titles", batch_req(),
             conn_for([publish_question_row(q_type="title")]), 400),
            ("mcq_one_option", batch_req(),
             conn_for([publish_question_row(options=("A",))]), 400),
            ("mcq_question_301", batch_req(),
             conn_for([publish_question_row(question="Q" * 301)]), 400),
            ("mcq_option_101", batch_req(),
             conn_for([publish_question_row(options=("A" * 101, "B"))]), 400),
            ("mcq_correct_invalid", batch_req(),
             conn_for([publish_question_row(correct=5)]), 400),
            ("mcq_explanation_201", batch_req(),
             conn_for([publish_question_row(explanation="E" * 201)]), 400),
            ("category_prefix_overflows", batch_req(
                show_question_category=True),
             conn_for([publish_question_row(question="Q" * 298,
                                            category="med66")]), 400),
            ("written_long_ok", batch_req(),
             conn_for([publish_question_row(
                 q_type="written", question="Q" * 1000,
                 options=("-", "-"))], one=[(99,)]), None),
        ]
        for name, req, conn, status in cases:
            with self.subTest(case=name):
                if status is None:
                    result, background = await self.publish(req, conn=conn)
                    self.assertEqual(result["status"], "queued")
                else:
                    with self.assertRaises(HTTPException) as raised:
                        await self.publish(req, conn=conn)
                    self.assertEqual(raised.exception.status_code, status)

    async def test_tracked_saved_comm_channel_guard(self):
        req = batch_req(target_type="saved_comm", comm_id=5,
                        track_responses=True)
        for chat_type, status in (("channel", 400), ("supergroup", None)):
            with self.subTest(chat_type=chat_type):
                # first conn: community lookup for the guard;
                # second conn: the job-creation transaction
                guard_conn = FakeConn(FakeCursor(one=[("-100123",)]))
                job_conn = FakeConn(FakeCursor(
                    one=[("Group", "-100123", 9), (99,)],
                    all_rows=[[publish_question_row()]]))
                bot_app = MagicMock()
                bot_app.bot.get_chat = AsyncMock(
                    return_value=SimpleNamespace(type=chat_type))
                bot_app.__aenter__ = AsyncMock(return_value=bot_app)
                bot_app.__aexit__ = AsyncMock(return_value=False)
                background = BackgroundTasks()
                with patch.object(index, "verify_actor",
                                  return_value=dict(ADMIN)), \
                        patch.object(index, "get_bank_record",
                                     return_value={"id": 4, "name": "B",
                                                   "owner_id": 25}), \
                        patch.object(index, "PooledConn",
                                     pooled([guard_conn, job_conn])), \
                        patch.object(index, "build_bot_app",
                                     return_value=bot_app):
                    if status is None:
                        result = await index.publish_batch(
                            req, background, "init")
                        self.assertEqual(result["target_label"], "Group")
                        self.assertEqual(len(background.tasks), 1)
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            await index.publish_batch(req, background, "init")
                        self.assertEqual(raised.exception.status_code, status)
        # tracked but no community chosen / community gone
        for comm_id, one, status in ((None, [], 400), (5, [None], 404)):
            with self.subTest(comm_id=comm_id):
                conn = FakeConn(FakeCursor(one=one))
                with patch.object(index, "verify_actor",
                                  return_value=dict(ADMIN)), \
                        patch.object(index, "get_bank_record",
                                     return_value={"id": 4, "name": "B",
                                                   "owner_id": 25}), \
                        patch.object(index, "PooledConn", pooled(conn)):
                    with self.assertRaises(HTTPException) as raised:
                        await index.publish_batch(
                            batch_req(target_type="saved_comm",
                                      comm_id=comm_id, track_responses=True),
                            BackgroundTasks(), "init")
                self.assertEqual(raised.exception.status_code, status)

    async def test_limit_count_titles_and_success_payload(self):
        rows = [
            publish_question_row(1, q_type="title", question="Lec 1"),
            publish_question_row(2), publish_question_row(3),
            publish_question_row(4, q_type="title", question="Lec 2"),
            publish_question_row(5),
        ]
        for send_titles, limit, expected_ids in (
            (True, 2, [1, 2, 3, 4]),    # trailing title kept
            (False, 2, [2, 3]),
            (True, None, [1, 2, 3, 4, 5]),
            (False, 10, [2, 3, 5]),
        ):
            with self.subTest(send_titles=send_titles, limit=limit):
                conn = FakeConn(FakeCursor(one=[(99,)], all_rows=[rows]))
                req = batch_req(question_ids=[1, 2, 3, 4, 5],
                                send_titles=send_titles, limit_count=limit,
                                quiz_title="  Quiz  ", track_responses=True,
                                is_anonymous=True)
                result, background = await self.publish(req, conn=conn)
                self.assertEqual(result["job_id"], 99)
                insert = conn.cursor_instance.queries[-1]
                payload = json.loads(insert[1][-1])
                self.assertEqual(payload["question_ids"], expected_ids)
                self.assertEqual(result["queued_count"],
                                 sum(1 for i in expected_ids
                                     if i in (2, 3, 5)))
                # stored title stripped; anonymity forced off when tracking
                self.assertEqual(insert[1][7], "Quiz")
                self.assertFalse(insert[1][12])
                self.assertEqual(len(background.tasks), 1)
                self.assertEqual(index._job_controls[99], "running")
        # show_section_counts implies send_titles in the payload
        conn = FakeConn(FakeCursor(one=[(99,)], all_rows=[rows[:2]]))
        req = batch_req(question_ids=[1, 2], show_section_counts=True)
        await self.publish(req, conn=conn)
        payload = json.loads(conn.cursor_instance.queries[-1][1][-1])
        self.assertTrue(payload["send_titles"])


# --------------------------------------------------------------------------
# Publish response tracking on/off
# --------------------------------------------------------------------------

class PublishResponseTrackingMatrixTests(StateIsolation, unittest.TestCase):
    def record(self, job_row, option_ids, user=None):
        conn = FakeConn(FakeCursor(one=[job_row]))
        with patch.object(index, "PooledConn", pooled(conn)):
            result = index._record_publish_job_poll_answer(
                "poll-1", user or make_user(), option_ids)
        return result, conn

    def test_record_matrix(self):
        cases = [
            # (job_row, option_ids, expected, stored_statement_kind)
            (None, [1], False, None),                    # unknown poll
            ((False, "classic"), [1], True, None),       # tracking off
            ((False, None), [1], True, None),
            ((False, "reveal"), [1], True, "insert"),    # reveal stores
            ((True, "classic"), [0], True, "insert"),
            ((True, "classic"), [1, 0], True, "insert"),  # first wins
            ((True, "classic"), [], True, "delete"),      # withdrawn vote
            ((False, "reveal"), [], True, "delete"),
            ((False, "classic"), [], True, None),
        ]
        for job_row, option_ids, expected, kind in cases:
            with self.subTest(job_row=job_row, option_ids=option_ids):
                result, conn = self.record(job_row, option_ids)
                self.assertEqual(result, expected)
                queries = conn.cursor_instance.queries
                if kind is None:
                    self.assertEqual(len(queries), 1)
                else:
                    self.assertEqual(len(queries), 2)
                    if kind == "insert":
                        self.assertIn("ON CONFLICT", queries[1][0])
                        self.assertEqual(queries[1][1][-1], option_ids[0])
                    else:
                        self.assertIn("DELETE FROM publish_job_responses",
                                      queries[1][0])
                        self.assertEqual(queries[1][1], ("poll-1", 42))

    def test_record_truncates_identity_fields(self):
        user = make_user(first_name="N" * 200, username="u" * 100)
        _, conn = self.record((True, "classic"), [1], user=user)
        params = conn.cursor_instance.queries[1][1]
        self.assertEqual(len(params[2]), 128)
        self.assertEqual(len(params[3]), 64)

    def test_register_poll_params(self):
        conn = FakeConn(FakeCursor())
        with patch.object(index, "PooledConn", pooled(conn)):
            index._register_publish_job_poll(
                7, 8, 12345, "Q?", ["A", "B"], "mcq", 1, -100, 55, 9, None)
        params = conn.cursor_instance.queries[0][1]
        self.assertEqual(params[0], "12345")     # poll id stringified
        self.assertEqual(params[7], "-100")      # chat id stringified
        self.assertEqual(json.loads(params[4]), ["A", "B"])

    def responses(self, one, all_rows=(), actor=None):
        conn = FakeConn(FakeCursor(one=list(one), all_rows=list(all_rows)))
        with patch.object(index, "verify_actor",
                          return_value=actor or dict(ADMIN)), \
                patch.object(index, "PooledConn", pooled(conn)):
            return index.get_publish_job_responses(7, "i"), conn

    def test_responses_endpoint_matrix(self):
        with self.assertRaises(HTTPException) as raised:
            self.responses([None])
        self.assertEqual(raised.exception.status_code, 404)
        with self.assertRaises(HTTPException) as raised:
            self.responses([(30, True, "classic")])
        self.assertEqual(raised.exception.status_code, 403)
        for actor in (dict(OWNER), dict(ADMIN, can_manage_admins=True)):
            with self.subTest(role=actor["role"]):
                result, _ = self.responses(
                    [(30, False, "classic")], actor=actor)
                self.assertFalse(result["track_responses"])
                self.assertEqual(result["questions"], [])
        # tracking off + reveal still exposes the written self-assessments
        result, _ = self.responses([(25, False, "reveal")], all_rows=[[]])
        self.assertTrue(result["track_responses"])

    def test_responses_grouping_and_correctness(self):
        answered = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [
            ("p1", 8, "Q1", ["A", "B"], "mcq", 1, "Ann", "ann", 1, answered),
            ("p1", 8, "Q1", ["A", "B"], "mcq", 1, "Bob", "", 0, answered),
            ("p1", 8, "Q1", ["A", "B"], "mcq", 1, None, None, 9, answered),
            ("p2", 9, "Essay", '["Yes", "No"]', "written", None,
             "Cat", "cat", 0, None),
            ("p3", 10, "Q3", ["A", "B"], "mcq", 0, None, None, None, None),
        ]
        result, _ = self.responses([(25, True, "classic")], all_rows=[rows])
        questions = {q["question_id"]: q for q in result["questions"]}
        self.assertEqual(len(questions[8]["responses"]), 2)  # bad idx dropped
        self.assertEqual(
            [(r["name"], r["answer"], r["is_correct"])
             for r in questions[8]["responses"]],
            [("Ann", "B", True), ("Bob", "A", False)])
        self.assertIsNone(questions[9]["responses"][0]["is_correct"])
        self.assertIsNone(questions[9]["responses"][0]["answered_at"])
        self.assertEqual(questions[10]["responses"], [])

    def test_written_callback_loaders(self):
        conn = FakeConn(FakeCursor(one=[None]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._load_publish_written_callback("wqcb_x"))
        conn = FakeConn(FakeCursor(one=[(8, "Essay", '["Yes", "No"]', -100,
                                         55, 9)]))
        with patch.object(index, "PooledConn", pooled(conn)):
            record = index._load_publish_written_callback("wqcb_x")
        self.assertEqual(record["chat_id"], "-100")
        self.assertEqual(record["options"], ["Yes", "No"])
        conn = FakeConn(FakeCursor(one=[(11, 2, 42, 99, "Essay",
                                         ["Yes", "No"], None)]))
        with patch.object(index, "PooledConn", pooled(conn)):
            record = index._load_collective_written_callback("tok")
        self.assertEqual(record["answer"], "")
        self.assertEqual(conn.cursor_instance.queries[0][1], ("cqcb_tok",))
        conn = FakeConn(FakeCursor(one=[None]))
        with patch.object(index, "PooledConn", pooled(conn)):
            self.assertIsNone(index._load_collective_written_callback("tok"))


# --------------------------------------------------------------------------
# Webhook secret, dedupe, instant ack, concurrency
# --------------------------------------------------------------------------

class WebhookSecretTests(StateIsolation, unittest.TestCase):
    def test_secret_validation_matrix(self):
        secret = index._telegram_webhook_secret("bot-token")
        self.assertEqual(len(secret), 64)
        self.assertRegex(secret, r"^[0-9a-f]{64}$")
        self.assertEqual(secret, index._telegram_webhook_secret("bot-token"))
        cases = [
            (secret, "bot-token", True),
            (secret.upper(), "bot-token", False),
            (secret, "other-token", False),
            ("", "bot-token", False),
            (None, "bot-token", False),
            (secret, "", False),
            (secret, None, False),
            ("x" * 64, "bot-token", False),
        ]
        for received, token, expected in cases:
            with self.subTest(received=bool(received), token=token):
                self.assertEqual(
                    index._is_valid_telegram_webhook_secret(received, token),
                    expected)

    def test_non_ascii_secret_header_is_rejected_not_500(self):
        # A non-ASCII secret header is rejected (False), not a TypeError
        # from hmac.compare_digest. Headers arrive latin-1 decoded, so
        # this is reachable.
        self.assertFalse(
            index._is_valid_telegram_webhook_secret("sécret", "bot-token"))


class TelegramUpdateDedupeTests(StateIsolation, unittest.TestCase):
    def test_claim_complete_release_lifecycle(self):
        self.assertEqual(index._claim_telegram_update(100), "new")
        self.assertEqual(index._claim_telegram_update(100), "in_progress")
        self.assertEqual(index._claim_telegram_update(101), "new")
        index._complete_telegram_update(100)
        self.assertEqual(index._claim_telegram_update(100), "duplicate")
        index._release_telegram_update(101)
        self.assertEqual(index._claim_telegram_update(101), "new")
        # completing twice / releasing unknown ids is harmless
        index._complete_telegram_update(100)
        index._release_telegram_update(999)
        self.assertEqual(index._claim_telegram_update(100), "duplicate")

    def test_invalid_update_ids_are_never_deduped(self):
        for update_id in (None, "abc", "", object(), [1]):
            with self.subTest(update_id=type(update_id).__name__):
                self.assertEqual(index._claim_telegram_update(update_id), "new")
                self.assertEqual(index._claim_telegram_update(update_id), "new")
                index._complete_telegram_update(update_id)   # no crash
                index._release_telegram_update(update_id)
        # numeric strings dedupe against the same integer id
        self.assertEqual(index._claim_telegram_update("200"), "new")
        self.assertEqual(index._claim_telegram_update(200), "in_progress")

    def test_ttl_prune_expires_processed_and_inflight(self):
        now = time.monotonic()
        index._processed_update_ids[1] = now - index._UPDATE_DEDUPE_TTL_SECONDS - 1
        index._processed_update_ids[2] = now
        index._inflight_update_ids[3] = now - index._UPDATE_DEDUPE_TTL_SECONDS - 1
        index._dedupe_last_prune = now - 61
        self.assertEqual(index._claim_telegram_update(1), "new")
        self.assertEqual(index._claim_telegram_update(2), "duplicate")
        self.assertEqual(index._claim_telegram_update(3), "new")
        # prune is throttled: a second expired entry survives within a minute
        index._processed_update_ids[4] = now - index._UPDATE_DEDUPE_TTL_SECONDS - 1
        self.assertEqual(index._claim_telegram_update(4), "duplicate")

    def test_dedupe_stores_are_bounded(self):
        with patch.object(index, "_UPDATE_DEDUPE_MAX", 3):
            for update_id in range(5):
                self.assertEqual(index._claim_telegram_update(update_id), "new")
            self.assertLessEqual(len(index._inflight_update_ids), 3)
            # oldest inflight entries were evicted and can be reclaimed
            self.assertEqual(index._claim_telegram_update(0), "new")
            for update_id in range(10, 15):
                index._complete_telegram_update(update_id)
            self.assertLessEqual(len(index._processed_update_ids), 3)


def webhook_request(data=None, secret="valid", json_side_effect=None):
    request = MagicMock()
    headers = {}
    if secret == "valid":
        headers["X-Telegram-Bot-Api-Secret-Token"] = \
            index._telegram_webhook_secret("bot-token")
    elif secret is not None:
        headers["X-Telegram-Bot-Api-Secret-Token"] = secret
    request.headers = headers
    if json_side_effect is not None:
        request.json = AsyncMock(side_effect=json_side_effect)
    else:
        request.json = AsyncMock(return_value=data)
    return request


class FakeBotApp:
    def __init__(self, process=None):
        self.bot = MagicMock()
        self.processed = []
        self._process = process

    async def process_update(self, update):
        if self._process is not None:
            await self._process(update)
        self.processed.append(update)


class WebhookEndpointTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def drain(self):
        await asyncio.gather(*list(index._background_update_tasks),
                             return_exceptions=True)

    def webhook_patches(self, bot_app):
        return (
            patch.object(index, "BOT_TOKEN", "bot-token"),
            patch.object(index, "get_base_url",
                         return_value="https://example.com"),
            patch.object(index, "_get_shared_bot_app",
                         new=AsyncMock(return_value=bot_app)),
            patch.object(index.Update, "de_json",
                         side_effect=lambda data, bot: data),
        )

    async def test_secret_gate_matrix(self):
        bot_app = FakeBotApp()
        for secret in (None, "", "wrong", "x" * 64):
            with self.subTest(secret=secret):
                request = webhook_request({"update_id": 1}, secret=secret)
                patches = self.webhook_patches(bot_app)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaises(HTTPException) as raised:
                        await index.telegram_webhook(request)
                self.assertEqual(raised.exception.status_code, 403)
                request.json.assert_not_awaited()
        self.assertEqual(bot_app.processed, [])

    async def test_duplicate_inflight_and_after_success(self):
        gate = asyncio.Event()

        async def slow(update):
            await gate.wait()
        bot_app = FakeBotApp(process=slow)
        patches = self.webhook_patches(bot_app)
        with patches[0], patches[1], patches[2], patches[3]:
            first = await index.telegram_webhook(
                webhook_request({"update_id": 500}))
            self.assertEqual(first, {"ok": True})
            # redelivery while the first attempt is still running: 503 so
            # Telegram retries instead of the update being acked and lost
            with self.assertRaises(HTTPException) as raised:
                await index.telegram_webhook(
                    webhook_request({"update_id": 500}))
            self.assertEqual(raised.exception.status_code, 503)
            gate.set()
            await self.drain()
            # after success the same update is a plain duplicate ack
            again = await index.telegram_webhook(
                webhook_request({"update_id": 500}))
            self.assertEqual(again, {"ok": True, "duplicate": True})
        self.assertEqual(len(bot_app.processed), 1)

    async def test_failure_releases_claim_for_retry(self):
        attempts = {"count": 0}

        async def flaky(update):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("handler exploded")
        bot_app = FakeBotApp(process=flaky)
        patches = self.webhook_patches(bot_app)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(
                await index.telegram_webhook(
                    webhook_request({"update_id": 501})), {"ok": True})
            await self.drain()
            # claim was released, so Telegram's retry is processed
            self.assertEqual(
                await index.telegram_webhook(
                    webhook_request({"update_id": 501})), {"ok": True})
            await self.drain()
            self.assertEqual(
                await index.telegram_webhook(
                    webhook_request({"update_id": 501})),
                {"ok": True, "duplicate": True})
        self.assertEqual(attempts["count"], 2)

    async def test_instant_ack_and_concurrent_distinct_updates(self):
        gate = asyncio.Event()
        started = []

        async def slow(update):
            started.append(update["update_id"])
            await gate.wait()
        bot_app = FakeBotApp(process=slow)
        patches = self.webhook_patches(bot_app)
        with patches[0], patches[1], patches[2], patches[3]:
            results = await asyncio.wait_for(asyncio.gather(
                index.telegram_webhook(webhook_request({"update_id": 601})),
                index.telegram_webhook(webhook_request({"update_id": 602})),
                index.telegram_webhook(webhook_request({"update_id": 603})),
            ), timeout=2)
            self.assertEqual(results, [{"ok": True}] * 3)
            await asyncio.sleep(0.05)
            self.assertEqual(sorted(started), [601, 602, 603])
            gate.set()
            await self.drain()
        self.assertEqual(len(bot_app.processed), 3)

    async def test_missing_or_malformed_update_id_still_processes(self):
        bot_app = FakeBotApp()
        patches = self.webhook_patches(bot_app)
        payloads = [{}, {"update_id": None}, {"update_id": "abc"},
                    ["not", "a", "dict"], "string", 42]
        with patches[0], patches[1], patches[2], patches[3]:
            for payload in payloads:
                with self.subTest(payload=repr(payload)):
                    result = await index.telegram_webhook(
                        webhook_request(payload))
                    self.assertEqual(result, {"ok": True})
                    await self.drain()
        self.assertEqual(len(bot_app.processed), len(payloads))
        # string numeric ids dedupe like integers
        with patches[0], patches[1], patches[2], patches[3]:
            await index.telegram_webhook(webhook_request({"update_id": "700"}))
            await self.drain()
            result = await index.telegram_webhook(
                webhook_request({"update_id": 700}))
            self.assertEqual(result, {"ok": True, "duplicate": True})

    async def test_invalid_json_body_is_400_not_500(self):
        # A malformed webhook body is a clean 400, not an unhandled 500
        # from request.json() raising.
        bot_app = FakeBotApp()
        patches = self.webhook_patches(bot_app)
        request = webhook_request(json_side_effect=ValueError("bad json"))
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(HTTPException) as raised:
                await index.telegram_webhook(request)
        self.assertEqual(raised.exception.status_code, 400)

    async def test_shared_bot_app_failure_releases_claim(self):
        patches = self.webhook_patches(FakeBotApp())
        with patches[0], patches[1], \
                patch.object(index, "_get_shared_bot_app",
                             new=AsyncMock(side_effect=RuntimeError("no bot"))), \
                patches[3]:
            result = await index.telegram_webhook(
                webhook_request({"update_id": 800}))
            self.assertEqual(result, {"ok": True})  # acked instantly
            await self.drain()
        self.assertNotIn(800, index._inflight_update_ids)
        self.assertNotIn(800, index._processed_update_ids)

    async def test_setup_webhook_owner_only_and_registration(self):
        request = MagicMock()
        with patch.object(index, "verify_actor", return_value=dict(ADMIN)):
            with self.assertRaises(HTTPException) as raised:
                await index.setup_webhook(request, "init")
        self.assertEqual(raised.exception.status_code, 403)
        bot_app = MagicMock()
        bot_app.bot.set_webhook = AsyncMock()
        bot_app.bot.set_my_commands = AsyncMock()
        bot_app.bot.set_chat_menu_button = AsyncMock()
        bot_app.__aenter__ = AsyncMock(return_value=bot_app)
        bot_app.__aexit__ = AsyncMock(return_value=False)
        with patch.object(index, "verify_actor", return_value=dict(OWNER)), \
                patch.object(index, "get_base_url",
                             return_value="https://example.com"), \
                patch.object(index, "init_db") as init_db, \
                patch.object(index, "BOT_TOKEN", "bot-token"), \
                patch.object(index, "build_bot_app", return_value=bot_app):
            result = await index.setup_webhook(request, "init")
        init_db.assert_called_once()
        self.assertEqual(result["webhook_url"],
                         "https://example.com/api/webhook")
        webhook_kwargs = bot_app.bot.set_webhook.await_args.kwargs
        self.assertEqual(
            webhook_kwargs["secret_token"],
            index._telegram_webhook_secret("bot-token"))
        commands = bot_app.bot.set_my_commands.await_args.args[0]
        self.assertEqual([c.command for c in commands],
                         ["start", "stop", "skip", "id"])
        bot_app.bot.set_chat_menu_button.assert_awaited_once()


# --------------------------------------------------------------------------
# Bot handler registration + commands (/start, /id, /stop, /skip)
# --------------------------------------------------------------------------

TOKEN = "abcdefghij"          # 10 chars, the minimum deep-link token
QUIZ_INFO = {"id": 4, "title": "Revision", "is_active": True,
             "participant_selects_topics": False, "question_count": 12}


class BotRegistrationTests(StateIsolation, unittest.TestCase):
    def test_registered_handlers_and_patterns(self):
        handlers = bot_handlers()
        commands = {
            name: h.commands for name, h in handlers.items()
            if hasattr(h, "commands") and h.commands
        }
        self.assertEqual(commands, {
            "start_cmd": frozenset({"start"}),
            "stop_collective_quiz_cmd": frozenset({"stop"}),
            "skip_collective_quiz_question_cmd": frozenset({"skip"}),
            "id_cmd": frozenset({"id"}),
        })
        for name in ("written_answer_callback", "job_callback",
                     "collective_quiz_start_callback",
                     "collective_quiz_selection_callback",
                     "written_question_callback",
                     "collective_quiz_poll_answer",
                     "collective_quiz_poll_update", "_error_handler"):
            with self.subTest(handler=name):
                self.assertIn(name, handlers)

    def test_callback_pattern_matrix(self):
        handlers = bot_handlers()
        cases = [
            ("job_callback", "job:pause:12", True),
            ("job_callback", "job:resume:12", True),
            ("job_callback", "job:cancel:12", True),
            ("job_callback", "job:refresh:12", True),
            ("job_callback", "job:delete:12", False),
            ("job_callback", "job:pause:-1", False),
            ("job_callback", "job:pause:abc", False),
            ("job_callback", "job:pause:12:extra", False),
            ("collective_quiz_start_callback", f"cq:start:{TOKEN}", True),
            ("collective_quiz_start_callback", "cq:start:short", False),
            ("collective_quiz_start_callback",
             f"cq:start:{'a' * 51}", False),
            ("collective_quiz_start_callback", f"cq:start:{TOKEN}!", False),
            ("collective_quiz_selection_callback", f"cq:title:{TOKEN}:10",
             True),
            ("collective_quiz_selection_callback", f"cq:begin:{TOKEN}:10",
             True),
            ("collective_quiz_selection_callback", f"cq:start:{TOKEN}",
             False),
            ("collective_quiz_selection_callback", f"cq:bogus:{TOKEN}",
             False),
            ("written_answer_callback", "wa:j:1:2:0123456789ab", True),
            ("written_answer_callback", "wa:c:1:2:0123456789ab", True),
            ("written_answer_callback", "wa:x:1:2:0123456789ab", False),
            ("written_answer_callback", "wa:j:1:2:xyz", False),
            ("written_question_callback", "wq:b:token:solved", True),
            ("written_question_callback", "wq:", True),  # handler re-checks
            ("written_question_callback", "job:pause:1", False),
        ]
        for name, data, matches in cases:
            with self.subTest(handler=name, data=data):
                pattern = handlers[name].pattern
                self.assertEqual(bool(pattern.search(data)), matches)


class StartCommandTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def run_start(self, args=None, dispatch=None, message=None,
                        user=None, webapp_url="https://example.com"):
        message = message if message is not None else make_message()
        user = user or make_user(first_name="Hazem")
        update = make_update(message=message, user=user)
        dispatch = dispatch or Dispatch()
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await handler("start_cmd", webapp_url)(
                update, make_context(args=args))
        return message, dispatch

    def normal_dispatch(self, profile=None, catalog=None, extra=None):
        mapping = {
            "_wait_for_db_init": [None],
            "get_actor_profile": [profile],
            "_collective_start_catalog": [
                catalog if catalog is not None
                else {"enabled": True, "quizzes": []}],
        }
        if extra:
            mapping.update(extra)
        return Dispatch(mapping)

    async def test_deep_link_parsing_matrix(self):
        # valid tokens reach the quiz lookup; anything else falls through
        # to the ordinary /start flow
        valid = [f"cq_{TOKEN}", f"cq_{'a' * 50}", "cq_A-b_c12345"]
        invalid = ["cq_short", f"cq_{'a' * 51}", "cq_has space!!",
                   "cq_", "start", "", "CQ_" + TOKEN, TOKEN]
        for payload in valid:
            with self.subTest(payload=payload, valid=True):
                dispatch = Dispatch({
                    "_wait_for_db_init": [None],
                    "_collective_quiz_start_info": [dict(QUIZ_INFO)],
                })
                message, _ = await self.run_start([payload], dispatch)
                text = message.reply_text.await_args.args[0]
                self.assertIn("Revision", text)
                self.assertIn("12", text)
                markup = message.reply_text.await_args.kwargs["reply_markup"]
                button = markup.inline_keyboard[0][0]
                self.assertEqual(button.callback_data,
                                 f"cq:start:{payload[3:]}")
        for payload in invalid:
            with self.subTest(payload=payload, valid=False):
                message, dispatch = await self.run_start(
                    [payload], self.normal_dispatch())
                self.assertNotIn("_collective_quiz_start_info",
                                 dispatch.names())
                message.reply_text.assert_awaited_once()
        # extra args after a valid payload are ignored
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "_collective_quiz_start_info": [dict(QUIZ_INFO)],
        })
        message, _ = await self.run_start([f"cq_{TOKEN}", "extra"], dispatch)
        self.assertIn("Revision", message.reply_text.await_args.args[0])

    async def test_deep_link_unavailable_matrix(self):
        for info in (None,
                     dict(QUIZ_INFO, is_active=False),
                     dict(QUIZ_INFO, question_count=0)):
            with self.subTest(info=info):
                dispatch = Dispatch({
                    "_wait_for_db_init": [None],
                    "_collective_quiz_start_info": [info],
                })
                message, _ = await self.run_start([f"cq_{TOKEN}"], dispatch)
                message.reply_text.assert_awaited_once()
                self.assertNotIn("reply_markup",
                                 message.reply_text.await_args.kwargs)
        # topics quiz: section menu, or unavailable when no sections
        topics = dict(QUIZ_INFO, participant_selects_topics=True,
                      title="<b>Quiz</b>")
        for sections, expect_menu in (
            ([], False),
            ([{"id": 10, "title": "Lec", "question_count": 3}], True),
        ):
            with self.subTest(sections=bool(sections)):
                dispatch = Dispatch({
                    "_wait_for_db_init": [None],
                    "_collective_quiz_start_info": [topics],
                    "_collective_quiz_sections": [sections],
                })
                message, _ = await self.run_start([f"cq_{TOKEN}"], dispatch)
                kwargs = message.reply_text.await_args.kwargs
                if expect_menu:
                    self.assertIn("reply_markup", kwargs)
                    self.assertIn("&lt;b&gt;Quiz&lt;/b&gt;",
                                  message.reply_text.await_args.args[0])
                else:
                    self.assertNotIn("reply_markup", kwargs)
        # no effective message: silent return
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "_collective_quiz_start_info": [dict(QUIZ_INFO)],
        })
        update = make_update(message=None, user=make_user())
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await handler("start_cmd")(
                update, make_context(args=[f"cq_{TOKEN}"]))

    @unittest.expectedFailure
    async def test_deep_link_db_failure_still_replies(self):
        # BUG: unlike the catalog path (which degrades gracefully), a DB
        # failure in _collective_quiz_start_info/_collective_quiz_sections
        # propagates out of /start; the user only gets the generic error
        # handler reply instead of the designed fallback.
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "_collective_quiz_start_info": [RuntimeError("db down")],
        })
        message, _ = await self.run_start([f"cq_{TOKEN}"], dispatch)
        message.reply_text.assert_awaited_once()

    async def test_start_user_catalog_matrix(self):
        catalogs = [
            ("present", {"enabled": True, "quizzes": [
                {"title": "Anatomy", "share_url": "https://t.me/b?start=cq_a",
                 "question_count": 30},
                {"title": "Physio", "share_url": "http://t.me/b?start=cq_b",
                 "question_count": 5},
            ]}, 2),
            ("empty_enabled", {"enabled": True, "quizzes": []}, 0),
            ("disabled", {"enabled": False, "quizzes": []}, 0),
            ("bad_urls_filtered", {"enabled": True, "quizzes": [
                {"title": "X", "share_url": "javascript:alert(1)",
                 "question_count": 1},
                {"title": "Y", "share_url": None, "question_count": 1},
                {"title": "Z", "share_url": 42, "question_count": 1},
                {"title": None, "share_url": "https://t.me/b?start=cq_z",
                 "question_count": 1},
            ]}, 1),
        ]
        texts = {}
        for name, catalog, button_count in catalogs:
            with self.subTest(case=name):
                message, _ = await self.run_start(
                    [], self.normal_dispatch(profile=None, catalog=catalog))
                text = message.reply_text.await_args.args[0]
                texts[name] = text
                markup = message.reply_text.await_args.kwargs.get(
                    "reply_markup")
                if button_count:
                    self.assertEqual(len(markup.inline_keyboard),
                                     button_count)
                else:
                    self.assertIsNone(markup)
        # empty vs disabled vs present are distinguishable states
        self.assertNotEqual(texts["empty_enabled"], texts["disabled"])
        self.assertNotEqual(texts["present"], texts["empty_enabled"])

    async def test_start_catalog_failure_retries_then_reports_error(self):
        # first catalog call fails, retry succeeds
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "get_actor_profile": [None],
            "_collective_start_catalog": [
                RuntimeError("db waking"),
                {"enabled": True, "quizzes": [
                    {"title": "A", "share_url": "https://t.me/b?start=cq_a",
                     "question_count": 1}]},
            ],
        })
        with patch.object(index.asyncio, "sleep", new=AsyncMock()):
            message, _ = await self.run_start([], dispatch)
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(len(markup.inline_keyboard), 1)
        # both attempts fail: temporary-error text, never "no quizzes"
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "get_actor_profile": [None],
            "_collective_start_catalog": [RuntimeError("down"),
                                          RuntimeError("still down")],
        })
        with patch.object(index.asyncio, "sleep", new=AsyncMock()):
            message, _ = await self.run_start([], dispatch)
        text = message.reply_text.await_args.args[0]
        self.assertIn("/start", text)
        self.assertIsNone(
            message.reply_text.await_args.kwargs.get("reply_markup"))

    async def test_start_admin_matrix(self):
        profile = {"role": "admin", "user_id": 42, "tag": "<admin>"}
        # https webapp url: management button + catalog buttons
        catalog = {"enabled": True, "quizzes": [
            {"title": "T" * 60, "share_url": "https://t.me/b?start=cq_a",
             "question_count": 2}]}
        message, _ = await self.run_start(
            [], self.normal_dispatch(profile=profile, catalog=catalog))
        text = message.reply_text.await_args.args[0]
        self.assertIn("&lt;admin&gt;", text)
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(len(markup.inline_keyboard), 2)
        self.assertIsNotNone(markup.inline_keyboard[0][0].web_app)
        self.assertLessEqual(
            len(markup.inline_keyboard[1][0].text.split(" •")[0]), 45)
        # no https url anywhere: no web-app button, still replies
        with patch.object(index, "_configured_base_url", return_value=""):
            message, _ = await self.run_start(
                [], self.normal_dispatch(profile=profile), webapp_url="")
        kwargs = message.reply_text.await_args.kwargs
        self.assertIsNone(kwargs.get("reply_markup"))
        # http (non-https) configured url is not offered as a web app
        with patch.object(index, "_configured_base_url",
                          return_value="http://example.com"):
            message, _ = await self.run_start(
                [], self.normal_dispatch(profile=profile), webapp_url="")
        self.assertIsNone(
            message.reply_text.await_args.kwargs.get("reply_markup"))
        # profile lookup failure degrades to the public welcome
        dispatch = Dispatch({
            "_wait_for_db_init": [None],
            "get_actor_profile": [RuntimeError("db down")],
            "_collective_start_catalog": [{"enabled": True, "quizzes": []}],
        })
        message, _ = await self.run_start([], dispatch)
        message.reply_text.assert_awaited_once()
        # rich admin reply failure falls back to a plain reply
        message = make_message()
        message.reply_text = AsyncMock(
            side_effect=[RuntimeError("bad markup"), None])
        await self.run_start(
            [], self.normal_dispatch(profile=profile), message=message)
        self.assertEqual(message.reply_text.await_count, 2)
        # db-init wait failure is swallowed for the normal flow too
        dispatch = Dispatch({
            "_wait_for_db_init": [RuntimeError("init failed")],
            "get_actor_profile": [None],
            "_collective_start_catalog": [{"enabled": False, "quizzes": []}],
        })
        message, _ = await self.run_start([], dispatch)
        message.reply_text.assert_awaited_once()


class IdStopSkipCommandTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def test_id_command_matrix(self):
        cases = [
            # (chat_type, chat_id, title, thread, user, fragments)
            ("private", 42, None, None, make_user(), ["42"]),
            ("group", -100, "Study <Group>", None, make_user(),
             ["Study &lt;Group&gt;", "-100"]),
            ("supergroup", -100, "G", 7, make_user(), ["7"]),
            ("channel", -100, None, None, None, ["-100"]),
            ("private", 42, None, None, None, ["42"]),
        ]
        for chat_type, chat_id, title, thread, user, fragments in cases:
            with self.subTest(chat_type=chat_type, thread=thread,
                              user=bool(user)):
                message = make_message(chat_type=chat_type, chat_id=chat_id,
                                       thread_id=thread, title=title)
                chat = SimpleNamespace(type=chat_type, id=chat_id,
                                       title=title)
                update = make_update(message=message, user=user, chat=chat)
                await handler("id_cmd")(update, make_context())
                kwargs = message.reply_text.await_args.kwargs
                for fragment in fragments:
                    self.assertIn(fragment, kwargs["text"])
                if thread:
                    self.assertEqual(kwargs["message_thread_id"], thread)
                else:
                    self.assertNotIn("message_thread_id", kwargs)
        # missing message/chat: silent
        for update in (make_update(message=None, chat=SimpleNamespace()),
                       make_update(message=make_message(), chat=None)):
            await handler("id_cmd")(update, make_context())

    async def run_stop(self, chat_type="private", stopped=None,
                       bot=None):
        message = make_message(chat_type=chat_type)
        update = make_update(
            message=message, user=make_user(),
            chat=SimpleNamespace(type=chat_type, id=42))
        dispatch = Dispatch(
            {"_stop_latest_collective_quiz_attempt": [stopped]})
        context = make_context(bot=bot)
        with patch.object(index, "run_in_threadpool", new=dispatch):
            await handler("stop_collective_quiz_cmd")(update, context)
        return message, dispatch, context

    async def test_stop_command_matrix(self):
        # group chat: told to use private chat, DB untouched
        message, dispatch, _ = await self.run_stop(chat_type="group")
        message.reply_text.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])
        # nothing running
        message, _, _ = await self.run_stop(stopped=None)
        message.reply_text.assert_awaited_once()
        # stopped with a live poll: poll closed, then confirmation
        bot = make_bot()
        message, _, _ = await self.run_stop(
            stopped={"attempt_id": 11, "quiz_title": "Quiz",
                     "message_id": 123, "poll_id": "poll-1"}, bot=bot)
        bot.stop_poll.assert_awaited_once_with(chat_id=42, message_id=123)
        self.assertIn("Quiz", message.reply_text.await_args.args[0])
        # written-question buttons are removed instead of stopping a poll
        bot = make_bot()
        await self.run_stop(
            stopped={"attempt_id": 11, "quiz_title": "Quiz",
                     "message_id": 123, "poll_id": "cqcb_tok"}, bot=bot)
        bot.edit_message_reply_markup.assert_awaited_once()
        bot.stop_poll.assert_not_awaited()
        # closing failures still confirm the stop; no message id is fine
        bot = make_bot()
        bot.stop_poll = AsyncMock(side_effect=RuntimeError("closed"))
        message, _, _ = await self.run_stop(
            stopped={"attempt_id": 11, "quiz_title": "Quiz",
                     "message_id": 123, "poll_id": "poll-1"}, bot=bot)
        message.reply_text.assert_awaited_once()
        message, _, _ = await self.run_stop(
            stopped={"attempt_id": 11, "quiz_title": "Quiz",
                     "message_id": None, "poll_id": None})
        message.reply_text.assert_awaited_once()

    async def test_skip_command_matrix(self):
        async def run_skip(chat_type="private", poll_id="poll-1",
                           advanced=True):
            message = make_message(chat_type=chat_type)
            update = make_update(
                message=message, user=make_user(),
                chat=SimpleNamespace(type=chat_type, id=42))
            dispatch = Dispatch({"_latest_collective_quiz_poll": [poll_id]})
            with patch.object(index, "run_in_threadpool", new=dispatch), \
                    patch.object(index, "_handle_collective_quiz_poll",
                                 new=AsyncMock(return_value=advanced)) as handle:
                await handler("skip_collective_quiz_question_cmd")(
                    update, make_context())
            return message, dispatch, handle
        message, dispatch, handle = await run_skip(chat_type="supergroup")
        self.assertEqual(dispatch.calls, [])
        handle.assert_not_awaited()
        message, _, handle = await run_skip(poll_id=None)
        handle.assert_not_awaited()
        message.reply_text.assert_awaited_once()
        for advanced in (True, False):
            with self.subTest(advanced=advanced):
                message, _, handle = await run_skip(advanced=advanced)
                handle.assert_awaited_once()
                self.assertEqual(handle.await_args.args[1:], ("poll-1", None))
                message.reply_text.assert_awaited_once()


# --------------------------------------------------------------------------
# Bot callbacks: job control, collective start/selection, written answers
# --------------------------------------------------------------------------

def job_snapshot(status="running", actor_id=25):
    return {"id": 7, "actor_id": actor_id, "target_label": "Group",
            "quiz_title": "Quiz", "total_count": 4, "sent_count": 1,
            "failed_count": 0, "uncertain_count": 0, "status": status,
            "shuffle_questions": False, "shuffle_options": False,
            "is_anonymous": True, "open_period": None, "delay_sec": 0,
            "elapsed_sec": 3}


class JobCallbackTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def run_job(self, data, dispatch=None, query=None):
        query = query or make_query(data=data, user=make_user(25))
        update = make_update(callback_query=query)
        dispatch = dispatch or Dispatch()
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_schedule_publish_job") as schedule:
            await handler("job_callback")(update, make_context())
        return query, dispatch, schedule

    async def test_malformed_callback_data_matrix(self):
        for data in ("job:pause", "job:pause:7:extra", "other:pause:7",
                     ""):
            with self.subTest(data=data):
                query, dispatch, _ = await self.run_job(data)
                query.answer.assert_not_awaited()
                self.assertEqual(dispatch.calls, [])
        query, dispatch, _ = await self.run_job("job:pause:abc")
        query.answer.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])
        # no query / no data at all
        await handler("job_callback")(
            make_update(callback_query=None), make_context())
        query = make_query(data=None)
        await handler("job_callback")(
            make_update(callback_query=query), make_context())
        query.answer.assert_not_awaited()

    async def test_missing_job_and_permission_matrix(self):
        dispatch = Dispatch({"_read_job_snapshot": [None]})
        query, _, _ = await self.run_job("job:pause:7", dispatch)
        query.answer.assert_awaited_once()
        for actor, action in (
            (None, "pause"),
            (dict(ADMIN, user_id=30), "pause"),          # foreign job
            (dict(ADMIN, can_publish=False), "cancel"),  # revoked
            (dict(ADMIN), "delete"),                     # unknown action
            (dict(ADMIN), ""),                           # empty action
        ):
            with self.subTest(actor=bool(actor), action=action):
                dispatch = Dispatch({
                    "_read_job_snapshot": [job_snapshot()],
                    "get_actor_profile": [actor],
                })
                query, _, _ = await self.run_job(f"job:{action}:7", dispatch)
                query.answer.assert_awaited_once()
                self.assertTrue(query.answer.await_args.kwargs["show_alert"])
                query.edit_message_text.assert_not_awaited()

    async def test_action_outcomes_and_card_refresh(self):
        actor = dict(ADMIN)
        cases = [
            # (action, snap_status, transition, worker_active, payload)
            ("pause", "running", (True, "paused"), False, None),
            ("pause", "completed", (False, "completed"), False, None),
            ("cancel", "paused", (True, "cancelled"), False, None),
            ("refresh", "running", None, False, None),
            ("resume", "paused", (True, "running"), True, None),
            ("resume", "paused", (True, "running"), False,
             {"question_ids": [1]}),
            ("resume", "running", (True, "running"), False,
             {"question_ids": [1]}),
        ]
        for action, status, transition, worker_active, payload in cases:
            with self.subTest(action=action, status=status,
                              worker_active=worker_active):
                mapping = {
                    "_read_job_snapshot": [job_snapshot(status),
                                           job_snapshot(status)],
                    "get_actor_profile": [actor],
                }
                if transition is not None:
                    mapping["_transition_publish_job"] = [transition]
                if payload is not None:
                    mapping["_load_publish_job_payload"] = [payload]
                dispatch = Dispatch(mapping)
                if worker_active:
                    index._active_publish_jobs.add(7)
                try:
                    query, dispatch, schedule = await self.run_job(
                        f"job:{action}:7", dispatch)
                finally:
                    index._active_publish_jobs.discard(7)
                query.answer.assert_awaited_once()
                query.edit_message_text.assert_awaited_once()
                if payload is not None and transition[0]:
                    schedule.assert_called_once_with(7, payload)
                else:
                    schedule.assert_not_called()
        # resume of a legacy paused job without payload: alert, no transition
        dispatch = Dispatch({
            "_read_job_snapshot": [job_snapshot("paused"),
                                   job_snapshot("paused")],
            "get_actor_profile": [actor],
            "_load_publish_job_payload": [None],
        })
        query, dispatch, schedule = await self.run_job("job:resume:7", dispatch)
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        self.assertNotIn("_transition_publish_job", dispatch.names())
        schedule.assert_not_called()
        # card edit failure is swallowed; fresh snapshot missing reuses old
        query = make_query(data="job:refresh:7", user=make_user(25))
        query.edit_message_text = AsyncMock(
            side_effect=RuntimeError("not modified"))
        dispatch = Dispatch({
            "_read_job_snapshot": [job_snapshot(), None],
            "get_actor_profile": [actor],
        })
        query, _, _ = await self.run_job("job:refresh:7", dispatch,
                                         query=query)
        query.answer.assert_awaited_once()


def attempt_dict(**overrides):
    attempt = {"attempt_id": 11, "position": 0, "previous_poll_id": None,
               "previous_message_id": None, "user_id": 42,
               "question_timer": 60, "delay_sec": 0, "quiz_title": "Quiz",
               "section_id": 0, "section_title": "Quiz", "resumed": False}
    attempt.update(overrides)
    return attempt


class CollectiveStartCallbackTests(StateIsolation,
                                   unittest.IsolatedAsyncioTestCase):
    async def run_start_cb(self, data=f"cq:start:{TOKEN}", dispatch=None,
                           query=None, bot=None):
        query = query or make_query(data=data)
        dispatch = dispatch or Dispatch()
        context = make_context(bot=bot)
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_send_collective_quiz_question",
                             new=AsyncMock()) as send:
            await handler("collective_quiz_start_callback")(
                make_update(callback_query=query), context)
        return query, dispatch, send, context

    async def test_validation_matrix(self):
        for data in ("cq:start:short", f"cq:start:{'a' * 51}",
                     "cq:start:has space!", "cq:start:"):
            with self.subTest(data=data):
                query, dispatch, send, _ = await self.run_start_cb(data)
                query.answer.assert_awaited_once()
                self.assertEqual(dispatch.calls, [])
                send.assert_not_awaited()
        # group chat / someone else's private chat / no message
        for message in (make_message(chat_type="group", chat_id=-1),
                        make_message(chat_id=999),
                        None):
            with self.subTest(message=bool(message)):
                query = make_query(data=f"cq:start:{TOKEN}")
                query.message = message
                query, dispatch, send, _ = await self.run_start_cb(
                    query=query)
                query.answer.assert_awaited_once()
                self.assertEqual(dispatch.calls, [])
        # unavailable quiz states
        for info in (None, dict(QUIZ_INFO, is_active=False),
                     dict(QUIZ_INFO, participant_selects_topics=True)):
            with self.subTest(info=info):
                dispatch = Dispatch({"_collective_quiz_start_info": [info]})
                query, _, send, _ = await self.run_start_cb(dispatch=dispatch)
                query.answer.assert_awaited_once()
                send.assert_not_awaited()
        # attempt creation refused (e.g. deactivated between checks)
        dispatch = Dispatch({
            "_collective_quiz_start_info": [dict(QUIZ_INFO)],
            "_create_collective_quiz_attempt": [None],
        })
        query, _, send, _ = await self.run_start_cb(dispatch=dispatch)
        query.edit_message_text.assert_awaited_once()
        send.assert_not_awaited()

    async def test_success_and_resume_delivery_matrix(self):
        cases = [
            ("fresh", attempt_dict(), None),
            ("resume_poll", attempt_dict(
                resumed=True, position=2, previous_poll_id="poll-9",
                previous_message_id=321), True),
            ("resume_written", attempt_dict(
                resumed=True, previous_poll_id="cqcb_tok",
                previous_message_id=321), True),
            ("resume_lost_race", attempt_dict(
                resumed=True, previous_poll_id="poll-9",
                previous_message_id=321), False),
            ("no_timer_no_delay", attempt_dict(question_timer=0), None),
        ]
        for name, attempt, cleared in cases:
            with self.subTest(case=name):
                mapping = {
                    "_collective_quiz_start_info": [dict(QUIZ_INFO)],
                    "_create_collective_quiz_attempt": [attempt],
                }
                if cleared is not None:
                    mapping["_clear_collective_current_poll"] = [cleared]
                bot = make_bot()
                query, dispatch, send, _ = await self.run_start_cb(
                    dispatch=Dispatch(mapping), bot=bot)
                if cleared is False:
                    # another resumer owns delivery now
                    send.assert_not_awaited()
                    bot.stop_poll.assert_not_awaited()
                else:
                    send.assert_awaited_once_with(
                        bot, 11, attempt["position"])
                    query.edit_message_text.assert_awaited_once()
                if name == "resume_poll":
                    bot.stop_poll.assert_awaited_once_with(
                        chat_id=42, message_id=321)
                if name == "resume_written":
                    bot.edit_message_reply_markup.assert_awaited_once()
        # closing the previous poll / editing the intro may fail safely
        bot = make_bot()
        bot.stop_poll = AsyncMock(side_effect=RuntimeError("closed"))
        dispatch = Dispatch({
            "_collective_quiz_start_info": [dict(QUIZ_INFO)],
            "_create_collective_quiz_attempt": [attempt_dict(
                resumed=True, previous_poll_id="poll-9",
                previous_message_id=321)],
            "_clear_collective_current_poll": [True],
        })
        query = make_query(data=f"cq:start:{TOKEN}")
        query.edit_message_text = AsyncMock(side_effect=RuntimeError("gone"))
        _, _, send, _ = await self.run_start_cb(
            dispatch=dispatch, query=query, bot=bot)
        send.assert_awaited_once()


def setup_state(**overrides):
    state = {"quiz_id": 4, "section_id": 10, "section_title": "Lec",
             "selected_categories": ["med66"], "categories": ["med66", "med67"],
             "question_timer": 60, "delay_sec": 0.0,
             "participant_configures_timing": True}
    state.update(overrides)
    return state


class CollectiveSelectionCallbackTests(StateIsolation,
                                       unittest.IsolatedAsyncioTestCase):
    async def run_selection(self, data, dispatch=None, query=None, bot=None):
        query = query or make_query(data=data)
        dispatch = dispatch or Dispatch()
        context = make_context(bot=bot)
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_send_collective_quiz_question",
                             new=AsyncMock()) as send:
            await handler("collective_quiz_selection_callback")(
                make_update(callback_query=query), context)
        return query, dispatch, send

    def base_dispatch(self, extra=None, info=None):
        mapping = {"_collective_quiz_start_info": [
            info if info is not None else
            dict(QUIZ_INFO, participant_selects_topics=True)]}
        if extra:
            mapping.update(extra)
        return Dispatch(mapping)

    async def test_validation_matrix(self):
        for data in (f"cq:bogus:{TOKEN}:10", f"cq:start:{TOKEN}",
                     "cq:title:short:10", "other:title:x:10"):
            with self.subTest(data=data):
                query, dispatch, _ = await self.run_selection(data)
                query.answer.assert_awaited_once()
                self.assertEqual(dispatch.calls, [])
        # group chat
        query = make_query(data=f"cq:title:{TOKEN}:10",
                           message=make_message(chat_type="group",
                                                chat_id=-1))
        query, dispatch, _ = await self.run_selection(
            f"cq:title:{TOKEN}:10", query=query)
        query.answer.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])
        # quiz no longer in topics mode / inactive / missing
        for info in (None, dict(QUIZ_INFO),  # selects_topics False
                     dict(QUIZ_INFO, participant_selects_topics=True,
                          is_active=False)):
            with self.subTest(info=info):
                query, _, _ = await self.run_selection(
                    f"cq:title:{TOKEN}:10",
                    dispatch=self.base_dispatch(info=info))
                query.answer.assert_awaited_once()
        # malformed argument shapes per action
        malformed = [
            f"cq:title:{TOKEN}", f"cq:title:{TOKEN}:x",
            f"cq:title:{TOKEN}:10:extra", f"cq:tag:{TOKEN}:10",
            f"cq:tag:{TOKEN}:10:x", f"cq:back:{TOKEN}:extra",
            f"cq:begin:{TOKEN}", f"cq:titles_page:{TOKEN}:x",
            f"cq:tags_page:{TOKEN}:10:x", f"cq:timer:{TOKEN}:10:x",
        ]
        for data in malformed:
            with self.subTest(data=data):
                query, _, _ = await self.run_selection(
                    data, dispatch=self.base_dispatch({
                        "_collective_quiz_sections": [
                            [{"id": 10, "title": "L", "question_count": 1}]],
                        "_collective_quiz_setup_state": [setup_state()],
                        "_toggle_collective_quiz_setup_category":
                            [setup_state()],
                    }))
                query.answer.assert_awaited()
                self.assertTrue(
                    query.answer.await_args.kwargs.get("show_alert"))

    async def test_title_and_paging_actions(self):
        sections = [{"id": 10, "title": "Lec", "question_count": 3}]
        # unknown section
        query, _, _ = await self.run_selection(
            f"cq:title:{TOKEN}:99",
            dispatch=self.base_dispatch(
                {"_collective_quiz_sections": [sections]}))
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        # section with no questions left
        query, _, _ = await self.run_selection(
            f"cq:title:{TOKEN}:10",
            dispatch=self.base_dispatch({
                "_collective_quiz_sections": [sections],
                "_set_collective_quiz_setup_section": [None],
            }))
        query.answer.assert_awaited_once()
        # success: tag menu edited in
        query, _, _ = await self.run_selection(
            f"cq:title:{TOKEN}:10",
            dispatch=self.base_dispatch({
                "_collective_quiz_sections": [sections],
                "_set_collective_quiz_setup_section": [setup_state()],
            }))
        query.edit_message_text.assert_awaited_once()
        # titles paging (page clamped by the keyboard/menu helpers)
        for page in ("0", "5", "-1"):
            with self.subTest(page=page):
                query, _, _ = await self.run_selection(
                    f"cq:titles_page:{TOKEN}:{page}",
                    dispatch=self.base_dispatch(
                        {"_collective_quiz_sections": [sections]}))
                query.edit_message_text.assert_awaited_once()
        # back: setup cleared, title menu restored
        query, dispatch, _ = await self.run_selection(
            f"cq:back:{TOKEN}",
            dispatch=self.base_dispatch({
                "_clear_collective_quiz_setup": [True],
                "_collective_quiz_sections": [sections],
            }))
        self.assertIn("_clear_collective_quiz_setup", dispatch.names())
        query.edit_message_text.assert_awaited_once()

    async def test_tag_timing_and_begin_actions(self):
        # tag toggle success / expired session
        for state in (setup_state(), None):
            with self.subTest(state=bool(state)):
                query, _, _ = await self.run_selection(
                    f"cq:tag:{TOKEN}:10:1",
                    dispatch=self.base_dispatch({
                        "_toggle_collective_quiz_setup_category": [state]}))
                query.answer.assert_awaited_once()
                self.assertEqual(query.edit_message_text.await_count,
                                 1 if state else 0)
        # stale section in state
        query, _, _ = await self.run_selection(
            f"cq:tags_page:{TOKEN}:99:0",
            dispatch=self.base_dispatch(
                {"_collective_quiz_setup_state": [setup_state()]}))
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        # tags paging
        query, _, _ = await self.run_selection(
            f"cq:tags_page:{TOKEN}:10:0",
            dispatch=self.base_dispatch(
                {"_collective_quiz_setup_state": [setup_state()]}))
        query.edit_message_text.assert_awaited_once()
        # timing menu only when participant configures timing
        for configures in (True, False):
            with self.subTest(configures=configures):
                query, _, _ = await self.run_selection(
                    f"cq:timing:{TOKEN}:10",
                    dispatch=self.base_dispatch({
                        "_collective_quiz_setup_state": [setup_state(
                            participant_configures_timing=configures)]}))
                self.assertEqual(query.edit_message_text.await_count,
                                 1 if configures else 0)
        # timer/delay updates
        for action in ("timer", "delay"):
            for updated in (setup_state(), None):
                with self.subTest(action=action, updated=bool(updated)):
                    query, _, _ = await self.run_selection(
                        f"cq:{action}:{TOKEN}:10:2",
                        dispatch=self.base_dispatch({
                            "_collective_quiz_setup_state": [setup_state()],
                            "_update_collective_quiz_setup_timing": [updated],
                        }))
                    query.answer.assert_awaited_once()
        # begin: nothing selected / no questions / success
        query, _, send = await self.run_selection(
            f"cq:begin:{TOKEN}:10",
            dispatch=self.base_dispatch({
                "_collective_quiz_setup_state": [
                    setup_state(selected_categories=[])]}))
        query.answer.assert_awaited_once()
        send.assert_not_awaited()
        query, _, send = await self.run_selection(
            f"cq:begin:{TOKEN}:10",
            dispatch=self.base_dispatch({
                "_collective_quiz_setup_state": [setup_state()],
                "_create_collective_quiz_attempt": [None],
            }))
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()  # back to tag menu
        send.assert_not_awaited()
        bot = make_bot()
        query, _, send = await self.run_selection(
            f"cq:begin:{TOKEN}:10",
            dispatch=self.base_dispatch({
                "_collective_quiz_setup_state": [setup_state()],
                "_create_collective_quiz_attempt": [attempt_dict()],
            }), bot=bot)
        send.assert_awaited_once_with(bot, 11, 0)

    async def test_selection_db_failure_answers_instead_of_raising(self):
        dispatch = Dispatch({
            "_collective_quiz_start_info": [
                dict(QUIZ_INFO, participant_selects_topics=True)],
            "_collective_quiz_sections": [RuntimeError("db down")],
        })
        query, _, _ = await self.run_selection(
            f"cq:title:{TOKEN}:10", dispatch=dispatch)
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])


class WrittenCallbackTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def run_wa(self, data, dispatch=None, query=None):
        query = query or make_query(data=data)
        dispatch = dispatch or Dispatch()
        with patch.object(index, "BOT_TOKEN", "bot-token"), \
                patch.object(index, "run_in_threadpool", new=dispatch):
            await handler("written_answer_callback")(
                make_update(callback_query=query), make_context())
        return query, dispatch

    def wa_data(self, scope="j", primary=7, secondary=8, sig=None):
        with patch.object(index, "BOT_TOKEN", "bot-token"):
            sig = sig or index._written_answer_callback_signature(
                scope, primary, secondary)
        return f"wa:{scope}:{primary}:{secondary}:{sig}"

    async def test_written_answer_validation_matrix(self):
        for data in ("wa:j:7:8", "wa:j:7:8:sig:extra", "xx:j:7:8:0123456789ab",
                     "wa:j:x:8:0123456789ab", "", None):
            with self.subTest(data=data):
                query, dispatch = await self.run_wa(data)
                query.answer.assert_awaited_once()
                self.assertEqual(dispatch.calls, [])
        # forged signature
        query, dispatch = await self.run_wa(self.wa_data(sig="0" * 12))
        query.answer.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])
        # signature for other ids does not transfer
        with patch.object(index, "BOT_TOKEN", "bot-token"):
            other_sig = index._written_answer_callback_signature("j", 9, 8)
        query, _ = await self.run_wa(self.wa_data(sig=other_sig))
        query.answer.assert_awaited_once()
        # valid signature but message missing
        query = make_query(data=self.wa_data())
        query.message = None
        query, dispatch = await self.run_wa(self.wa_data(), query=query)
        query.answer.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])

    async def test_written_answer_scopes(self):
        # publish-job scope
        for answer in ("Model answer", None, RuntimeError("db down")):
            with self.subTest(answer=repr(answer)):
                dispatch = Dispatch(
                    {"_get_publish_job_written_answer": [answer]})
                query, _ = await self.run_wa(self.wa_data("j"), dispatch)
                query.answer.assert_awaited_once()
                if isinstance(answer, str):
                    self.assertEqual(query.answer.await_args.args[0], answer)
        # collective scope: private chat of the same user only
        dispatch = Dispatch({"_get_collective_written_answer": ["Answer"]})
        query, _ = await self.run_wa(self.wa_data("c"), dispatch)
        self.assertEqual(query.answer.await_args.args[0], "Answer")
        for message in (make_message(chat_type="group", chat_id=-1),
                        make_message(chat_id=999)):
            with self.subTest(chat=message.chat.type):
                query = make_query(data=self.wa_data("c"), message=message)
                dispatch = Dispatch(
                    {"_get_collective_written_answer": ["Answer"]})
                query, _ = await self.run_wa(
                    self.wa_data("c"), dispatch, query=query)
                self.assertNotEqual(query.answer.await_args.args[0], "Answer")
        # unknown scope with a valid signature for that scope: unavailable
        query, dispatch = await self.run_wa(self.wa_data("x"))
        query.answer.assert_awaited_once()
        self.assertEqual(dispatch.calls, [])

    async def test_answer_written_callback_bounds(self):
        for answer, via_message in (
            ("", False), ("x" * 200, False), ("x" * 201, True),
            ("x" * 9000, True),
        ):
            with self.subTest(length=len(answer)):
                query = make_query()
                context = make_context()
                await index._answer_written_callback(query, context, answer)
                if via_message:
                    self.assertTrue(
                        context.bot.send_message.await_count >= 1)
                    chunks = [c.kwargs["text"] for c in
                              context.bot.send_message.await_args_list]
                    self.assertEqual("".join(chunks), answer)
                    self.assertTrue(all(len(c) <= 4000 for c in chunks))
                else:
                    context.bot.send_message.assert_not_awaited()
                    self.assertTrue(
                        query.answer.await_args.kwargs["show_alert"])
        # private send failure is swallowed after the alert
        query = make_query()
        context = make_context()
        context.bot.send_message = AsyncMock(
            side_effect=RuntimeError("blocked"))
        await index._answer_written_callback(query, context, "x" * 300)
        query.answer.assert_awaited_once()

    async def run_wq(self, data, dispatch=None, query=None):
        query = query or make_query(data=data)
        dispatch = dispatch or Dispatch()
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_handle_collective_quiz_poll",
                             new=AsyncMock(return_value=True)) as handle:
            await handler("written_question_callback")(
                make_update(callback_query=query), make_context())
        return query, dispatch, handle

    async def test_written_question_validation_matrix(self):
        token = "t" * 24
        for data in ("wq:b:short:solved", f"wq:x:{token}:solved",
                     f"wq:b:{token}:maybe", f"wq:b:{token}",
                     "wq:", "", None):
            with self.subTest(data=data):
                query, dispatch, handle = await self.run_wq(data)
                query.answer.assert_awaited_once()
                self.assertEqual(dispatch.calls, [])
                handle.assert_not_awaited()

    async def test_written_question_publish_scope(self):
        token = "t" * 24
        record = {"question_id": 8, "question": "Essay",
                  "options": ["Yes", "No"], "chat_id": "42",
                  "message_id": 99, "thread_id": None}
        for action, selected in (("solved", 0), ("unsolved", 1)):
            with self.subTest(action=action):
                dispatch = Dispatch({
                    "_load_publish_written_callback": [record],
                    "_record_publish_job_poll_answer": [True],
                })
                query, dispatch, _ = await self.run_wq(
                    f"wq:b:{token}:{action}", dispatch)
                record_call = dispatch.calls[1]
                self.assertEqual(record_call[1][0], f"wqcb_{token}")
                self.assertEqual(record_call[1][2], [selected])
                query.answer.assert_awaited_once()
        # record missing / mismatched chat, message or thread / not recorded
        variants = [
            None,
            dict(record, chat_id="-100"),
            dict(record, message_id=100),
            dict(record, thread_id=7),
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                dispatch = Dispatch(
                    {"_load_publish_written_callback": [variant]})
                query, dispatch, _ = await self.run_wq(
                    f"wq:b:{token}:solved", dispatch)
                query.answer.assert_awaited_once()
                self.assertEqual(len(dispatch.calls), 1)
        dispatch = Dispatch({
            "_load_publish_written_callback": [record],
            "_record_publish_job_poll_answer": [False],
        })
        query, _, _ = await self.run_wq(f"wq:b:{token}:solved", dispatch)
        query.answer.assert_awaited_once()

    async def test_written_question_collective_scope(self):
        token = "t" * 24
        record = {"attempt_id": 11, "position": 0, "user_id": 42,
                  "message_id": 99, "question": "Essay",
                  "options": ["Yes", "No"], "answer": "A"}
        for action, selected in (("solved", 0), ("unsolved", 1)):
            with self.subTest(action=action):
                dispatch = Dispatch(
                    {"_load_collective_written_callback": [record]})
                query, _, handle = await self.run_wq(
                    f"wq:c:{token}:{action}", dispatch)
                handle.assert_awaited_once()
                self.assertEqual(handle.await_args.args[1], f"cqcb_{token}")
                self.assertEqual(handle.await_args.args[2], selected)
                self.assertIs(handle.await_args.kwargs["callback_query"],
                              query)
        variants = [
            (None, None),
            (dict(record, user_id=43), None),
            (dict(record, message_id=100), None),
            (record, make_message(chat_type="group", chat_id=-1)),
            (record, make_message(chat_id=999)),
        ]
        for variant, message in variants:
            with self.subTest(variant=bool(variant),
                              chat=getattr(message, "chat_id", None)):
                query = make_query(data=f"wq:c:{token}:solved",
                                   message=message or make_message())
                dispatch = Dispatch(
                    {"_load_collective_written_callback": [variant]})
                query, _, handle = await self.run_wq(
                    f"wq:c:{token}:solved", dispatch, query=query)
                query.answer.assert_awaited_once()
                handle.assert_not_awaited()


# --------------------------------------------------------------------------
# Publish worker execution: pause / cancel / final-status matrix
# --------------------------------------------------------------------------

from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut


def publish_row(qid=8, q_type="mcq", question="Q?", options=("A", "B"),
                correct=0, explanation="", category="", written_answer=""):
    opts = list(options) + ["-"] * (4 - len(options))
    return (qid, question, opts[0], opts[1], opts[2], opts[3], None,
            correct, explanation, q_type, category, written_answer)


class PublishExecuteTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def run_execute(self, rows, control_states=("running",) * 30,
                          bot=None, q_ids=None, **kwargs):
        bot = bot or make_bot()
        bot_app = MagicMock()
        bot_app.bot = bot
        bot_app.__aenter__ = AsyncMock(return_value=bot_app)
        bot_app.__aexit__ = AsyncMock(return_value=False)
        q_ids = q_ids if q_ids is not None else [r[0] for r in rows]
        dispatch = Dispatch({
            "_load_publish_job_rows": [{r[0]: r for r in rows}],
            "_poll_publish_job_control": [
                {"status": s, "claimed": True} for s in control_states],
            "_persist_publish_progress": [None] * 30,
            "_finalize_publish_job": [None],
            "_update_job_status_only": [True] * 5,
            "_register_publish_job_poll": [None] * 30,
            "write_audit_log": [None],
        })
        defaults = dict(
            job_id=7, q_ids=q_ids, target_chat=42, target_label="Private",
            topic_id=None, delay_sec=0, shuffle_options=False,
            shuffle_questions=False, is_anonymous=True, open_period=None,
            quiz_title="", actor=dict(ADMIN),
        )
        defaults.update(kwargs)
        with patch.object(index, "build_bot_app", return_value=bot_app), \
                patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index.asyncio, "sleep", new=AsyncMock()):
            await index._execute_publish_job(**defaults)
        finalize = [c for c in dispatch.calls
                    if c[0] == "_finalize_publish_job"]
        return bot, dispatch, finalize[0][1] if finalize else None

    async def test_claim_refused_skips_everything(self):
        dispatch = Dispatch({"_load_publish_job_rows": [None]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "build_bot_app") as build:
            await index._execute_publish_job(
                7, [8], 42, "Private", None, 0, False, False, True, None,
                "", dict(ADMIN))
        build.assert_not_called()

    async def test_final_status_matrix(self):
        ok = SimpleNamespace(poll=SimpleNamespace(id="p"), message_id=1)
        cases = [
            ("all_sent", [None, None], "completed", 2, 0, 0),
            ("some_failed", [None, BadRequest("no")], "partial_failed",
             1, 1, 0),
            ("all_failed", [BadRequest("no"), BadRequest("no")], "failed",
             0, 2, 0),
            ("some_uncertain", [None, TimedOut("?")], "partial_uncertain",
             1, 0, 1),
            ("all_uncertain", [NetworkError("?"), TimedOut("?")],
             "uncertain", 0, 0, 2),
            ("failed_and_uncertain", [BadRequest("no"), TimedOut("?")],
             "partial_failed", 0, 1, 1),
        ]
        for name, effects, status, sent, failed, uncertain in cases:
            with self.subTest(case=name):
                bot = make_bot()
                bot.send_poll = AsyncMock(side_effect=[
                    e if isinstance(e, Exception) else ok for e in effects])
                rows = [publish_row(8), publish_row(9)]
                _, _, finalize = await self.run_execute(rows, bot=bot)
                self.assertEqual(finalize[1], status)
                self.assertEqual(finalize[2], sent)
                self.assertEqual(finalize[3], failed)
                self.assertEqual(len(finalize[5]), uncertain)

    async def test_retry_after_retries_then_succeeds_or_fails(self):
        ok = SimpleNamespace(poll=SimpleNamespace(id="p"), message_id=1)
        bot = make_bot()
        bot.send_poll = AsyncMock(side_effect=[
            RetryAfter(0), RetryAfter(0), ok])
        _, _, finalize = await self.run_execute([publish_row(8)], bot=bot)
        self.assertEqual(finalize[1], "completed")
        self.assertEqual(bot.send_poll.await_count, 3)
        bot = make_bot()
        bot.send_poll = AsyncMock(side_effect=RetryAfter(0))
        _, _, finalize = await self.run_execute([publish_row(8)], bot=bot)
        self.assertEqual(finalize[1], "failed")
        self.assertEqual(bot.send_poll.await_count, 4)  # bounded attempts

    async def test_invalid_rows_fail_without_sending(self):
        rows = [
            publish_row(1, options=("A",)),
            publish_row(2, question="Q" * 301),
            publish_row(3, options=("A" * 101, "B")),
            publish_row(4, correct=9),
            publish_row(5, explanation="E" * 201),
            publish_row(6),
        ]
        bot, _, finalize = await self.run_execute(rows)
        self.assertEqual(bot.send_poll.await_count, 1)
        self.assertEqual(finalize[1], "partial_failed")
        self.assertEqual(finalize[4], [1, 2, 3, 4, 5])

    async def test_pause_then_resume_and_cancel_paths(self):
        # paused at start, resumed by the control poll: question still sent
        bot, dispatch, finalize = await self.run_execute(
            [publish_row(8)],
            control_states=("paused", "running") + ("running",) * 10)
        self.assertEqual(bot.send_poll.await_count, 1)
        self.assertEqual(finalize[1], "completed")
        self.assertIn("_update_job_status_only", dispatch.names())
        # cancelled before anything: nothing sent, final status cancelled
        bot, _, finalize = await self.run_execute(
            [publish_row(8), publish_row(9)],
            control_states=("cancelled",) * 5)
        bot.send_poll.assert_not_awaited()
        self.assertEqual(finalize[1], "cancelled")
        # cancelled between questions: first sent, rest skipped
        bot, _, finalize = await self.run_execute(
            [publish_row(8), publish_row(9), publish_row(10)],
            control_states=("running", "running", "running",
                            "cancelled") + ("cancelled",) * 5)
        self.assertEqual(bot.send_poll.await_count, 1)
        self.assertEqual(finalize[1], "cancelled")
        self.assertEqual(finalize[2], 1)
        # lost claim (another worker) reads as cancellation
        bot = make_bot()
        bot_app = MagicMock()
        bot_app.bot = bot
        bot_app.__aenter__ = AsyncMock(return_value=bot_app)
        bot_app.__aexit__ = AsyncMock(return_value=False)
        dispatch = Dispatch({
            "_load_publish_job_rows": [{8: publish_row(8)}],
            "_poll_publish_job_control": [
                {"status": "running", "claimed": False}],
            "_finalize_publish_job": [None],
            "write_audit_log": [None],
        })
        with patch.object(index, "build_bot_app", return_value=bot_app), \
                patch.object(index, "run_in_threadpool", new=dispatch):
            await index._execute_publish_job(
                7, [8], 42, "Private", None, 0, False, False, True, None,
                "", dict(ADMIN))
        bot.send_poll.assert_not_awaited()

    async def test_open_period_delay_and_anonymity_bounds(self):
        for open_period in (None, 4, 5, 600, 601):
            with self.subTest(open_period=open_period):
                bot, _, _ = await self.run_execute(
                    [publish_row(8)], open_period=open_period)
                kwargs = bot.send_poll.await_args.kwargs
                if open_period in (5, 600):
                    self.assertEqual(kwargs["open_period"], open_period)
                else:
                    self.assertNotIn("open_period", kwargs)
        for delay in (-5, float("inf"), float("nan"), 100):
            with self.subTest(delay=delay):
                bot, _, finalize = await self.run_execute(
                    [publish_row(8)], delay_sec=delay)
                self.assertEqual(finalize[1], "completed")
                card_text = bot.send_message.await_args_list[0].kwargs["text"]
                expected = "60.0s" if delay == 100 else "0s"
                self.assertIn(expected, card_text)
        anonymity = [
            # (target, topic, is_anonymous, track, expected)
            (42, None, False, False, False),
            (42, None, True, False, True),
            (42, None, True, True, False),       # tracking forces named
            ("@channel", None, False, False, True),
            ("-100123", None, False, False, True),   # channel-like
            ("-100123", 9, False, False, False),     # topic => group
            ("-555", None, False, False, False),
        ]
        for target, topic, anon, track, expected in anonymity:
            with self.subTest(target=target, topic=topic, track=track):
                bot, _, _ = await self.run_execute(
                    [publish_row(8)], target_chat=target, topic_id=topic,
                    is_anonymous=anon, track_responses=track)
                self.assertEqual(
                    bot.send_poll.await_args.kwargs["is_anonymous"], expected)

    async def test_shuffle_options_tracks_correct_and_resume_counts(self):
        bot, _, finalize = await self.run_execute(
            [publish_row(8, options=("a", "b", "c"), correct=0)],
            shuffle_options=True)
        # random shuffle: correct option text must stay the marked answer
        kwargs = bot.send_poll.await_args.kwargs
        self.assertEqual(kwargs["options"][kwargs["correct_option_id"]], "a")
        # resume state: prior sent/failed counts carry into the final tally
        bot, _, finalize = await self.run_execute(
            [publish_row(9)],
            _resume_state={"sent_ids": [8], "failed_ids": [7],
                           "uncertain_ids": [], "sent_count": 1,
                           "failed_count": 1, "total_count": 3})
        self.assertEqual(finalize[2], 2)
        self.assertEqual(finalize[3], 1)
        self.assertEqual(finalize[1], "partial_failed")
        self.assertEqual(finalize[6], [8, 9])


# --------------------------------------------------------------------------
# Poll answers, poll updates, bot error handler
# --------------------------------------------------------------------------

class PollAnswerTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    async def run_poll_answer(self, poll_id="poll-1", option_ids=(1,),
                              is_publish=False, user=None):
        answer = SimpleNamespace(poll_id=poll_id, user=user or make_user(),
                                 option_ids=list(option_ids))
        dispatch = Dispatch(
            {"_record_publish_job_poll_answer": [is_publish]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_handle_collective_quiz_poll",
                             new=AsyncMock(return_value=True)) as handle:
            await handler("collective_quiz_poll_answer")(
                make_update(poll_answer=answer), make_context())
        return dispatch, handle

    async def test_poll_answer_routing_matrix(self):
        # publish poll (tracked or not): collective handler untouched
        dispatch, handle = await self.run_poll_answer(is_publish=True)
        handle.assert_not_awaited()
        # collective answer: correct or wrong both advance with the choice
        for selected in (0, 1, 3):
            with self.subTest(selected=selected):
                dispatch, handle = await self.run_poll_answer(
                    option_ids=(selected,))
                handle.assert_awaited_once()
                self.assertEqual(handle.await_args.args[1:], ("poll-1",
                                                               selected))
        # multiple option ids: first one counts
        dispatch, handle = await self.run_poll_answer(option_ids=(2, 0))
        self.assertEqual(handle.await_args.args[2], 2)
        # withdrawn vote: recorded for publish tracking, never advances
        # a collective attempt (and never counts as a skip)
        for is_publish in (True, False):
            with self.subTest(withdrawn=True, is_publish=is_publish):
                dispatch, handle = await self.run_poll_answer(
                    option_ids=(), is_publish=is_publish)
                handle.assert_not_awaited()
                self.assertEqual(dispatch.calls[0][1][2], [])
        # unknown poll: publish check misses, collective advance finds
        # nothing (handle returns False) and nothing raises
        answer = SimpleNamespace(poll_id="nope", user=make_user(),
                                 option_ids=[0])
        dispatch = Dispatch({"_record_publish_job_poll_answer": [False]})
        with patch.object(index, "run_in_threadpool", new=dispatch), \
                patch.object(index, "_handle_collective_quiz_poll",
                             new=AsyncMock(return_value=False)):
            await handler("collective_quiz_poll_answer")(
                make_update(poll_answer=answer), make_context())
        # duplicate answer delivery: second advance is a no-op in the DB
        # layer; at handler level both deliveries route identically
        for _ in range(2):
            dispatch, handle = await self.run_poll_answer()
            handle.assert_awaited_once()
        # missing answer / anonymous user: ignored
        for answer in (None, SimpleNamespace(poll_id="p", user=None,
                                             option_ids=[0])):
            dispatch = Dispatch()
            with patch.object(index, "run_in_threadpool", new=dispatch):
                await handler("collective_quiz_poll_answer")(
                    make_update(poll_answer=answer), make_context())
            self.assertEqual(dispatch.calls, [])

    async def test_poll_closed_update_matrix(self):
        for poll, expected in (
            (SimpleNamespace(id="poll-1", is_closed=True), True),
            (SimpleNamespace(id="poll-1", is_closed=False), False),
            (None, False),
        ):
            with self.subTest(poll=bool(poll),
                              closed=getattr(poll, "is_closed", None)):
                with patch.object(index, "_handle_collective_quiz_poll",
                                  new=AsyncMock()) as handle:
                    await handler("collective_quiz_poll_update")(
                        make_update(poll=poll), make_context())
                self.assertEqual(handle.await_count, 1 if expected else 0)
                if expected:
                    self.assertEqual(handle.await_args.args[1:],
                                     ("poll-1", None))


class BotErrorHandlerTests(StateIsolation, unittest.IsolatedAsyncioTestCase):
    def real_update(self, with_message=False, with_callback=False):
        from telegram import CallbackQuery, Chat, Message, Update, User
        user = User(id=42, first_name="A", is_bot=False)
        message = Message(
            message_id=1, date=datetime.now(timezone.utc),
            chat=Chat(id=42, type="private"), from_user=user)
        if with_callback:
            query = CallbackQuery(id="1", from_user=user,
                                  chat_instance="x", message=message,
                                  data="job:pause:7")
            return Update(update_id=1, callback_query=query)
        if with_message:
            return Update(update_id=1, message=message)
        return Update(update_id=1)

    async def test_error_handler_reply_matrix(self):
        error_handler = bot_handlers()["_error_handler"]
        # callback query: alert answer
        update = self.real_update(with_callback=True)
        fake_query = SimpleNamespace(answer=AsyncMock())
        with patch.object(type(update), "callback_query",
                          new_callable=PropertyMock,
                          return_value=fake_query):
            await error_handler(
                update, SimpleNamespace(error=RuntimeError("boom")))
        fake_query.answer.assert_awaited_once()
        self.assertTrue(fake_query.answer.await_args.kwargs["show_alert"])
        # plain message: text reply mentioning /start
        update = self.real_update(with_message=True)
        fake_message = SimpleNamespace(reply_text=AsyncMock())
        with patch.object(type(update), "effective_message",
                          new_callable=PropertyMock,
                          return_value=fake_message):
            await error_handler(
                update, SimpleNamespace(error=RuntimeError("boom")))
        fake_message.reply_text.assert_awaited_once()
        self.assertIn("/start", fake_message.reply_text.await_args.args[0])
        # neither callback nor message: logs only, no crash
        await error_handler(self.real_update(),
                            SimpleNamespace(error=RuntimeError("boom")))
        # non-Update objects (PTB can pass None on polling errors)
        for update in (None, "garbage", 42):
            with self.subTest(update=repr(update)):
                await error_handler(
                    update, SimpleNamespace(error=RuntimeError("boom")))
        # the fallback reply itself failing is swallowed
        update = self.real_update(with_message=True)
        fake_message = SimpleNamespace(
            reply_text=AsyncMock(side_effect=RuntimeError("blocked")))
        with patch.object(type(update), "effective_message",
                          new_callable=PropertyMock,
                          return_value=fake_message):
            await error_handler(
                update, SimpleNamespace(error=RuntimeError("boom")))
        fake_message.reply_text.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
