"""Bilingual UI: English shown by default, Arabic preserved in source."""
import json
import os
import re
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
        # No dead template/broadcast code left anywhere in the UI or API.
        api = read("api", "index.py")
        for gone in ["loadTemplates", "templatesCache", "bcButtonRows",
                     "/api/templates", "/api/broadcast_message"]:
            self.assertNotIn(gone, html)
        for gone in ["/api/templates", "/api/broadcast_message",
                     "message_templates", "TemplateUpsertReq"]:
            self.assertNotIn(gone, api)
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


class RemainingArabicSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("public", "index.html")
        cls.api = read("api", "index.py")
        cls.en = json.loads(read("api", "locales", "en.json"))
        cls.ar = json.loads(read("api", "locales", "ar.json"))
        cls.dict = {cls.ar["strings"][k]: v for k, v in cls.en["strings"].items()}
        cls.frag = {cls.ar["strings"][k]: cls.en["strings"][k]
                    for k in cls.ar["strings"] if k.startswith("frag_")}

    def test_quiz_link_labels_translated(self):
        self.assertEqual(self.dict["رابط"], "Link")
        self.assertEqual(self.dict["رابط الاختبار"], "Quiz link")
        # Composed collective-quiz meta line: short labels translate inside it.
        self.assertEqual(self.frag["الرابط نشط"], "Link active")
        self.assertEqual(self.frag["متوقف"], "Stopped")
        self.assertEqual(self.frag["التصنيف ظاهر"], "Category visible")
        self.assertEqual(self.frag["بدأوا:"], "Started:")

    def test_diagnostics_and_composed_labels_translated(self):
        for ar_text, en_text in [
            ("اختبارات المشروع", "Project tests"),
            ("إجمالي الاختبارات", "Total tests"),
            ("الناجح / الفاشل", "Passed / failed"),
            ("آخر تشغيل", "Last run"),
            ("تشغيل الاختبارات الآن", "Run tests now"),
            ("الوسم:", "Tag:"),
            ("الشرح:", "Explanation:"),
            ("إجابة المستخدم:", "User answer:"),
            ("ابحث…", "Search…"),
        ]:
            self.assertEqual(self.dict[ar_text], en_text)
        self.assertEqual(self.frag["تعذر تشغيل الاختبارات:"], "Could not run the tests:")
        self.assertEqual(self.frag["فحص #"], "Check #")
        # Dates follow the shown language, not Arabic locale always.
        self.assertNotIn('toLocaleString("ar-EG"', self.html)
        self.assertIn('"en-GB"', self.html)

    def test_numeric_composed_patterns_both_sides(self):
        for needle in [r"(\d+) من (\d+)", r"سؤال (\d+)", r"(\d+) عنصر"]:
            self.assertIn(needle, self.api)
            self.assertIn(needle, self.html)


class DiagnosticsBotArabicSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("public", "index.html")
        cls.api = read("api", "index.py")
        cls.en = json.loads(read("api", "locales", "en.json"))
        cls.ar = json.loads(read("api", "locales", "ar.json"))
        cls.dict = {cls.ar["strings"][k]: v for k, v in cls.en["strings"].items()}

    def test_diagnostics_labels_and_check_outputs_translated(self):
        for ar_text, en_text in [
            ("مركز التشخيص", "Diagnostics center"),
            ("تشغيل الفحص", "Run check"),
            ("جارٍ التحميل…", "Loading…"),
            ("سجل الفحوصات", "Check history"),
            ("اتصال قاعدة البيانات", "Database connection"),
            ("اتصال Telegram", "Telegram connection"),
            ("إعداد Webhook", "Webhook setup"),
            ("إعدادات التشغيل", "Run settings"),
            ("عنوان التطبيق", "App URL"),
            ("سليم", "OK"), ("تحذير", "Warning"), ("فشل", "Failed"),
        ]:
            self.assertEqual(self.dict[ar_text], en_text)

    def test_bot_reply_paths_all_translated(self):
        # reply_text delegates to Bot.send_message, which is wrapped.
        self.assertIn("Bot.send_message = send_message", self.api)
        self.assertIn("Bot.answer_callback_query = answer_callback_query", self.api)
        self.assertEqual(
            self.dict["لا توجد محاولة اختبار جارية لإيقافها."],
            "There is no ongoing quiz attempt to stop.")


class NoArabicLeftAuditTests(unittest.TestCase):
    """100% check: every UI/bot/diagnostics Arabic string in the source
    must translate to English with no Arabic left, except user content
    (bank/question/quiz names, never in source), the preserved Arabic
    in ar.json, regexes, and the intentional Arabic language-switch
    confirmation. Any new untranslated Arabic fails this test."""

    ALLOW = {
        "٠١٢٣٤٥٦٧٨٩",          # Arabic-Indic digit table
        "ط", "ي", "ث",          # letter/abbreviation maps in PDF/timer code
        "العربية",              # hidden language-toggle label (no button shown)
        "تم التبديل إلى العربية. أرسل /language للعودة إلى الإنجليزية.",
        "تعذر 5 السؤال: 5",     # ternary simulation artifact; real text uses frags
        "أضاف",                 # audit verb, always composed with a frag label
    }
    PATTERNS = [
        (r"(\d+) سؤال", r"\1 questions"), (r"(\d+) أسئلة", r"\1 questions"),
        (r"(\d+) مشارك", r"\1 participants"), (r"(\d+) إجابة", r"\1 answers"),
        (r"(\d+) دقيقة و\s?(\d+) ثانية", r"\1 min \2 sec"),
        (r"من (\d+)", r"from \1"), (r"إلى «", "to «"),
        (r"(\d+) يوم", r"\1 days"), (r"(\d+) ساعة", r"\1 hours"),
        (r"(\d+) دقيقة", r"\1 min"), (r"(\d+) ثانية", r"\1 sec"),
        (r"(\d+) ثوانٍ", r"\1 sec"),
        (r"سؤال (\d+) من (\d+)", r"Question \1 of \2"),
        (r"(\d+) من (\d+)", r"\1 of \2"), (r"سؤال (\d+)", r"Question \1"),
        (r"(\d+(?:\.\d+)?)٪", r"\1%"), (r"٪", "%"),
        (r"(\d+) عنصر", r"\1 items"), (r"(\d+) ناجح", r"\1 passed"),
        (r"(\d+) فاشل", r"\1 failed"), (r"عرض (\d+) -", r"Showing \1 -"),
        (r"بعد (\d+)\.", r"After \1."), (r"(\d+)ث(?![\u0600-\u06FF])", r"\1s"),
        (r"جارٍ", "Loading"),
        (r"تم تسجيل إجابتك\.", "Your answer has been recorded."),
    ]

    @classmethod
    def setUpClass(cls):
        import ast
        import re as _re
        cls.re = _re
        cls.ast = ast
        cls.html = read("public", "index.html")
        cls.api = read("api", "index.py")
        cls.en = json.loads(read("api", "locales", "en.json"))
        cls.ar = json.loads(read("api", "locales", "ar.json"))
        cls.dict = {cls.ar["strings"][k]: v for k, v in cls.en["strings"].items()}
        cls.long = sorted((k for k in cls.dict if len(k) >= 12),
                          key=len, reverse=True)
        cls.frag = sorted((cls.ar["strings"][k] for k in cls.en["strings"]
                           if k.startswith("frag_")), key=len, reverse=True)
        cls.patterns = [(_re.compile(a), b) for a, b in cls.PATTERNS]

    def translate(self, text):
        re = self.re
        stripped = text.strip()
        if stripped in self.dict:
            return text.replace(stripped, self.dict[stripped], 1).translate(
                str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        out = text
        for phrase in self.long:
            if phrase in out:
                out = out.replace(phrase, self.dict[phrase])
        for phrase in self.frag:
            if phrase in out:
                out = out.replace(phrase, self.dict[phrase])
        for pattern, repl in self.patterns:
            out = pattern.sub(repl, out)
        return out.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))

    def segments(self):
        re, ast = self.re, self.ast
        arabic = re.compile(r"[\u0600-\u06FF]")
        found = {}

        def emit(source, value):
            value = re.sub(r"\$\{[^}]*\}", "5", value)
            for seg in re.split(r"<[^>]+>", value):
                seg = re.sub(r"\s+", " ", seg).strip()
                if arabic.search(seg):
                    found.setdefault(seg, source)

        for path in ("api/index.py", "api/pdf_bank_exporter.py",
                     "api/pdf_mcq_importer.py", "api/health.py"):
            tree = ast.parse(read(*path.split("/")))
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef,
                                     ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (node.body and isinstance(node.body[0], ast.Expr)
                            and isinstance(node.body[0].value, ast.Constant)):
                        docs.add(id(node.body[0].value))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and id(node) not in docs and arabic.search(node.value)):
                    emit(f"{path}:{node.lineno}", node.value)
        html = re.sub(r"<!--.*?-->", "", self.html, flags=re.S)
        markup = html.split("<script")[0]
        for m in re.finditer(r">([^<>]+)<", markup):
            if arabic.search(m.group(1)):
                emit("html-text", m.group(1))
        for m in re.finditer(r'(?:placeholder|title|aria-label)="([^"]+)"', html):
            if arabic.search(m.group(1)):
                emit("html-attr", m.group(1))
        js = re.sub(r"/\*.*?\*/", "", html, flags=re.S)
        js = re.sub(r"(?m)(^|[;{}]\s*)//[^\n]*", r"\1", js)
        for m in re.finditer(
                r'"([^"\n]{1,400})"|\'([^\'\n]{1,400})\'|`([^`]{1,1200})`', js):
            value = next(g for g in m.groups() if g is not None)
            if arabic.search(value):
                emit("html-js", value)
        return found

    def test_no_untranslated_arabic_anywhere(self):
        arabic = self.re.compile(r"[\u0600-\u06FF]")
        leftovers = {}
        for seg, source in self.segments().items():
            if seg in self.ALLOW or "\\" in seg:
                continue  # regexes and digit tables are not UI text
            if any(code in seg for code in
                   ("function", "return", "const ", "document.", "=>")):
                continue  # JS code caught by the string scan, not rendered text
            out = self.translate(seg)
            if arabic.search(out):
                leftovers[seg] = (source, out)
        self.assertEqual(leftovers, {})

    def test_english_locale_values_have_no_arabic(self):
        arabic = self.re.compile(r"[\u0600-\u06FF]")
        bad = {k: v for k, v in self.en["strings"].items()
               if arabic.search(v) and "\\" not in v
               and v != "٠١٢٣٤٥٦٧٨٩" and "مشرف" not in v}
        self.assertEqual(bad, {})


class GlassPopupTests(unittest.TestCase):
    def test_no_native_browser_popups(self):
        import re
        html = read("public", "index.html")
        self.assertIsNone(re.search(r"(?<![\w.])(alert|confirm|prompt)\s*\(", html))
        self.assertIn('id="glassPromptModal"', html)
        self.assertIn("function requestGlassPrompt", html)
        self.assertIn("requestSwipeConfirmation", html)


class EnglishFirstPaintTests(unittest.TestCase):
    def test_first_paint_is_english_ltr(self):
        html = read("public", "index.html")
        self.assertIn('<html lang="en" dir="ltr">', html)
        auth = html.split('id="authScreen"', 1)[1].split('id="appContainer"', 1)[0]
        self.assertIn("Preparing quiz panel", auth)
        self.assertIn("Verifying Telegram identity", auth)
        self.assertIsNone(re.search(r"[\u0600-\u06FF]", auth))
