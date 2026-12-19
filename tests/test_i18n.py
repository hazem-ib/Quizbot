"""Bilingual UI: English shown by default, Arabic preserved in source."""
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class I18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("public", "index.html")
        cls.api = read("api", "index.py")
        cls.pdf = read("api", "pdf_bank_exporter.py")
        cls.en = json.loads(read("api", "locales", "en.json"))
        cls.ar = json.loads(read("api", "locales", "ar.json"))
        cls.dict = {cls.ar["strings"][k]: v for k, v in cls.en["strings"].items()}

    def test_dictionary_is_substantial_and_english(self):
        self.assertGreater(len(self.dict), 1000)
        self.assertEqual(self.dict["الأسئلة المحفوظة"], "Saved Questions")
        self.assertEqual(self.dict["الاختبارات"], "Exams")

    def test_language_files_only_en_and_ar_same_keys(self):
        folder = os.path.join(ROOT, "api", "locales")
        files = sorted(f for f in os.listdir(folder) if f.endswith(".json"))
        self.assertEqual(files, ["ar.json", "en.json"])
        self.assertEqual(set(self.en["strings"]), set(self.ar["strings"]))
        self.assertEqual(self.en["_meta"], {"code": "en", "name": "English", "dir": "ltr"})
        self.assertEqual(self.ar["_meta"]["dir"], "rtl")
        # Server discovers locale files and injects them into the page;
        # the HTML carries no embedded dictionary copy.
        self.assertIn('def _load_locales():', self.api)
        self.assertIn('/*__QUIZBOT_LOCALES__*/null', self.api)
        self.assertIn('var LOCALES = /*__QUIZBOT_LOCALES__*/null;', self.html)
        self.assertNotIn('var DICT = {"', self.html)

    def test_english_default_no_language_button(self):
        self.assertIn("Bilingual UI: English by default", self.html)
        self.assertIn('var lang = "en";', self.html)
        self.assertNotIn('id="langToggleBtn"', self.html)
        self.assertIn('document.documentElement.dir = lang === "ar" ? "rtl" : "ltr"',
                      self.html)

    def test_arabic_preserved_in_source(self):
        # Arabic copy stays in markup/code so it can be re-enabled later.
        self.assertIn("الأسئلة المحفوظة", self.html)
        self.assertIn("الدخول كزائر", self.html)
        self.assertIn("فتح الاختبارات الإلكترونية", self.api)

    def test_bot_commands_english_default_arabic_kept(self):
        self.assertIn('BotCommand("app", "Open the online exams")', self.api)
        self.assertIn('BotCommand("app", "فتح الاختبارات الإلكترونية")', self.api)
        self.assertIn("_install_bot_translation()", self.api)
        self.assertIn('def _get_user_lang', self.api)

    def test_pdf_follows_language(self):
        self.assertIn('"Saved Questions"', self.api)
        self.assertIn('cfg.setdefault("lang"', self.api)
        self.assertIn('pdf_lang == "ar"', self.pdf)
        self.assertIn('"Table of Contents"', self.pdf)
        self.assertIn('lang: window.__quizbotLang || "en"', self.html)
        self.assertIn('headers["X-Quizbot-Lang"]', self.html)

    def test_translation_helper(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "quizbot_api_i18n", os.path.join(ROOT, "api", "index.py"))
        # Importing the full app needs env/deps; instead check the helper
        # logic statically and via the dictionary.
        self.assertIn("def _tr_en(text):", self.api)
        self.assertIn("_I18N_LONG", self.api)
        self.assertIsNotNone(spec)


if __name__ == "__main__":
    unittest.main()


class DynamicFragmentI18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("public", "index.html")
        cls.api = read("api", "index.py")
        cls.en = json.loads(read("api", "locales", "en.json"))
        cls.ar = json.loads(read("api", "locales", "ar.json"))
        cls.dict = {cls.ar["strings"][k]: v for k, v in cls.en["strings"].items()}

    def test_back_to_admin_and_bank_details_translated(self):
        self.assertEqual(self.dict["العودة إلى صفحة الإدارة"], "Back to the admin page")
        self.assertEqual(self.dict["بواسطة:"], "By:")
        self.assertEqual(self.dict["عناوين:"], "Headings:")
        self.assertEqual(self.dict["مقالي:"], "Essay:")
        self.assertEqual(self.dict["المالك"], "Owner")
        # No corrupted template-literal fragments left in the dictionaries.
        for value in list(self.ar["strings"].values()) + list(self.en["strings"].values()):
            self.assertNotIn("`", value)

    def test_frag_labels_apply_inside_composed_text(self):
        self.assertIn('key.indexOf("frag_") === 0', self.html)
        self.assertIn("_I18N_FRAG", self.api)
        frag = {self.ar["strings"][k]: self.en["strings"][k]
                for k in self.ar["strings"] if k.startswith("frag_")}
        self.assertGreater(len(frag), 100)
        composed = "بواسطة: المالك • اختيار من متعدد: 1406 | مقالي: 754 | عناوين: 45"
        for ar_text in sorted(frag, key=len, reverse=True):
            composed = composed.replace(ar_text, frag[ar_text])
        composed = composed.replace("اختيار من متعدد", self.dict["اختيار من متعدد"])
        self.assertEqual(
            composed,
            "By: Owner • Multiple choice: 1406 | Essay: 754 | Headings: 45")

    def test_slider_labels_never_ellipsised(self):
        self.assertNotIn(".nav-item span { max-width: 100%; overflow: hidden; text-overflow: ellipsis;",
                         self.html)
        self.assertNotIn(".exam-pane-item span { max-width:100%; overflow:hidden; text-overflow:ellipsis;",
                         self.html)
        self.assertIn("overflow-wrap: break-word; text-align: center;", self.html)
        self.assertIn("font-size:clamp(.68rem,3.4vw,.78rem)", self.html)


class CollectiveBreakdownRemovedTests(unittest.TestCase):
    def test_lecture_category_breakdown_block_removed_selection_kept(self):
        html = read("public", "index.html")
        self.assertNotIn("cqQuestionBreakdown", html)
        self.assertIn('id="cqSelectedCount"', html)
        self.assertIn("function updateCollectiveSelectionSummary()", html)
        self.assertIn('id="cqQuestionsList"', html)


class CollectiveOrderPanelRemovedTests(unittest.TestCase):
    def test_order_panel_removed_default_order_kept(self):
        html = read("public", "index.html")
        self.assertNotIn('id="cqQuestionOrderList"', html)
        self.assertNotIn('id="cqOrderCount"', html)
        # Order state still maintained and sent to the server.
        self.assertIn("collectiveQuestionOrder.push(question.id)", html)
        self.assertIn("question_ids: questionIds", html)


class CollectiveHintBoxesRemovedTests(unittest.TestCase):
    def test_written_question_hint_boxes_removed(self):
        html = read("public", "index.html")
        self.assertNotIn("السؤال المقالي يظهر كسؤال Quiz عادي", html)
        self.assertNotIn("في الأسئلة المقالية، يقيّم المشارك إجابته بنفسه", html)


class GeneralExplanationSweepTests(unittest.TestCase):
    def test_general_explanation_boxes_removed_site_wide(self):
        html = read("public", "index.html")
        for gone in [
            "يستخرج المحتوى النصي من ملف PDF",
            "يدعم ملفات CSV المنظمة",
            "أضف البوت كمشرف في القناة",
            "الاختبار الجماعي يجعل لكل مشارك",
            "أنشئ اختباراً يُحل داخل التطبيق",
            "اختر اختبارًا لبدء التدريب",
            "أضف المشرف عبر معرّف حسابه",
            "يجب أن يكون الاسم جديداً",
            "مدة السؤال مستقلة عن مدة الاختبار",
        ]:
            self.assertNotIn(gone, html)
        # Necessary status/permission/statistics copy stays.
        self.assertIn('id="adminPermissionsOwnerHint"', html)
        self.assertIn('id="examPreviewCount"', html)


class PublishingSectionRemovedTests(unittest.TestCase):
    def test_publishing_templates_section_removed(self):
        html = read("public", "index.html")
        self.assertNotIn('id="tab-broadcast"', html)
        self.assertNotIn('data-tab="broadcast"', html)
        self.assertNotIn("مكتبة القوالب", html)
        # Quiz publishing and collective quizzes remain.
        self.assertIn('id="tab-publish"', html)
        self.assertIn('id="tab-collective-quizzes"', html)


class DiagnosticsAndButtonsTests(unittest.TestCase):
    def test_project_tests_in_diagnostics(self):
        html = read("public", "index.html")
        api = read("api", "index.py")
        self.assertIn('id="diagnosticProjectTests"', html)
        self.assertIn('id="runProjectTestsBtn"', html)
        self.assertIn("/api/system/diagnostics/tests/run", api)
        self.assertIn("test_results.json", api)
        results = json.loads(read("api", "test_results.json"))
        self.assertGreater(results["total"], 700)
        self.assertIn("failed_tests", results)

    def test_buttons_rounded_rectangles_no_word_breaking(self):
        html = read("public", "index.html")
        self.assertIn("border-radius: 16px;", html)
        self.assertIn("overflow-wrap: normal; word-break: normal;", html)
        self.assertNotIn("overflow-wrap: anywhere; white-space: normal;", html)

    def test_history_written_and_shown_in_english(self):
        api = read("api", "index.py")
        self.assertIn("_tr_en(description)", api)
        self.assertIn('"description": _tr_en(r[5])', api)
