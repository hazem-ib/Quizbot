"""Online exams (الاختبارات الإلكترونية) backend tests.

Offline, same patching style as the other suites: PooledConn is a
scriptable fake, auth is either real signed initData against the fake
DB or a patched verify_user/verify_actor, and HTTP checks use
TestClient without entering its lifespan.

Permission model pinned here (Hazem's correction): a student never
reaches management APIs or their data (403 everywhere); an admin
without can_manage_online_exams is likewise barred from exam
management/results but may sit published exams like a student.
"""

import hashlib
import hmac
import json
import os
import pathlib
import shutil
import subprocess
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from fastapi import HTTPException
from fastapi.testclient import TestClient

import api.index as index
from api.index import (
    ExamAnswerItem,
    ExamSubmitReq,
    OnlineExamSaveReq,
    OnlineExamStatusReq,
    _build_exam_snapshot,
    _exam_categories,
    _exam_sections,
    _filter_exam_rows_by_category,
    list_online_exam_sections,
    _online_exams_webapp_url,
    answer_exam_attempt,
    app,
    create_online_exam,
    delete_online_exam,
    get_me,
    get_online_exam_attempt,
    list_online_exam_attempts,
    list_online_exams,
    set_online_exam_status,
    start_online_exam_attempt,
    submit_exam_attempt,
    update_online_exam,
    verify_actor,
    verify_user,
)

BOT_TOKEN = "123456:test-bot-token"
NOW = 1_700_000_000
OWNER_ID = 100
MANAGER_ID = 200
ADMIN_ID = 42
STUDENT_ID = 555
BASE_DT = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def make_user(role="student", user_id=STUDENT_ID, **perms):
    user = {
        "user_id": user_id,
        "name": "مستخدم تجريبي",
        "role": role,
        "role_label": {"owner": "المالك", "admin": "مشرف"}.get(role, "زائر"),
        "tag": {"owner": "المالك", "admin": "مشرف"}.get(role, "زائر"),
        "can_create_bank": False,
        "can_edit_others_banks": False,
        "can_delete": False,
        "can_publish": False,
        "can_manage_admins": False,
        "can_view_diagnostics": False,
        "can_manage_destinations": False,
        "can_manage_collective_quizzes": False,
        "can_manage_online_exams": False,
    }
    user.update(perms)
    return user


OWNER = make_user("owner", OWNER_ID, can_manage_collective_quizzes=True,
                  can_manage_online_exams=True)
# Collective permission alone must NOT grant online-exam management.
MANAGER = make_user("admin", MANAGER_ID, can_manage_online_exams=True)
ADMIN_NO_PERM = make_user("admin", ADMIN_ID, can_create_bank=True,
                          can_publish=True, can_manage_collective_quizzes=True)
STUDENT = make_user()


class FakeState:
    def __init__(self, fetchone=(), fetchall=()):
        self.fetchone_queue = list(fetchone)
        self.fetchall_queue = list(fetchall)
        self.queries = []
        self.commits = 0

    def sql(self):
        return [q for q, _ in self.queries]


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.state.queries.append((query, params))

    def fetchone(self):
        return self.state.fetchone_queue.pop(0) if self.state.fetchone_queue else None

    def fetchall(self):
        return self.state.fetchall_queue.pop(0) if self.state.fetchall_queue else []


class FakeConnection:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self.state)

    def commit(self):
        self.state.commits += 1

    def rollback(self):
        pass


def pooled(state):
    return lambda *args, **kwargs: FakeConnection(state)


def exam_row(**over):
    row = [
        7, "امتحان تجريبي", "وصف", [4], 0, 30, False, False,
        "after_submit", True, 50.0, 0, None, None, "published",
        OWNER_ID, BASE_DT, BASE_DT, True, [], 0, 3, 0, None, 3,
    ]
    keys = [
        "id", "title", "description", "bank_ids", "question_count",
        "duration_minutes", "shuffle_questions", "shuffle_options",
        "explanation_mode", "show_result", "pass_percent", "max_attempts",
        "opens_at", "closes_at", "status", "created_by", "created_at",
        "updated_at", "allow_section_selection", "excluded_categories",
        "question_seconds", "attempts_count",
        "attempts_used", "active_attempt_id",
        "available_question_count",
    ]
    for key, value in over.items():
        row[keys.index(key)] = value
    return tuple(row)


def snapshot_questions():
    return [
        {"id": 11, "bank_id": 4, "type": "mcq", "text": "Q1?",
         "options": ["A", "B", "C"], "correct_index": 1,
         "explanation": "because B", "category": "cat", "written_answer": ""},
        {"id": 12, "bank_id": 4, "type": "mcq", "text": "Q2?",
         "options": ["X", "Y"], "correct_index": 0,
         "explanation": "because X", "category": "", "written_answer": ""},
        {"id": 13, "bank_id": 4, "type": "written", "text": "Essay?",
         "options": [], "correct_index": None,
         "explanation": "essay note", "category": "",
         "written_answer": "model answer"},
    ]


def attempt_row(**over):
    row = [
        99, 7, STUDENT_ID, "طالب تجريبي", snapshot_questions(), {},
        None, None, None, None, BASE_DT, None,
        BASE_DT + timedelta(minutes=30),
        "امتحان تجريبي", "after_submit", True, 50.0, 30, "published",
    ]
    keys = [
        "id", "exam_id", "user_id", "user_name", "snapshot", "answers",
        "score", "total_mcq", "percent", "passed", "started_at",
        "submitted_at", "expires_at", "exam_title", "explanation_mode",
        "show_result", "pass_percent", "duration_minutes", "exam_status",
    ]
    for key, value in over.items():
        row[keys.index(key)] = value
    return tuple(row)


def question_rows():
    return [
        (11, 4, "Q1?", "A", "B", "C", "-", None, 1, "because B", "mcq", "cat", ""),
        (12, 4, "Q2?", "X", "Y", "-", "-", None, 0, "because X", "mcq", "", ""),
        (13, 4, "Essay?", "-", "-", "-", "-", None, 0, "essay note",
         "written", "", "model answer"),
        (14, 4, "Broken MCQ", "only", "-", "-", "-", None, 0, "", "mcq", "", ""),
    ]


def sign_init_data(user_id, first_name="زائر"):
    fields = {
        "auth_date": str(NOW),
        "user": json.dumps(
            {"id": user_id, "first_name": first_name},
            separators=(",", ":"), ensure_ascii=False,
        ),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class Base(unittest.TestCase):
    def setUp(self):
        index._actor_cache.clear()

    def tearDown(self):
        index._actor_cache.clear()

    def patched(self, **patches):
        stack = ExitStack()
        for target, kwargs in patches.items():
            stack.enter_context(patch(f"api.index.{target}", **kwargs))
        return stack

    def assert_http(self, status, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.status_code, status)
        return raised.exception

    def run_as(self, user, state, fn, *args, now=BASE_DT, **kwargs):
        with self.patched(
            verify_user={"return_value": dict(user)},
            PooledConn={"new": pooled(state)},
            write_audit_log={"new": lambda *a, **k: None},
            _exam_now={"new": lambda: now},
        ):
            return fn(*args, **kwargs)


# ---------------------------------------------------------------------------
# verify_user / /api/me / cache hygiene
# ---------------------------------------------------------------------------

class VerifyUserTests(Base):
    def run_verify(self, fn, user_id, state):
        with self.patched(
            BOT_TOKEN={"new": BOT_TOKEN},
            OWNER_ID={"new": str(OWNER_ID)},
            PooledConn={"new": pooled(state)},
            _wait_for_db_init={"new": lambda *a, **k: None},
        ), patch("api.index.time.time", return_value=NOW):
            return fn(sign_init_data(user_id))

    def test_student_me_and_cache_not_polluted(self):
        state = FakeState(fetchone=[(str(OWNER_ID),), None])
        me = self.run_verify(get_me, STUDENT_ID, state)
        self.assertEqual(me["role"], "student")
        self.assertEqual(me["role_label"], "زائر")
        self.assertEqual(me["tag"], "زائر")
        self.assertEqual(me["user_id"], STUDENT_ID)
        for key, value in me.items():
            if key.startswith("can_"):
                self.assertIs(value, False, key)
        # Student must not land in the admin cache...
        self.assertNotIn(STUDENT_ID, index._actor_cache)
        # ...so verify_actor still rejects the same signed user.
        state2 = FakeState(fetchone=[(str(OWNER_ID),), None])
        with self.assertRaises(HTTPException) as raised:
            self.run_verify(verify_actor, STUDENT_ID, state2)
        self.assertEqual(raised.exception.status_code, 403)

    def test_admin_and_owner_me_unchanged(self):
        admin_row = (ADMIN_ID, "مشرف مسجل", "مشرف", True, False, False,
                     True, False, False, False, True)
        state = FakeState(fetchone=[(str(OWNER_ID),), admin_row])
        me = self.run_verify(verify_user, ADMIN_ID, state)
        self.assertEqual(me["role"], "admin")
        self.assertTrue(me["can_manage_collective_quizzes"])
        self.assertIn(ADMIN_ID, index._actor_cache)

        index._actor_cache.clear()
        state = FakeState(fetchone=[(str(OWNER_ID),)])
        me = self.run_verify(verify_user, OWNER_ID, state)
        self.assertEqual(me["role"], "owner")
        self.assertTrue(all(v for k, v in me.items() if k.startswith("can_")))

    def test_bad_signature_student_rejected(self):
        state = FakeState()
        with self.patched(
            BOT_TOKEN={"new": BOT_TOKEN},
            PooledConn={"new": pooled(state)},
            _wait_for_db_init={"new": lambda *a, **k: None},
        ), patch("api.index.time.time", return_value=NOW):
            with self.assertRaises(HTTPException) as raised:
                verify_user(sign_init_data(STUDENT_ID).replace(
                    str(STUDENT_ID), "999"))
        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(state.queries, [])


# ---------------------------------------------------------------------------
# Student / limited-admin access to management APIs (HTTP level)
# ---------------------------------------------------------------------------

class ManagementAccessHttpTests(Base):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app, raise_server_exceptions=False)

    def student_client_call(self, method, path, **kwargs):
        # Every auth check consumes config-owner + admins lookups and
        # finds no admin row for the student.
        state = FakeState(fetchone=[(str(OWNER_ID),), None] * 30)
        headers = {"x-telegram-init-data": sign_init_data(STUDENT_ID)}
        with self.patched(
            BOT_TOKEN={"new": BOT_TOKEN},
            OWNER_ID={"new": str(OWNER_ID)},
            PooledConn={"new": pooled(state)},
            _wait_for_db_init={"new": lambda *a, **k: None},
            write_audit_log={"new": lambda *a, **k: None},
        ), patch("api.index.time.time", return_value=NOW):
            return getattr(self.client, method)(path, headers=headers, **kwargs)

    def test_student_403_from_all_management_apis_without_data(self):
        exam_body = {"title": "x", "status": "published"}
        calls = [
            ("get", "/api/banks", {}),
            ("post", "/api/banks", {"json": {"name": "b"}}),
            ("get", "/api/admins", {}),
            ("get", "/api/collective_quizzes", {}),
            ("get", "/api/communities", {}),
            ("get", "/api/templates", {}),
            ("get", "/api/logs", {}),
            ("get", "/api/publish_jobs", {}),
            ("get", "/api/system/diagnostics", {}),
            ("get", "/api/banks/4/questions", {}),
            ("post", "/api/exams", {"json": exam_body}),
            ("put", "/api/exams/7", {"json": exam_body}),
            ("delete", "/api/exams/7", {}),
            ("patch", "/api/exams/7/status", {"json": {"status": "closed"}}),
            ("get", "/api/exams/7/attempts", {}),
            ("get", "/api/exam_attempts/99", {}),
        ]
        for method, path, kwargs in calls:
            with self.subTest(method=method, path=path):
                response = self.student_client_call(method, path, **kwargs)
                self.assertEqual(response.status_code, 403, response.text)
                body = response.json()
                self.assertEqual(set(body), {"detail"})
                self.assertNotIn("امتحان تجريبي", response.text)

    def test_student_me_http(self):
        response = self.student_client_call("get", "/api/me")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["role"], "student")


class ExamListVisibilityTests(Base):
    def test_student_list_published_only_no_manager_fields(self):
        state = FakeState(fetchall=[[exam_row()]])
        exams = self.run_as(STUDENT, state, list_online_exams, "init")
        self.assertIn("WHERE e.status IN ('published', 'closed')", state.sql()[0])
        self.assertEqual(len(exams), 1)
        exam = exams[0]
        self.assertTrue(exam["can_start"])
        self.assertIsNone(exam["reason"])
        self.assertEqual(exam["attempts_used"], 0)
        for hidden in ("attempts_count", "bank_ids", "created_by"):
            self.assertNotIn(hidden, exam)
        dumped = json.dumps(exams, ensure_ascii=False)
        for leaked in ("correct", '"explanation":', "written_answer", "because"):
            self.assertNotIn(leaked, dumped)

    def test_admin_without_perm_gets_student_view(self):
        state = FakeState(fetchall=[[exam_row()]])
        exams = self.run_as(ADMIN_NO_PERM, state, list_online_exams, "init")
        self.assertIn("WHERE e.status IN ('published', 'closed')", state.sql()[0])
        self.assertNotIn("attempts_count", exams[0])

    def test_manager_list_sees_all_with_attempts_count(self):
        rows = [exam_row(status="draft"), exam_row(id=8, status="closed")]
        state = FakeState(fetchall=[rows])
        exams = self.run_as(MANAGER, state, list_online_exams, "init")
        self.assertNotIn("WHERE e.status", state.sql()[0])
        self.assertEqual([e["status"] for e in exams], ["draft", "closed"])
        self.assertEqual(exams[0]["attempts_count"], 3)
        self.assertEqual(exams[0]["bank_ids"], [4])
        self.assertFalse(exams[0]["can_start"])
        self.assertEqual(exams[0]["reason_code"], "not_published")
        self.assertEqual(exams[1]["reason_code"], "closed")

    def test_student_can_start_reasons(self):
        # Published exams are always available: legacy schedule and
        # attempt-cap values in stored rows no longer block anyone.
        for label, row in [
            ("future opens", exam_row(opens_at=BASE_DT + timedelta(hours=1))),
            ("past closes", exam_row(closes_at=BASE_DT - timedelta(hours=1))),
            ("attempt cap hit", exam_row(max_attempts=2, attempts_used=2)),
        ]:
            with self.subTest(label):
                state = FakeState(fetchall=[[row]])
                exam = self.run_as(STUDENT, state, list_online_exams, "init")[0]
                self.assertTrue(exam["can_start"])
                self.assertEqual(exam["max_attempts"], 0)
                self.assertIsNone(exam["opens_at"])
                self.assertIsNone(exam["closes_at"])
        state = FakeState(fetchall=[[
            exam_row(max_attempts=1, attempts_used=1, active_attempt_id=99)]])
        exam = self.run_as(STUDENT, state, list_online_exams, "init")[0]
        self.assertTrue(exam["can_start"])
        self.assertEqual(exam["active_attempt_id"], 99)


# -+
# Exam CRUD + validation + manager permission
# ---------------------------------------------------------------------------

class ExamCrudTests(Base):
    def req(self, **over):
        data = {"title": "امتحان جديد", "bank_ids": [4], "status": "published"}
        data.update(over)
        return OnlineExamSaveReq(**data)

    def test_create_update_delete_status(self):
        state = FakeState(fetchone=[(7,), exam_row()], fetchall=[[(4,)]])
        created = self.run_as(MANAGER, state, create_online_exam, self.req(), "init")
        self.assertEqual(created["id"], 7)
        self.assertEqual(created["exam"]["id"], 7)
        self.assertEqual(created["attempts_count"], 3)
        self.assertTrue(any("INSERT INTO online_exams" in q for q in state.sql()))

        state = FakeState(
            fetchone=[(7,), exam_row(title="معدّل")], fetchall=[[(4,)]])
        updated = self.run_as(
            OWNER, state, update_online_exam, 7, self.req(title="معدّل"), "init")
        self.assertEqual(updated["title"], "معدّل")
        self.assertTrue(any("UPDATE online_exams" in q for q in state.sql()))

        state = FakeState(fetchone=[("امتحان تجريبي",)])
        deleted = self.run_as(MANAGER, state, delete_online_exam, 7, "init")
        self.assertEqual(deleted, {"status": "ok", "id": 7, "deleted": True})

        state = FakeState(fetchone=[(7,), exam_row(status="closed")])
        changed = self.run_as(
            MANAGER, state, set_online_exam_status, 7,
            OnlineExamStatusReq(status="closed"), "init")
        self.assertEqual(changed["status"], "closed")

    def test_crud_404s(self):
        self.assert_http(404, lambda: self.run_as(
            MANAGER, FakeState(fetchone=[None], fetchall=[[(4,)]]),
            update_online_exam, 7, self.req(), "init"))
        self.assert_http(404, lambda: self.run_as(
            MANAGER, FakeState(fetchone=[None]), delete_online_exam, 7, "init"))
        self.assert_http(404, lambda: self.run_as(
            MANAGER, FakeState(fetchone=[None]), set_online_exam_status, 7,
            OnlineExamStatusReq(status="draft"), "init"))

    def test_empty_or_nonpositive_question_count_means_all(self):
        for value in ("", "  ", None, 0, -1, -50):
            with self.subTest(value=value):
                req = OnlineExamSaveReq(title="x", question_count=value)
                self.assertEqual(req.question_count, 0)
        # A whole large bank may exceed the old 1000 cap.
        self.assertEqual(
            OnlineExamSaveReq(title="x", question_count=2160).question_count,
            2160)

    def test_exam_sections_group_by_title(self):
        rows = [
            (1, 4, "Lecture 1", "-", "-", "-", "-", None, 0, "", "title", "", "", "PMS"),
            (11, 4, "Q1?", "A", "B", "-", "-", None, 1, "", "mcq", "", "", "PMS"),
            (12, 4, "Q2?", "X", "Y", "-", "-", None, 0, "", "mcq", "", "", "PMS"),
            (2, 4, "Lecture 2", "-", "-", "-", "-", None, 0, "", "title", "", "", "PMS"),
            (13, 4, "Essay?", "-", "-", "-", "-", None, 0, "", "written", "", "ans", "PMS"),
        ]
        sections, by_key = _exam_sections(rows)
        self.assertEqual(
            [(sec["title"], sec["question_count"]) for sec in sections],
            [("Lecture 1", 2), ("Lecture 2", 1)])
        self.assertEqual([r[0] for r in by_key["4:1"]], [11, 12])

    def test_category_filter_excludes_named_category(self):
        rows = [
            (11, 4, "Q1?", "A", "B", "-", "-", None, 1, "", "mcq", "Final 2026", "", "PMS"),
            (12, 4, "Q2?", "X", "Y", "-", "-", None, 0, "", "mcq", "Quizzes", "", "PMS"),
            (13, 4, "Q3?", "X", "Y", "-", "-", None, 0, "", "mcq", "final 2026", "", "PMS"),
        ]
        kept = _filter_exam_rows_by_category(rows, ["Final 2026"])
        self.assertEqual([r[0] for r in kept], [12])
        categories = _exam_categories(rows, ["Final 2026"])
        self.assertEqual(
            [(c["name"], c["question_count"], c["excluded"]) for c in categories],
            [("Final 2026", 2, True), ("Quizzes", 1, False)])

    def test_section_categories_scoped_to_chosen_lecture(self):
        # Hazem: picking a lecture must show only that lecture's
        # categories with counts inside it, not whole-bank counts.
        rows = [
            (1, 4, "Lecture 1", "-", "-", "-", "-", None, 0, "", "title", "", "", "PMS"),
            (11, 4, "Q1?", "A", "B", "-", "-", None, 1, "", "mcq", "Final 2019 Summer", "", "PMS"),
            (12, 4, "Q2?", "X", "Y", "-", "-", None, 0, "", "mcq", "Med66", "", "PMS"),
            (2, 4, "Lecture 2", "-", "-", "-", "-", None, 0, "", "title", "", "", "PMS"),
            (13, 4, "Q3?", "A", "B", "-", "-", None, 0, "", "mcq", "Final 2019 Summer", "", "PMS"),
            (14, 4, "Q4?", "A", "B", "-", "-", None, 0, "", "mcq", "Med65", "", "PMS"),
            (15, 4, "Q5?", "A", "B", "-", "-", None, 0, "", "mcq", "Med65", "", "PMS"),
        ]
        state = FakeState(fetchone=[exam_row()], fetchall=[rows])
        result = self.run_as(STUDENT, state, list_online_exam_sections, 7, "init")
        whole = {c["name"]: c["question_count"] for c in result["categories"]}
        self.assertEqual(whole, {"Final 2019 Summer": 2, "Med66": 1, "Med65": 2})
        by_title = {sec["title"]: sec for sec in result["sections"]}
        lec1 = {c["name"]: c["question_count"]
                for c in by_title["Lecture 1"]["categories"]}
        lec2 = {c["name"]: c["question_count"]
                for c in by_title["Lecture 2"]["categories"]}
        self.assertEqual(lec1, {"Final 2019 Summer": 1, "Med66": 1})
        self.assertEqual(lec2, {"Final 2019 Summer": 1, "Med65": 2})
        # Live count matches the scoped categories; excluding every
        # category of the lecture yields 0, not "lecture not found".
        from api.index import preview_online_exam_count, ExamPreviewReq
        key = by_title["Lecture 1"]["key"]
        state = FakeState(fetchone=[exam_row()], fetchall=[rows])
        preview = self.run_as(
            STUDENT, state, preview_online_exam_count, 7,
            ExamPreviewReq(section_key=key,
                           excluded_categories=["Final 2019 Summer"]), "init")
        self.assertEqual(preview["effective_question_count"], 1)
        state = FakeState(fetchone=[exam_row()], fetchall=[rows])
        preview = self.run_as(
            STUDENT, state, preview_online_exam_count, 7,
            ExamPreviewReq(section_key=key, excluded_categories=[
                "Final 2019 Summer", "Med66"]), "init")
        self.assertEqual(preview["effective_question_count"], 0)

    def test_frontend_save_flow_has_no_schedule_leftovers(self):
        # Regression: "Can't find variable: opensAt" on Hazem's device
        # after open/close scheduling was removed from the form.
        from pathlib import Path
        html = Path("public/index.html").read_text(encoding="utf-8")
        for leftover in ("opensAt", "closesAt", "opens_at", "closes_at",
                         "maxAttempts", "max_attempts"):
            self.assertNotIn(leftover, html)
        self.assertIn("async function saveExam()", html)

    def test_runner_tap_progress_nav_scroll_sound_particles(self):
        from pathlib import Path
        html = Path("public/index.html").read_text(encoding="utf-8")
        # Tap via delegation, selected colour first, then feedback.
        self.assertIn('data-exam-option="${optionIndex}"', html)
        self.assertIn('closest("[data-exam-option]")', html)
        self.assertIn("feedback: { correct, correct_index: question.correct_index", html)
        self.assertIn('onclick="chooseExamOption(${optionIndex})"', html)
        # Progress shows only question X of Y during the run.
        self.assertIn("سؤال ${escHtml(state.index + 1)} من ${escHtml(total)}", html)
        self.assertNotIn("أجبت عن ${escHtml(answered)}", html)
        # Small prev/next, scroll preserved, denser particles, sounds.
        self.assertIn("exam-nav-small", html)
        self.assertIn("keepScrollY", html)
        self.assertIn("length: 90", html)
        self.assertIn("playExamAnswerSound(correct)", html)


    def test_answer_sounds_play_distinct_layered_correct_and_wrong_cues(self):
        if not shutil.which("node"):
            self.skipTest("node unavailable")
        html = pathlib.Path("public/index.html").read_text(encoding="utf-8")
        start = html.index("let examAudioCtx = null;")
        end = html.index('document.addEventListener("click"', start)
        code = html[start:end]
        script = r"""
const played = [];
class Param { constructor(){this.value=0;} setValueAtTime(v){this.value=v;}
  exponentialRampToValueAtTime(v){this.value=v;} }
class Node { constructor(kind){this.kind=kind;this.gain=new Param();
  this.frequency=new Param();this.Q=new Param();this.pan=new Param();
  this.threshold=new Param();this.knee=new Param();this.ratio=new Param();
  this.attack=new Param();this.release=new Param();this.detune=new Param();}
  connect(){} }
class Oscillator extends Node { constructor(){super("oscillator");}
  start(t){played.push({frequency:this.frequency.value,type:this.type,start:t});}
  stop(){} }
class AudioContext { constructor(){this.currentTime=10;this.state="running";
  this.destination=new Node("destination");}
  createGain(){return new Node("gain");}
  createOscillator(){return new Oscillator();}
  createBiquadFilter(){return new Node("filter");}
  createStereoPanner(){return new Node("panner");}
  createDynamicsCompressor(){return new Node("compressor");}
  resume(){this.state="running";return Promise.resolve();} }
global.window = {AudioContext};
""" + code + r"""
playExamAnswerSound(true);
const correct = played.splice(0);
playExamAnswerSound(false);
console.log(JSON.stringify({correct, wrong: played}));
"""
        result = subprocess.run(["node", "-e", script], check=True,
                                capture_output=True, text=True)
        cues = json.loads(result.stdout)
        # Three layered notes for correct, two lower layered notes for wrong.
        self.assertEqual(len(cues["correct"]), 9)
        self.assertEqual(len(cues["wrong"]), 6)
        self.assertGreater(min(n["frequency"] for n in cues["correct"]), 600)
        self.assertLess(max(n["frequency"] for n in cues["wrong"]), 700)
        self.assertIn("primeExamAudio();", html)
        self.assertIn('id="pdfIncludeUnsolved" checked', html)

    def test_real_option_click_shows_solution_immediately(self):
        # Regression: tapping an option sometimes showed no solution.
        # Simulate the actual delegated click handler in Node.
        if not shutil.which("node"):
            self.skipTest("node unavailable")
        html = pathlib.Path("public/index.html").read_text(encoding="utf-8")
        start = html.index('document.addEventListener("click", event => {')
        end = html.index("function markWrittenAnswered()", start)
        code = html[start:end]
        script = r"""
let clickHandler = null;
global.document = { addEventListener: (name, fn) => { clickHandler = fn; } };
let examAttemptState = null;
let renders = 0, sounds = [], celebrations = 0, saves = 0;
function examAnswerFor(q) {
  return examAttemptState.answers.get(String(q.id)) || {};
}
function renderExamQuestion() { renders++; }
function primeExamAudio() {}
function playExamAnswerSound(correct) { sounds.push(correct); }
function celebrateCorrectAnswer() { celebrations++; }
function saveExamAnswerInBackground() { saves++; }
async function saveExamAnswer() { return { saved: true }; }
function showToast() {}
""" + code + r"""
function freshState(mode, question) {
  examAttemptState = { index: 0, submitting: false,
    explanationMode: mode, questions: [question], answers: new Map() };
  renders = 0; sounds = []; celebrations = 0; saves = 0;
}
function tap(index) {
  const btn = { disabled: false, dataset: { examOption: String(index) } };
  clickHandler({ target: { closest: () => btn } });
}
const mcq = { id: 5, correct_index: 1, explanation: "because" };
freshState("after_question", mcq); tap(1);
const immediate = { ...examAttemptState.answers.get("5"), renders, sounds, celebrations };
freshState("after_question", mcq); tap(0);
const wrong = { ...examAttemptState.answers.get("5"), sounds, celebrations };
freshState("after_submit", { ...mcq, explanation: "" }); tap(1);
const deferred = { ...examAttemptState.answers.get("5"), sounds, celebrations };
freshState("never", { ...mcq, explanation: "" }); tap(0);
const never = { ...examAttemptState.answers.get("5"), sounds, celebrations };
console.log(JSON.stringify({ immediate, wrong, deferred, never }));
"""
        result = subprocess.run(["node", "-e", script], check=True,
                                capture_output=True, text=True)
        out = json.loads(result.stdout)
        # Immediate mode: solution visible in the same tap, no timer.
        self.assertTrue(out["immediate"]["locked"])
        self.assertTrue(out["immediate"]["feedback"]["correct"])
        self.assertEqual(out["immediate"]["feedback"]["explanation"], "because")
        self.assertEqual(out["immediate"]["sounds"], [True])
        self.assertEqual(out["immediate"]["celebrations"], 1)
        self.assertFalse(out["wrong"]["feedback"]["correct"])
        self.assertEqual(out["wrong"]["sounds"], [False])
        self.assertEqual(out["wrong"]["celebrations"], 0)
        # Deferred/never: correct/wrong still shows instantly with
        # sound/celebration; only the explanation is withheld.
        self.assertTrue(out["deferred"]["feedback"]["correct"])
        self.assertEqual(out["deferred"]["feedback"]["explanation"], "")
        self.assertEqual(out["deferred"]["sounds"], [True])
        self.assertEqual(out["deferred"]["celebrations"], 1)
        self.assertFalse(out["never"]["feedback"]["correct"])
        self.assertEqual(out["never"]["feedback"]["correct_index"], 1)
        self.assertEqual(out["never"]["feedback"]["explanation"], "")
        self.assertEqual(out["never"]["sounds"], [False])
        self.assertNotIn("}, 320);", html)

    def test_badge_centering_and_registered_answer_confirmation(self):
        html = pathlib.Path("public/index.html").read_text(encoding="utf-8")
        # Category pills must not stretch to the save button's height
        # with their text stranded at the top (the Med66 screenshot).
        self.assertIn(
            ".badge, .badge-tag, .badge-cat, .badge-written {", html)
        self.assertIn(
            "display: inline-flex; align-items: center; justify-content: center;",
            html)
        self.assertIn(
            'style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-top:8px;"',
            html)
        # Correct/wrong shows instantly in every mode; only the
        # explanation text follows the mode setting.
        self.assertIn("exam-answer-confirmation", html)
        self.assertIn("تم تسجيل إجابتك.", html)
        self.assertIn('aria-pressed="${optionIndex === answer.selected_index', html)
        self.assertIn("exam-option-check", html)

    def test_saved_export_no_explanation_title_then_category_order(self):
        from api.index import _saved_export_items
        def row(qid, text, q_type="mcq", category=""):
            return (qid, 1, text, "a", "b", None, None, None, 0,
                    "secret explanation", q_type, category, "", "Bank")
        bank_rows = [
            row(1, "Lecture A", "title"),
            row(2, "q2", category="Final 2026"),
            row(3, "q3", category="Med66"),
            row(4, "q4", category="Final 2026"),
            row(5, "Lecture B", "title"),
            row(6, "q6", category="Med65"),
        ]
        def snap(qid, category):
            return {"id": qid, "bank_id": 1, "text": f"q{qid}",
                    "options": ["a", "b"], "correct_index": 0,
                    "explanation": "secret explanation",
                    "category": category, "type": "mcq"}
        # Saved in scrambled order; export must regroup title -> category.
        items = _saved_export_items(
            [snap(6, "Med65"), snap(4, "Final 2026"),
             snap(3, "Med66"), snap(2, "Final 2026")], bank_rows)
        self.assertEqual(
            [(i["q_type"], i["question"]) for i in items],
            [("title", "Lecture A"), ("mcq", "q2"), ("mcq", "q4"),
             ("mcq", "q3"), ("title", "Lecture B"), ("mcq", "q6")])
        self.assertTrue(all(i["explanation"] == "" for i in items))

    def test_saved_collapsible_batch_save_and_instant_submit(self):
        from pathlib import Path
        html = Path("public/index.html").read_text(encoding="utf-8")
        self.assertIn("saved-question-head", html)
        self.assertIn("flushExamAnswerQueue", html)
        self.assertIn("النتيجة فورية محليًا", html)
        self.assertIn("items.slice(0, 50)", html)

    def test_batch_answer_save_merges_without_snapshot(self):
        from api.index import save_exam_answers_batch, ExamAnswersBatchReq, ExamAnswerItem
        state = FakeState(fetchone=[(99,)])
        result = self.run_as(
            STUDENT, state, save_exam_answers_batch, 99,
            ExamAnswersBatchReq(answers=[
                ExamAnswerItem(question_id=i, selected_index=1)
                for i in range(2160)]), "init")
        self.assertEqual(result["count"], 2160)
        sql = "\n".join(state.sql())
        self.assertIn("answers = COALESCE(answers", sql)

    def test_empty_form_dates_and_bank_ids_accepted(self):
        req = OnlineExamSaveReq(title="x", bank_ids=None,
                                opens_at="", closes_at="  ")
        self.assertEqual(req.bank_ids, [])
        self.assertIsNone(req.opens_at)
        self.assertIsNone(req.closes_at)

    def test_validation_matrix(self):
        invalid = [
            {"title": "  "},
            {"title": "x" * 201},
            {"description": "x" * 2001},
            {"question_count": 100001},
            {"duration_minutes": -5},
            {"duration_minutes": 1441},
            {"pass_percent": -1},
            {"pass_percent": 100.5},
            {"explanation_mode": "sometimes"},
            {"status": "live"},
            {"bank_ids": [0]},
            {"bank_ids": [-3]},
        ]
        for over in invalid:
            with self.subTest(over=over):
                state = FakeState(fetchall=[[(4,)]])
                self.assert_http(400, lambda: self.run_as(
                    MANAGER, state, create_online_exam, self.req(**over), "init"))
                self.assertFalse(
                    any("INSERT INTO online_exams" in q for q in state.sql()))
        # Unknown bank id.
        state = FakeState(fetchall=[[]])
        self.assert_http(400, lambda: self.run_as(
            MANAGER, state, create_online_exam, self.req(bank_ids=[999]), "init"))
        # Invalid status patch.
        self.assert_http(400, lambda: self.run_as(
            MANAGER, FakeState(), set_online_exam_status, 7,
            OnlineExamStatusReq(status="live"), "init"))

    def test_student_and_admin_without_perm_cannot_manage_or_see_results(self):
        for user in (STUDENT, ADMIN_NO_PERM):
            calls = [
                lambda: create_online_exam(self.req(), "init"),
                lambda: update_online_exam(7, self.req(), "init"),
                lambda: delete_online_exam(7, "init"),
                lambda: set_online_exam_status(
                    7, OnlineExamStatusReq(status="closed"), "init"),
                lambda: list_online_exam_attempts(7, "init"),
                lambda: get_online_exam_attempt(99, "init"),
            ]
            for call in calls:
                with self.subTest(role=user["role"], call=call):
                    with self.patched(
                        verify_user={"return_value": dict(user)},
                        PooledConn={
                            "side_effect": AssertionError("DB must not be touched")},
                    ):
                        self.assert_http(403, call)


# ---------------------------------------------------------------------------
# Starting attempts
# ---------------------------------------------------------------------------

class StartAttemptTests(Base):
    def start_state(self, row=None, active=None, used=0, questions=None):
        return FakeState(
            fetchone=[
                row if row is not None else exam_row(),
                active,
                (99, BASE_DT, BASE_DT + timedelta(minutes=30)),
            ],
            fetchall=[questions if questions is not None else question_rows()],
        )

    def test_start_instant_feedback_payload_and_snapshot(self):
        # Self-test model: correct answers ride along so feedback is
        # instant on tap with no server round-trip (Hazem, 2026-12-19).
        state = self.start_state(row=exam_row(explanation_mode="after_question"))
        result = self.run_as(STUDENT, state, start_online_exam_attempt, 7, "init")
        attempt = result["attempt"]
        self.assertEqual(attempt["id"], 99)
        self.assertNotIn("questions", result)  # payload not duplicated
        self.assertEqual(
            [q["id"] for q in attempt["questions"]], [11, 12, 13])
        for question in attempt["questions"]:
            self.assertIn("correct_index", question)
            self.assertIn("explanation", question)
        insert_params = [p for q, p in state.queries
                         if "INSERT INTO online_exam_attempts" in q][0]
        self.assertIn("correct_index", insert_params[3])
        self.assertIn("model answer", insert_params[3])
    def test_resume_even_if_exam_closed_meanwhile(self):
        active = (99, BASE_DT, BASE_DT + timedelta(minutes=30),
                  snapshot_questions(), {})
        state = FakeState(fetchone=[exam_row(status="closed"), active])
        result = self.run_as(STUDENT, state, start_online_exam_attempt, 7, "init")
        self.assertTrue(result["attempt"]["resumed"])

    def test_start_all_banks_when_bank_ids_empty(self):
        state = self.start_state(row=exam_row(bank_ids=[]))
        self.run_as(STUDENT, state, start_online_exam_attempt, 7, "init")
        question_query = [q for q in state.sql() if "FROM questions" in q][0]
        self.assertNotIn("bank_id = ANY", question_query)

    def test_admin_without_perm_can_sit_exam(self):
        state = self.start_state()
        result = self.run_as(
            ADMIN_NO_PERM, state, start_online_exam_attempt, 7, "init")
        self.assertEqual(result["attempt"]["id"], 99)

    def test_student_can_adjust_duration_including_no_timer(self):
        state = self.start_state()
        result = self.run_as(
            STUDENT, state, start_online_exam_attempt, 7, "init",
            req=index.ExamStartReq(duration_minutes=0))
        self.assertEqual(result["attempt"]["duration_minutes"], 0)
        insert = [p for q, p in state.queries
                  if "INSERT INTO online_exam_attempts" in q][0]
        self.assertIsNone(insert[-4])  # expires_at
        state = self.start_state()
        result = self.run_as(
            STUDENT, state, start_online_exam_attempt, 7, "init",
            req=index.ExamStartReq(duration_minutes=45))
        self.assertEqual(result["attempt"]["duration_minutes"], 45)

    def test_question_seconds_admin_default_and_user_override(self):
        # Admin default flows to the attempt.
        state = self.start_state(row=exam_row(question_seconds=60))
        result = self.run_as(STUDENT, state, start_online_exam_attempt, 7, "init")
        self.assertEqual(result["attempt"]["question_seconds"], 60)
        insert = [p for q, p in state.queries
                  if "INSERT INTO online_exam_attempts" in q][0]
        self.assertEqual(insert[-3], 60)  # stored for resume
        # User can change it, including disabling (0).
        for chosen in (30, 0):
            state = self.start_state(row=exam_row(question_seconds=60))
            result = self.run_as(
                STUDENT, state, start_online_exam_attempt, 7, "init",
                req=index.ExamStartReq(question_seconds=chosen))
            self.assertEqual(result["attempt"]["question_seconds"], chosen)
        # Invalid values rejected.
        for bad in (-1, 3601):
            state = self.start_state(row=exam_row(question_seconds=60))
            self.assert_http(400, lambda: self.run_as(
                STUDENT, state, start_online_exam_attempt, 7, "init",
                req=index.ExamStartReq(question_seconds=bad)))
        # Save payload validation bounds.
        cursor = FakeCursor(FakeState(fetchall=[[(4,)]]))
        data = index._validate_exam_payload(
            index.OnlineExamSaveReq(title="t", bank_ids=[4],
                                    question_seconds=45), cursor)
        self.assertEqual(data["question_seconds"], 45)
        self.assert_http(400, lambda: index._validate_exam_payload(
            index.OnlineExamSaveReq(title="t", bank_ids=[4],
                                    question_seconds=9999),
            FakeCursor(FakeState(fetchall=[[(4,)]]))))

    def test_preview_count_live_with_section_and_category(self):
        from api.index import preview_online_exam_count, ExamPreviewReq
        rows = question_rows()
        state = FakeState(fetchone=[exam_row()], fetchall=[rows])
        result = self.run_as(STUDENT, state, preview_online_exam_count, 7,
                             ExamPreviewReq(), "init")
        self.assertGreater(result["effective_question_count"], 0)
        state = FakeState(fetchone=[exam_row()], fetchall=[rows])
        excluded_all = self.run_as(
            STUDENT, state, preview_online_exam_count, 7,
            ExamPreviewReq(excluded_categories=["Final 2026", "cat", ""]),
            "init")
        self.assertLess(excluded_all["effective_question_count"],
                        result["effective_question_count"])

    def test_own_history_lists_attempts_with_score_and_time(self):
        from api.index import list_own_exam_history
        row = (99, 7, "امتحان تجريبي", "محاضرة ١", ["Final 2026"], 8, 10,
               80.0, True, BASE_DT, BASE_DT + timedelta(minutes=12), 60,
               True, "published")
        state = FakeState(fetchall=[[row]])
        result = self.run_as(STUDENT, state, list_own_exam_history, "init")
        item = result["history"][0]
        self.assertEqual(item["score"], 8)
        self.assertEqual(item["percent"], 80.0)
        self.assertEqual(item["section_title"], "محاضرة ١")
        self.assertEqual(item["excluded_categories"], ["Final 2026"])
        self.assertEqual(item["duration_seconds"], 720)
        self.assertTrue(item["submitted"])
        query, params = state.queries[0]
        self.assertIn("a.user_id = %s", query)
        self.assertEqual(params, (STUDENT["user_id"],))

    def test_saved_question_save_list_delete_and_pdf_guard(self):
        from api.index import (save_question, list_saved_questions,
                               delete_saved_question, SavedQuestionReq,
                               _build_pdf_guarded, _PDF_CACHE)
        row = (11, 4, "Q1?", "A", "B", "C", "-", None, 1, "because B",
               "mcq", "cat", "", "بنك")
        state = FakeState(fetchone=[row, (5,)])
        result = self.run_as(STUDENT, state, save_question,
                             SavedQuestionReq(question_id=11), "init")
        self.assertTrue(result["saved"])
        snap = {"id": 11, "bank_id": 4, "bank_name": "بنك", "type": "mcq",
                "text": "Q1?", "options": ["A", "B", "C"],
                "correct_index": 1, "explanation": "because B",
                "category": "cat", "written_answer": ""}
        state = FakeState(fetchall=[[(11, "بنك", snap, BASE_DT)]])
        result = self.run_as(STUDENT, state, list_saved_questions, "init")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["saved_questions"][0]["text"], "Q1?")
        state = FakeState(fetchone=[(5,)])
        result = self.run_as(STUDENT, state, delete_saved_question, 11, "init")
        self.assertTrue(result["deleted"])
        # PDF guard: identical inputs hit cache, builder runs once.
        _PDF_CACHE.clear()
        items = [{"id": 11, "question": "Q1?", "options": ["A", "B"],
                  "correct_idx": 1, "explanation": "e", "q_type": "mcq",
                  "category": "cat", "written_answer": ""}]
        with patch("api.index.build_bank_pdf_bytes",
                   return_value=b"%PDF-fake") as builder:
            first = _build_pdf_guarded(1, "المحفوظة", items, True, None)
            second = _build_pdf_guarded(2, "المحفوظة", items, True, None)
        self.assertEqual(first, second)
        self.assertEqual(builder.call_count, 1)

    def test_progress_and_discard_pending_attempt(self):
        from api.index import (save_exam_attempt_progress, ExamProgressReq,
                               discard_exam_attempt)
        state = FakeState(fetchone=[(99,)])
        result = self.run_as(STUDENT, state, save_exam_attempt_progress, 99,
                             ExamProgressReq(current_index=4), "init")
        self.assertEqual(result["current_index"], 4)
        state = FakeState(fetchone=[(99,)])
        result = self.run_as(STUDENT, state, discard_exam_attempt, 99, "init")
        self.assertTrue(result["discarded"])
        query, params = state.queries[0]
        self.assertIn("WHERE id = %s AND user_id = %s", query)
        self.assertEqual(params[1], STUDENT["user_id"])

    def test_resume_active_attempt(self):
        active = (99, BASE_DT, BASE_DT + timedelta(minutes=30),
                  snapshot_questions(),
                  {"11": {"selected_index": 1, "text": None}})
        state = FakeState(fetchone=[exam_row(max_attempts=1), active])
        result = self.run_as(STUDENT, state, start_online_exam_attempt, 7, "init")
        self.assertTrue(result["attempt"]["resumed"])
        self.assertEqual(result["attempt"]["answers"],
                         [{"question_id": 11, "selected_index": 1, "text": None}])
        self.assertFalse(any("INSERT INTO online_exam_attempts" in q
                             for q in state.sql()))

    def test_start_blocked_matrix(self):
        cases = [
            ("draft", exam_row(status="draft"), None, 0),
            ("closed status", exam_row(status="closed"), None, 0),
        ]
        for label, row, active, used in cases:
            with self.subTest(label):
                state = FakeState(fetchone=[row, active, (used,)])
                self.assert_http(403, lambda: self.run_as(
                    STUDENT, state, start_online_exam_attempt, 7, "init"))
                self.assertFalse(any("INSERT INTO online_exam_attempts" in q
                                     for q in state.sql()))
        # Missing exam / no questions.
        self.assert_http(404, lambda: self.run_as(
            STUDENT, FakeState(fetchone=[None]),
            start_online_exam_attempt, 7, "init"))
        state = self.start_state(questions=[])
        self.assert_http(400, lambda: self.run_as(
            STUDENT, state, start_online_exam_attempt, 7, "init"))

    def test_shuffle_options_remaps_correct_and_shuffle_questions(self):
        rows = question_rows()[:2]
        with patch("api.index.random.shuffle",
                   side_effect=lambda items: items.reverse()):
            snapshot = _build_exam_snapshot(rows, True, True, 0)
        self.assertEqual([q["id"] for q in snapshot], [12, 11])
        q1 = next(q for q in snapshot if q["id"] == 11)
        self.assertEqual(q1["options"], ["C", "B", "A"])
        self.assertEqual(q1["options"][q1["correct_index"]], "B")
        q2 = next(q for q in snapshot if q["id"] == 12)
        self.assertEqual(q2["options"][q2["correct_index"]], "X")
        # question_count slices after ordering.
        self.assertEqual(len(_build_exam_snapshot(rows, False, False, 1)), 1)


# ---------------------------------------------------------------------------
# Answering + submitting
# ---------------------------------------------------------------------------

class AnswerSubmitTests(Base):
    def answer(self, user, row, item, now=BASE_DT):
        state = FakeState(fetchone=[row])
        result = self.run_as(
            user, state, answer_exam_attempt, 99, item, "init", now=now)
        return result, state

    def test_answer_after_question_reveals_mcq_and_written(self):
        row = attempt_row(explanation_mode="after_question")
        result, state = self.answer(
            STUDENT, row, ExamAnswerItem(question_id=11, selected_index=0))
        self.assertEqual(result, {
            "saved": True, "correct": False, "correct_index": 1,
            "explanation": "because B",
        })
        self.assertTrue(any("UPDATE online_exam_attempts SET answers" in q
                            for q in state.sql()))

        result, _ = self.answer(
            STUDENT, row, ExamAnswerItem(question_id=13, text="my essay"))
        self.assertIsNone(result["correct"])
        self.assertIsNone(result["correct_index"])
        self.assertIn("model answer", result["written_answer"])

    def test_answer_empty_does_not_peek_at_explanation(self):
        row = attempt_row(explanation_mode="after_question")
        result, _ = self.answer(
            STUDENT, row, ExamAnswerItem(question_id=11))
        self.assertEqual(result, {"saved": True})
        result, _ = self.answer(
            STUDENT, row, ExamAnswerItem(question_id=13, text="  "))
        self.assertEqual(result, {"saved": True})

    def test_explanation_modes_respected_literally(self):
        # Correct answer reveals instantly in every mode; only the
        # explanation text follows the setting.
        result, _ = self.answer(
            STUDENT, attempt_row(explanation_mode="after_question"),
            ExamAnswerItem(question_id=11, selected_index=0))
        self.assertFalse(result["correct"])
        self.assertEqual(result["explanation"], "because B")
        for mode in ("after_submit", "never"):
            with self.subTest(mode=mode):
                result, _ = self.answer(
                    STUDENT, attempt_row(explanation_mode=mode),
                    ExamAnswerItem(question_id=11, selected_index=0))
                self.assertFalse(result["correct"])
                self.assertEqual(result["correct_index"], 1)
                self.assertEqual(result["explanation"], "")
        # Start payload always carries the answer key; explanation
        # text only in instant mode.
        for mode in ("after_question", "after_submit", "never"):
            payload = index._attempt_payload(
                99, {"id": 7, "title": "t", "duration_minutes": 0,
                     "question_seconds": 0, "explanation_mode": mode,
                     "show_result": True},
                BASE_DT, None, snapshot_questions(), {})
            self.assertEqual(payload["explanation_mode"], mode)
            self.assertIn("correct_index", payload["questions"][0])
            self.assertEqual(
                bool(payload["questions"][0]["explanation"]),
                mode == "after_question")
        # Never: review shows the correct answer, never the explanation.
        result, _ = self.submit(
            attempt_row(explanation_mode="never"),
            [ExamAnswerItem(question_id=11, selected_index=1)])
        self.assertIn("review", result)
        self.assertTrue(all(not item["explanation"]
                            for item in result["review"]))

    def test_answer_guards(self):
        item = ExamAnswerItem(question_id=11, selected_index=1)
        # Someone else's attempt.
        self.assert_http(403, lambda: self.answer(
            make_user(user_id=777), attempt_row(), item))
        # Already submitted / expired.
        self.assert_http(409, lambda: self.answer(
            STUDENT, attempt_row(submitted_at=BASE_DT), item))
        self.assert_http(409, lambda: self.answer(
            STUDENT, attempt_row(), item,
            now=BASE_DT + timedelta(minutes=31)))
        # Unknown question / out-of-range choice.
        self.assert_http(400, lambda: self.answer(
            STUDENT, attempt_row(), ExamAnswerItem(question_id=999,
                                                   selected_index=0)))
        self.assert_http(400, lambda: self.answer(
            STUDENT, attempt_row(), ExamAnswerItem(question_id=11,
                                                   selected_index=9)))

    def submit(self, row, answers, user=STUDENT, now=BASE_DT):
        state = FakeState(fetchone=[row])
        result = self.run_as(
            user, state, submit_exam_attempt, 99,
            ExamSubmitReq(answers=answers, include_review=True), "init", now=now)
        return result, state

    def test_submit_score_pass_and_review_after_submit(self):
        result, state = self.submit(attempt_row(), [
            ExamAnswerItem(question_id=11, selected_index=1),   # correct
            ExamAnswerItem(question_id=12, selected_index=1),   # wrong
            ExamAnswerItem(question_id=13, text="essay text"),  # not scored
        ])
        self.assertTrue(result["submitted"])
        self.assertEqual(result["score"], 1)
        self.assertEqual(result["total_mcq"], 2)
        self.assertEqual(result["percent"], 50.0)
        self.assertTrue(result["passed"])  # pass_percent = 50
        review = {r["question_id"]: r for r in result["review"]}
        self.assertTrue(review[11]["correct"])
        self.assertFalse(review[12]["correct"])
        self.assertEqual(review[12]["correct_index"], 0)
        self.assertIsNone(review[13]["correct"])
        self.assertIn("model answer", review[13]["written_answer"])

    def test_submit_fail_and_never_mode_review_without_explanation(self):
        result, _ = self.submit(
            attempt_row(explanation_mode="never", pass_percent=60), [
                ExamAnswerItem(question_id=11, selected_index=1),
                ExamAnswerItem(question_id=12, selected_index=1),
            ])
        self.assertEqual(result["percent"], 50.0)
        self.assertFalse(result["passed"])
        self.assertIn("review", result)
        self.assertTrue(all(not item["explanation"] for item in result["review"]))

    def test_submit_hidden_result(self):
        result, _ = self.submit(attempt_row(show_result=False), [
            ExamAnswerItem(question_id=11, selected_index=1),
        ])
        self.assertTrue(result["submitted"])
        for hidden in ("score", "total_mcq", "percent", "passed"):
            self.assertNotIn(hidden, result)

    def test_submit_all_written_percent_null(self):
        written_only = [snapshot_questions()[2]]
        result, _ = self.submit(
            attempt_row(snapshot=written_only),
            [ExamAnswerItem(question_id=13, text="essay")])
        self.assertEqual(result["total_mcq"], 0)
        self.assertIsNone(result["percent"])
        self.assertIsNone(result["passed"])

    def test_submit_idempotent_replays_stored_result(self):
        row = attempt_row(
            submitted_at=BASE_DT, score=2, total_mcq=2, percent=100.0,
            passed=True,
            answers={"11": {"selected_index": 1, "text": None},
                     "12": {"selected_index": 0, "text": None}},
        )
        result, state = self.submit(row, [
            ExamAnswerItem(question_id=11, selected_index=0)])
        self.assertEqual(result["score"], 2)
        self.assertEqual(result["percent"], 100.0)
        self.assertFalse(any(q.startswith("UPDATE online_exam_attempts")
                             for q in state.sql()))

    def test_submit_after_expiry_uses_saved_answers_only(self):
        row = attempt_row(answers={
            "11": {"selected_index": 1, "text": None},   # saved: correct
            "12": {"selected_index": 1, "text": None},   # saved: wrong
        })
        result, _ = self.submit(row, [
            # Arriving after the deadline: must be ignored.
            ExamAnswerItem(question_id=12, selected_index=0),
        ], now=BASE_DT + timedelta(minutes=31))
        self.assertEqual(result["score"], 1)

    def test_submit_other_user_forbidden(self):
        self.assert_http(403, lambda: self.submit(
            attempt_row(), [], user=make_user(user_id=777)))


# ---------------------------------------------------------------------------
# Manager results
# ---------------------------------------------------------------------------

class ManagerResultsTests(Base):
    def test_attempts_list_and_detail(self):
        rows = [(99, 7, STUDENT_ID, "زائر", 1, 2, 50.0, True,
                 BASE_DT, BASE_DT, BASE_DT)]
        state = FakeState(fetchone=[(7,)], fetchall=[rows])
        attempts = self.run_as(
            MANAGER, state, list_online_exam_attempts, 7, "init")
        self.assertEqual(attempts[0]["user_id"], STUDENT_ID)
        self.assertEqual(attempts[0]["score"], 1)
        self.assertTrue(attempts[0]["passed"])

        state = FakeState(fetchone=[attempt_row(
            submitted_at=BASE_DT, score=1, total_mcq=2, percent=50.0,
            passed=True,
            answers={"11": {"selected_index": 1, "text": None},
                     "13": {"selected_index": None, "text": "essay"}},
        )])
        detail = self.run_as(MANAGER, state, get_online_exam_attempt, 99, "init")
        self.assertEqual(detail["user_name"], "طالب تجريبي")
        questions = {q["question_id"]: q for q in detail["questions"]}
        self.assertEqual(questions[11]["correct_index"], 1)
        self.assertTrue(questions[11]["correct"])
        self.assertEqual(questions[13]["answer_text"], "essay")
        self.assertIn("model answer", questions[13]["written_answer"])

    def test_results_404_for_manager(self):
        self.assert_http(404, lambda: self.run_as(
            MANAGER, FakeState(fetchone=[None]),
            list_online_exam_attempts, 7, "init"))
        self.assert_http(404, lambda: self.run_as(
            MANAGER, FakeState(fetchone=[None]),
            get_online_exam_attempt, 99, "init"))


# ---------------------------------------------------------------------------
# Schema DDL + bot /app + /start exams
# ---------------------------------------------------------------------------

class SchemaTests(Base):
    def test_init_db_creates_online_exam_tables_and_bumps_version(self):
        was_initialized = index._db_initialized
        index._db_initialized = False
        state = FakeState()
        try:
            with patch.object(index, "_schema_is_current", return_value=False), \
                    self.patched(PooledConn={"new": pooled(state)}):
                index.init_db()
        finally:
            index._db_initialized = was_initialized
        sql = "\n".join(state.sql())
        self.assertIn("CREATE TABLE IF NOT EXISTS online_exams", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS online_exam_attempts", sql)
        self.assertIn("idx_online_exam_attempts_exam_user", sql)
        self.assertNotEqual(index._SCHEMA_VERSION, "2026-12-14.1")
        last_params = state.queries[-1][1]
        self.assertEqual(last_params, (index._SCHEMA_VERSION,))


def bot_handlers(webapp_url="https://example.com"):
    proxy_vars = {
        k: "" for k in (
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        )
    }
    with patch.dict(os.environ, proxy_vars), patch.object(
        index, "BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
    ):
        bot_app = index.build_bot_app(webapp_url)
    handlers = {}
    for group in bot_app.handlers.values():
        for handler in group:
            handlers[handler.callback.__name__] = handler
    return handlers


class BotAppCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_update(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        user = SimpleNamespace(id=STUDENT_ID, first_name="زائر",
                               last_name="", username="")
        return SimpleNamespace(
            effective_message=message, effective_user=user), message

    def test_app_command_registered_and_url(self):
        handlers = bot_handlers()
        self.assertEqual(handlers["app_cmd"].commands, frozenset({"app"}))
        self.assertEqual(handlers["start_cmd"].commands, frozenset({"start"}))
        self.assertEqual(
            _online_exams_webapp_url("https://example.com/"),
            "https://example.com/?tab=exams&v=2026-12-19.3")
        self.assertEqual(_online_exams_webapp_url("http://example.com"), "")

    async def test_app_handler_sends_webapp_button(self):
        handlers = bot_handlers()
        update, message = self.make_update()
        await handlers["app_cmd"].callback(
            update, SimpleNamespace(args=[]))
        message.reply_text.assert_awaited_once()
        kwargs = message.reply_text.await_args.kwargs
        button = kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.web_app.url, "https://example.com/?tab=exams&v=2026-12-19.3")
        self.assertIn("الاختبارات الإلكترونية",
                      message.reply_text.await_args.args[0])

    async def test_start_exams_deep_link_sends_same_invite(self):
        handlers = bot_handlers()
        update, message = self.make_update()
        with patch.object(index, "run_in_threadpool",
                          new=AsyncMock(return_value=None)):
            await handlers["start_cmd"].callback(
                update, SimpleNamespace(args=["exams"]))
        message.reply_text.assert_awaited_once()
        button = message.reply_text.await_args.kwargs[
            "reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.web_app.url, "https://example.com/?tab=exams&v=2026-12-19.3")


class BotCommandsTests(Base):
    def test_app_command_in_menu_with_formal_description(self):
        commands = index._bot_commands()
        self.assertEqual([c.command for c in commands],
                         ["start", "app", "stop", "skip", "id"])
        app_cmd = commands[1]
        self.assertEqual(app_cmd.description, "فتح الاختبارات الإلكترونية")


class EnsureExamsSchemaTests(Base):
    """Regression: right after the exams deploy the owner got
    Internal Server Error on the dashboard and the exams list
    because the tables only existed once the large init_db DDL
    transaction finished. Endpoints must ensure the tables first."""

    def setUp(self):
        super().setUp()
        index._online_exams_schema_ready = False

    def tearDown(self):
        index._online_exams_schema_ready = False
        super().tearDown()

    def test_ensure_creates_tables_commits_and_caches(self):
        state = FakeState()
        with self.patched(PooledConn={"new": pooled(state)}):
            index._ensure_online_exams_schema()
            index._ensure_online_exams_schema()
        sql = "\n".join(state.sql())
        self.assertIn("CREATE TABLE IF NOT EXISTS online_exams", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS online_exam_attempts", sql)
        self.assertEqual(state.commits, 1)

    def test_ensure_failure_is_retryable_503_not_500(self):
        def boom(*args, **kwargs):
            raise RuntimeError("relation does not exist")
        with self.patched(PooledConn={"new": boom}):
            exc = self.assert_http(503, index._ensure_online_exams_schema)
        self.assertIn("غير متاحة مؤقتًا", exc.detail)
        self.assertFalse(index._online_exams_schema_ready)

    def test_list_ensures_schema_before_querying(self):
        state = FakeState(fetchall=[[]])
        exams = self.run_as(OWNER, state, list_online_exams, "init")
        self.assertEqual(exams, [])
        sql = state.sql()
        create_at = next(i for i, q in enumerate(sql)
                         if "CREATE TABLE IF NOT EXISTS online_exams" in q)
        select_at = next(i for i, q in enumerate(sql)
                         if q.strip().upper().startswith("SELECT"))
        self.assertLess(create_at, select_at)


class RunnerUiTests(unittest.TestCase):
    def test_runner_has_no_question_number_grid(self):
        html = (pathlib.Path(__file__).resolve().parent.parent
                / "public" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("exam-numbers", html)
        self.assertNotIn("exam-number-btn", html)
        # Compact progress indicator stays: bar + "question X of Y" + counters.
        self.assertIn("exam-progress-track", html)
        self.assertIn("exam-progress-fill", html)
        self.assertIn("صحيحة", html)
        self.assertIn("خاطئة", html)

    def test_instant_feedback_and_particles_wired(self):
        html = (pathlib.Path(__file__).resolve().parent.parent
                / "public" / "index.html").read_text(encoding="utf-8")
        self.assertIn("celebrateCorrectAnswer", html)
        self.assertIn("prefers-reduced-motion", html)
        self.assertIn("saveExamAnswerInBackground", html)
        self.assertIn("question.correct_index != null", html)

    def test_answer_key_always_revealed_explanation_by_mode(self):
        snap = [{"id": 1, "type": "mcq", "text": "q", "options": ["a", "b"],
                 "category": "", "correct_index": 1, "explanation": "why",
                 "written_answer": ""}]
        for mode in ("after_question", "after_submit", "never"):
            shown = index._public_exam_questions(snap, mode)
            self.assertEqual(shown[0]["correct_index"], 1)
            self.assertEqual(shown[0]["explanation"],
                             "why" if mode == "after_question" else "")


if __name__ == "__main__":
    unittest.main()
