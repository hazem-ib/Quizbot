import pathlib, re, unittest
HTML = pathlib.Path("public/index.html").read_text(encoding="utf-8")
class ButtonSystemTests(unittest.TestCase):
    def test_unified_button_system_present(self):
        self.assertIn("Unified button system", HTML)
        self.assertIn("min-height: 50px", HTML)
        self.assertIn(".btn-sm", HTML)
        self.assertIn("min-height: 40px", HTML)
    def test_no_hover_lift_glitch(self):
        block = HTML.split("Unified button system",1)[1]
        self.assertIn(".btn:not(:disabled):hover { transform: none;", block)
    def test_double_tap_guard_and_button_type(self):
        self.assertIn("initButtonGuards", HTML)
        self.assertIn('setAttribute("type", "button")', HTML)
        self.assertIn("qaLastTap", HTML)
    def test_no_dialect_or_student_word(self):
        for w in ["طالب", "يا باشا", "عايز"]:
            self.assertNotIn(w, HTML)
    def test_all_onclick_handlers_defined(self):
        handlers=set(re.findall(r'onclick="([A-Za-z_$][\w$]*)\s*\(',HTML))
        defined=set(re.findall(r'(?:function\s+|window\.|const\s+|let\s+|var\s+)([A-Za-z_$][\w$]*)\s*(?:=\s*(?:async\s*)?\(|\()',HTML))
        self.assertEqual([], sorted(handlers-defined))
if __name__=="__main__": unittest.main()
