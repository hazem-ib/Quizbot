"""Regression tests for the Dec 2026 bug-audit fix pass.

Each test pins a specific audit finding so it cannot silently regress.
Frontend checks are static (the Mini App is a single HTML file with no JS
test runner); behavioural JS checks were done with a Node harness during
the fix pass.
"""

import math
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

import api.index as index_module
from api.index import (
    BatchPublishReq,
    app,
    list_templates,
    _csv_safe_cell,
    _parse_owner_id_value,
    remove_admin,
)
from api.pdf_bank_exporter import _safe_float, build_bank_pdf_bytes

REPO_ROOT = Path(__file__).resolve().parent.parent


class CsvFormulaInjectionTests(unittest.TestCase):
    def test_formula_cells_are_escaped(self):
        for value in ("=2+2", "+cmd", "-cmd", "@SUM(A1)", "  =2+2", "\t=2+2", "\r=2+2"):
            self.assertTrue(_csv_safe_cell(value).startswith("'"), value)

    def test_normal_cells_unchanged(self):
        self.assertEqual(_csv_safe_cell("What is 2+2?"), "What is 2+2?")
        self.assertEqual(_csv_safe_cell(0), "0")
        self.assertEqual(_csv_safe_cell(None), "")


class OwnerIdParsingTests(unittest.TestCase):
    def test_valid_values(self):
        self.assertEqual(_parse_owner_id_value("12345"), 12345)
        self.assertEqual(_parse_owner_id_value(12345), 12345)

    def test_invalid_values_do_not_crash(self):
        for value in (None, "", "abc", "12.5", 0, -7, object()):
            self.assertIsNone(_parse_owner_id_value(value), repr(value))


class BatchPublishBoundsTests(unittest.TestCase):
    def _req(self, **overrides):
        payload = {"question_ids": [1], "target_type": "group"}
        payload.update(overrides)
        return BatchPublishReq(**payload)

    def test_valid_request(self):
        req = self._req(delay_sec=2.5, open_period=60)
        self.assertEqual(req.open_period, 60)

    def test_unbounded_values_rejected(self):
        for overrides in (
            {"question_ids": []},
            {"question_ids": list(range(501))},
            {"delay_sec": -1},
            {"delay_sec": 3600},
            {"delay_sec": math.inf},
            {"delay_sec": math.nan},
            {"open_period": 1},
            {"open_period": 100000},
            {"limit_count": 0},
        ):
            with self.assertRaises(ValidationError, msg=str(overrides)):
                self._req(**overrides)


class _Cursor:
    rowcount = 1

    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        pass

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor(self.row)

    def commit(self):
        pass


class RemoveAdminTests(unittest.TestCase):
    def test_delegated_manager_cannot_remove_fellow_manager(self):
        actor = {"role": "admin", "user_id": 200, "can_manage_admins": True}
        with (
            patch("api.index.verify_actor", return_value=actor),
            patch("api.index.get_owner_id", return_value=100),
            patch(
                "api.index.PooledConn",
                return_value=_Connection(("Other manager", "مشرف", True)),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                remove_admin(300, "valid")

        self.assertEqual(raised.exception.status_code, 403)


class PdfExporterRobustnessTests(unittest.TestCase):
    def test_safe_float_defaults_and_clamps(self):
        self.assertEqual(_safe_float("abc", 12.0), 12.0)
        self.assertEqual(_safe_float(None, 12.0), 12.0)
        self.assertEqual(_safe_float(float("nan"), 12.0), 12.0)
        self.assertEqual(_safe_float(float("inf"), 12.0), 12.0)
        self.assertEqual(_safe_float(999.0, 12.0, lo=8.0, hi=20.0), 20.0)
        self.assertEqual(_safe_float("14.5", 12.0), 14.5)

    def test_garbage_settings_do_not_crash_export(self):
        pdf = build_bank_pdf_bytes(
            "Bank",
            [{"question": "Q?", "options": ["A", "B"], "correct_idx": 0}],
            solved=True,
            settings={"body_font": "abc", "sec_font_size": None, "gap": [1, 2]},
        )
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_adjacent_section_titles_and_tall_card_survive(self):
        import fitz  # PyMuPDF, already a project dependency

        long_question = " ".join(["word"] * 3000) + " TAILMARKER"
        pdf = build_bank_pdf_bytes(
            "Bank",
            [
                {"q_type": "title", "question": "Section Alpha"},
                {"q_type": "title", "question": "Section Beta"},
                {
                    "question": long_question,
                    "options": ["A", "B"],
                    "correct_idx": 1,
                    "explanation": "Because reasons.",
                },
            ],
            solved=True,
        )
        doc = fitz.open(stream=pdf, filetype="pdf")
        text = "\n".join(page.get_text() for page in doc)
        self.assertIn("Section Alpha", text)
        self.assertIn("Section Beta", text)
        self.assertIn("TAILMARKER", text)
        self.assertGreater(len(doc), 1)

    def test_bundled_arabic_font_present(self):
        # Fonts ship as base64-encoded subsets (text-only repo, no download
        # step at deploy time); each must decode to a real TrueType font.
        import base64

        fonts = REPO_ROOT / "api" / "fonts"
        for name in ("Amiri-Regular.ttf.b64", "Amiri-Bold.ttf.b64"):
            path = fonts / name
            self.assertTrue(path.is_file(), name)
            data = base64.b64decode(path.read_bytes())
            self.assertEqual(data[:4], b"\x00\x01\x00\x00", name)
        self.assertTrue((fonts / "LICENSE-Amiri-OFL.txt").is_file())


class FrontendStaticRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (REPO_ROOT / "public" / "index.html").read_text(encoding="utf-8")

    def test_liquid_glass_chooser_replaces_native_select_popup(self):
        # One custom Liquid Glass popup on every device: native select
        # popups are glass on iOS but the plain picker on Android.
        # Every select (incl. dynamically rendered ones) is enhanced,
        # the native element stays as data source, and change events
        # are dispatched so existing handlers keep working.
        self.assertIn("initGlassChoosers", self.html)
        self.assertIn("enhanceAllGlassSelects", self.html)
        self.assertIn("glass-select-native", self.html)
        self.assertIn("glass-chooser-backdrop", self.html)
        self.assertIn("--glass-blur: blur(28px) saturate(160%)", self.html)  # dock material
        self.assertIn('new Event("change", { bubbles: true })', self.html)
        self.assertIn("glass-chooser-search", self.html)
        self.assertIn('node.tagName === "SELECT"', self.html)

    def test_no_sound_effects_at_all(self):
        # Owner request: no general sounds and no on/off toggle; the
        # only exception (2026-12-19) is the short correct/wrong
        # answer sound in the exam runner.
        self.assertIn("playExamAnswerSound", self.html)
        for needle in ("playSound",
                       "ensureAudioContext", "quizbot_sound_enabled",
                       "soundToggleBtn", "toggleSoundEffects"):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, self.html)

    def test_question_list_appends_without_spacer_void(self):
        # Regression: the old sliding window used a huge bottom spacer,
        # leaving a black void and only the first 36 questions reachable.
        self.assertIn("IntersectionObserver", self.html)
        self.assertIn("appendNextChunk", self.html)
        self.assertNotIn("SW_MAX_ITEMS", self.html)
        self.assertNotIn("slideDown", self.html)

    def test_telegram_vertical_swipes_disabled(self):
        self.assertIn("disableVerticalSwipes", self.html)
        self.assertIn("viewport-fit=cover", self.html)

    def test_nav_dock_tracks_visible_viewport_without_locking_zoom(self):
        # Regression: zoomed out / sheet not full height, the fixed
        # bottom dock anchored to the taller layout viewport and was
        # clipped below the visible edge. It must follow the visible
        # viewport, and pinch zoom must stay enabled.
        self.assertNotIn("user-scalable=no", self.html)
        self.assertNotIn("maximum-scale", self.html)
        self.assertIn("window.visualViewport", self.html)
        self.assertIn("--nav-bottom-offset", self.html)
        self.assertIn("tg.viewportHeight", self.html)
        # Layout must not be driven by the full/stable height.
        self.assertNotIn("--tg-viewport-stable-height", self.html)

    def test_skeleton_loading_cards_with_shimmer(self):
        # Darker card placeholders with a shiny sweep, shown while
        # lists load; reduced-motion disables the sweep.
        self.assertIn(".skeleton-card", self.html)
        self.assertIn("@keyframes skeletonShimmer", self.html)
        self.assertIn("skeletonCardsHtml", self.html)
        self.assertIn("showSkeletonIfEmpty", self.html)
        self.assertIn('aria-label="جارٍ التحميل"', self.html)
        self.assertIn(".skeleton-card::after { animation: none; }", self.html)
        # Main loaders use skeletons instead of loading text.
        # Only as an i18n dictionary key, never as a loader label.
        self.assertLessEqual(self.html.count("جارٍ تحميل أسئلة البنك..."), 1)
        self.assertGreaterEqual(self.html.count("showSkeletonIfEmpty(list"), 5)

    def test_apple_font_stack_and_bold_typography(self):
        self.assertIn('--font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Arabic"', self.html)
        self.assertIn('--font-display: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Arabic"', self.html)
        self.assertIn("font-family: var(--font-sans);", self.html)
        self.assertIn("button, input, select, textarea { font: inherit; font-weight: 600; }", self.html)
        # Zoom stays enabled.
        self.assertNotIn("user-scalable=no", self.html)
        self.assertNotIn("maximum-scale", self.html)

    def test_auth_loading_screen_matches_theme(self):
        self.assertIn('class="auth-card"', self.html)
        self.assertIn('id="authStepIdentity"', self.html)
        self.assertIn('id="authStepAdmin"', self.html)
        self.assertIn('id="authRetryBtn"', self.html)
        self.assertIn("function retryAuth()", self.html)
        self.assertIn("auth-success", self.html)
        # Old off-theme blue gradient/orbit loader is gone.
        self.assertNotIn("auth-loader-orbit", self.html)
        self.assertNotIn("#15243b", self.html)

    def test_esc_html_keeps_zero(self):
        self.assertIn("if (str === null || str === undefined) return \"\";", self.html)

    def test_error_handler_is_not_unconditionally_full_screen(self):
        self.assertIn("__quizbotAuthDone", self.html)
        self.assertIn("runtimeErrorBanner", self.html)


class TemplatesRouteRegressionTests(unittest.TestCase):
    def test_templates_route_is_list_templates_without_required_query(self):
        # Regression: route decorators were once placed on the
        # _can_modify_template helper, so FastAPI demanded a
        # ?created_by= query parameter and the Mini App failed to load.
        routes = [r for r in app.routes if getattr(r, "path", "") in ("/api/templates", "/templates")
                  and "GET" in (getattr(r, "methods", None) or set())]
        self.assertEqual(len(routes), 2)
        for route in routes:
            self.assertIs(route.endpoint, list_templates)
            required_query = [p.name for p in route.dependant.query_params if p.required]
            self.assertEqual(required_query, [])


class StartCommandResilienceTests(unittest.TestCase):
    def test_dedupe_only_consumes_update_after_completion(self):
        # Regression: /start vanished silently because the update was
        # marked processed before handling; a failed/slow first attempt
        # was acked and Telegram never retried.
        uid = 987654321
        index_module._release_telegram_update(uid)
        index_module._processed_update_ids.pop(uid, None)
        self.assertEqual(index_module._claim_telegram_update(uid), "new")
        self.assertEqual(index_module._claim_telegram_update(uid), "in_progress")
        index_module._release_telegram_update(uid)
        self.assertEqual(index_module._claim_telegram_update(uid), "new")
        index_module._complete_telegram_update(uid)
        self.assertEqual(index_module._claim_telegram_update(uid), "duplicate")
        index_module._processed_update_ids.pop(uid, None)

    def test_bot_error_handler_registered_and_start_has_fallbacks(self):
        src = (REPO_ROOT / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("application.add_error_handler(_bot_error_handler)", src)
        self.assertIn("start catalog failed during /start", src)
        self.assertIn("rich /start reply failed; sending plain fallback", src)


class ChooserMatchesDockGlassTests(unittest.TestCase):
    def test_chooser_and_dock_share_glass_material(self):
        html = (REPO_ROOT / "public" / "index.html").read_text(encoding="utf-8")
        # One shared material definition used by both surfaces.
        self.assertIn("--glass-bg: rgba(30, 31, 36, 0.78)", html)
        self.assertGreaterEqual(html.count("background: var(--glass-bg)"), 2)
        self.assertGreaterEqual(html.count("backdrop-filter: var(--glass-blur)"), 2)
        self.assertIn("background: var(--glass-lens)", html)
        # No opaque flat-grey chooser background.
        self.assertNotIn("rgba(34, 36, 44, .58)", html)

    def test_ios27_polish_keeps_bot_colours_and_capsule_buttons(self):
        # iOS/iPadOS 27 dark polish is design-only: the bot's own colours
        # stay exact, decorative yellow/pale-periwinkle are gone, green is
        # kept only for correct-answer semantics, buttons are capsules and
        # icons are filled (SF Symbols style), not thin outlines.
        html = (REPO_ROOT / "public" / "index.html").read_text(encoding="utf-8")
        css = html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertIn("--bg: #000000;", css)
        self.assertIn("--surface: #1c1c1e;", css)
        self.assertIn("--accent: #0a84ff;", css)
        self.assertIn("--radius-btn: 999px;", css)
        self.assertIn("linear-gradient(180deg, #2f9bff, #0a84ff)", css)
        self.assertNotIn("#9abaff", css)   # old pale periwinkle accent
        self.assertNotIn("#ffd60a", css)   # decorative yellow
        self.assertNotIn("255,214,10", css.replace(" ", ""))
        self.assertIn(".opt-item.correct", css)
        self.assertIn("rgba(48, 209, 88, .16)", css)  # correct = iOS green
        self.assertIn(".ico { width: 19px; height: 19px; fill: currentColor;", css)
        self.assertNotIn("stroke-width: 1.9", css)
        # No coloured glow halos around buttons/cards/icons (owner feedback
        # on device): every box-shadow is neutral black/white or the shared
        # glass material; selection shows via thin blue border + soft fill.
        for shadow in re.findall(r"box-shadow:\s*([^;]+);", css):
            self.assertNotIn("132, 255", shadow)
            self.assertNotIn("132,255", shadow)
        self.assertIn(".cat-chip.selected", css)
        self.assertIn("border-color: var(--accent)", css)


if __name__ == "__main__":
    unittest.main()
