"""Regression tests: fresh regular-user auth, glass selectors, /app menu.

Root cause pinned here: PR #24 added admins.can_manage_online_exams to
init_db DDL without bumping _SCHEMA_VERSION, so production took the
schema fast path, the column never existed, the owner (who returns
before the admins SELECT) entered fine, and every regular user died
on UndefinedColumn -> 500 -> endless /api/me retries.
"""

import asyncio
import hashlib
import pathlib
import unittest
from unittest.mock import AsyncMock, patch

import api.index as index
from tests.test_online_exams import (
    BOT_TOKEN, NOW, OWNER_ID, STUDENT_ID, FakeState, pooled, sign_init_data,
)

HTML = pathlib.Path("public/index.html").read_text(encoding="utf-8")


class FreshStudentAuthTests(unittest.TestCase):
    def setUp(self):
        index._actor_cache.clear()
        index._student_actor_cache.clear()
        index._admin_permission_schema_ready = False

    def tearDown(self):
        index._actor_cache.clear()
        index._student_actor_cache.clear()
        index._admin_permission_schema_ready = False

    def test_schema_version_bumped_past_permission_column(self):
        self.assertEqual(index._SCHEMA_VERSION, "2026-12-19.3")

    def test_fresh_student_me_self_heals_permission_column(self):
        # Brand-new account: no admins row. Auth must ensure the
        # permission column first, then return the guest profile.
        state = FakeState(fetchone=[(str(OWNER_ID),), None])
        with patch("api.index.BOT_TOKEN", BOT_TOKEN), \
                patch("api.index.OWNER_ID", str(OWNER_ID)), \
                patch("api.index.PooledConn", pooled(state)), \
                patch("api.index._wait_for_db_init", lambda *a, **k: None), \
                patch("api.index.time.time", return_value=NOW):
            me = index.get_me(sign_init_data(STUDENT_ID))
        self.assertEqual(me["role"], "student")
        sql = "\n".join(state.sql())
        self.assertIn("ADD COLUMN IF NOT EXISTS can_manage_online_exams", sql)
        self.assertLess(
            sql.index("ADD COLUMN IF NOT EXISTS"),
            sql.index("FROM admins WHERE user_id"))
        self.assertTrue(index._admin_permission_schema_ready)

    def test_ensure_column_runs_once(self):
        state = FakeState()
        with patch("api.index.PooledConn", pooled(state)):
            index._ensure_admin_permission_schema()
            index._ensure_admin_permission_schema()
        alters = [q for q in state.sql() if "ADD COLUMN" in q]
        self.assertEqual(len(alters), 1)

    def test_home_html_strong_cache_busting(self):
        response = index.serve_home()
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertIn("must-revalidate", response.headers["cache-control"])


class GlassSelectorTests(unittest.TestCase):
    def test_no_native_radio_anywhere(self):
        self.assertNotIn('<input type="radio"', HTML)

    def test_lecture_is_single_unified_glass_chooser(self):
        self.assertIn('id="examSetupSectionSelect"', HTML)
        self.assertIn('onchange="selectExamSection(this.value)"', HTML)
        self.assertIn("enhanceAllGlassSelects(box)", HTML)
        self.assertIn("جميع المحاضرات والعناوين", HTML)

    def test_categories_glass_multi_all_checked_by_default(self):
        self.assertIn("جميع التصنيفات محددة تلقائيًا", HTML)
        # User setup categories: checked unless admin-excluded.
        self.assertIn('${category.excluded ? "disabled" : "checked"}', HTML)
        self.assertIn('id="examChooserCategories"', HTML)
        self.assertIn("updateExamPreviewCount()", HTML)

    def test_glass_choice_hides_native_input_and_shows_check(self):
        self.assertIn(".glass-choice > input[type=\"checkbox\"]", HTML)
        self.assertIn("opacity: 0", HTML)
        self.assertIn(".glass-choice:has(> input:checked)::after", HTML)
        self.assertIn('content: "✓"', HTML)
        # Every non-switch choice label uses the glass pill.
        for marker in (
            'class="select-q-item glass-choice"',
            'class="question-picker-row glass-choice',
            'class="glass-choice glass-choice-inline"',
            'class="glass-choice ${className}"',
        ):
            self.assertIn(marker, HTML)


class BotCommandsTests(unittest.TestCase):
    def test_publish_covers_scopes_and_languages_and_verifies_app(self):
        bot = AsyncMock()
        bot.set_my_commands = AsyncMock(return_value=True)
        bot.get_my_commands = AsyncMock(return_value=index._bot_commands())
        stored = asyncio.run(index._publish_bot_commands(bot))
        self.assertIn("app", [c.command for c in stored])
        # 4 scopes x 3 languages.
        self.assertEqual(bot.set_my_commands.await_count, 12)
        scopes = {type(call.kwargs["scope"]).__name__
                  for call in bot.set_my_commands.await_args_list}
        self.assertEqual(scopes, {
            "BotCommandScopeDefault",
            "BotCommandScopeAllPrivateChats",
            "BotCommandScopeAllGroupChats",
            "BotCommandScopeAllChatAdministrators",
        })
        languages = {call.kwargs["language_code"]
                     for call in bot.set_my_commands.await_args_list}
        self.assertEqual(languages, {None, "ar", "en"})
        app_cmd = next(c for c in index._bot_commands() if c.command == "app")
        self.assertEqual(app_cmd.description, "فتح الاختبارات الإلكترونية")

    def test_publish_failure_propagates_not_swallowed(self):
        bot = AsyncMock()
        bot.set_my_commands = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            asyncio.run(index._publish_bot_commands(bot))


class PdfFingerprintTests(unittest.TestCase):
    def test_batched_rendering_keeps_pages_and_text(self):
        from api.pdf_bank_exporter import build_bank_pdf_bytes
        questions = [{
            "question": f"Question {i}: which structure is responsible?",
            "options": ["Alpha", "Beta", "Gamma", "Delta"],
            "correct_idx": i % 4,
            "explanation": "Detailed explanation of the correct answer.",
            "category": "Final 2026",
        } for i in range(20)]
        pdf = build_bank_pdf_bytes("Bank", questions, solved=True)
        import pymupdf
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            self.assertGreater(len(doc), 1)
            text = "".join(page.get_text() for page in doc)
            self.assertIn("Question 0", text)
            digest = hashlib.sha256(
                b"".join(page.get_pixmap(dpi=40).tobytes("png")
                         for page in doc)).hexdigest()
        self.assertEqual(len(digest), 64)


if __name__ == "__main__":
    unittest.main()


class ExamFlowFixTests(unittest.TestCase):
    def test_instant_feedback_reveal_always(self):
        self.assertIn('reveal=(exam.get("explanation_mode") == "after_question")', pathlib.Path("api/index.py").read_text(encoding="utf-8"))
        self.assertIn("celebrateCorrectAnswer()", HTML)
        self.assertIn("feedback: { correct, correct_index: question.correct_index", HTML)

    def test_written_reveal_no_textarea(self):
        self.assertNotIn('id="examWrittenInput"', HTML)
        self.assertIn("عرض الإجابة", HTML)
        self.assertIn("revealWrittenAnswer()", HTML)
        self.assertIn("الإجابة النموذجية", HTML)

    def test_start_payload_not_duplicated_and_rows_cached(self):
        src = pathlib.Path("api/index.py").read_text(encoding="utf-8")
        self.assertNotIn('return {**attempt, "attempt": attempt}', src)
        self.assertIn("_exam_rows_cache", src)
