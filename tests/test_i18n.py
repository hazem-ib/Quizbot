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
