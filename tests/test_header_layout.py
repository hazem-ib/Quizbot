import pathlib, unittest
HTML = pathlib.Path("public/index.html").read_text(encoding="utf-8")
class HeaderLayoutTests(unittest.TestCase):
    def test_full_name_is_not_truncated(self):
        self.assertIn(".user-identity { flex: 1 1 auto;", HTML)
        self.assertIn(".user-names { flex: 1 1 auto; min-width: 0; }", HTML)
        self.assertIn(".user-primary-name { font-size: 1rem; font-weight: 700; line-height: 1.3; white-space: normal; overflow: visible; overflow-wrap: anywhere; }", HTML)
        self.assertNotIn(".user-primary-name { font-size: 1rem; font-weight: 700; white-space: nowrap;", HTML)
    def test_visitor_button_is_compact(self):
        self.assertIn("#visitorModeBtn { min-height: 32px; padding: 5px 10px !important;", HTML)
        self.assertIn("#visitorModeBtn .ico { width: 15px; height: 15px; }", HTML)
        self.assertIn("@media (max-width: 480px)", HTML)
if __name__ == "__main__":
    unittest.main()
