import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
H = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
API = (ROOT / "api" / "index.py").read_text(encoding="utf-8")


class SliderSwitchGlassTests(unittest.TestCase):
    def test_library_vendored_locally_no_cdn(self):
        lib = ROOT / "public" / "liquid-glass-1.4.1.min.js"
        self.assertTrue(lib.exists())
        text = lib.read_text(encoding="utf-8")
        self.assertIn("MIT License", text)
        self.assertIn("Copyright (c) 2026 millkivey", text)
        self.assertIn("Apache License 2.0", text)
        self.assertTrue((ROOT / "public" / "LICENSE-liquid-glass.txt").exists())
        self.assertIn('<script defer src="/liquid-glass-1.4.1.min.js"></script>', H)
        self.assertNotIn("cdn.jsdelivr.net/gh/millkivey", H)
        self.assertIn('@app.get("/liquid-glass-1.4.1.min.js")', API)

    def test_both_sliders_are_library_tabs_dark(self):
        self.assertEqual(H.count('data-glass="tabs"'), 2)
        self.assertIn('id="examPaneSlider" data-glass="tabs"', H)
        self.assertIn('id="navBar" data-glass="tabs"', H)
        self.assertIn("Project slider + switch only", H)
        self.assertIn("--glass-tone:dark", H)
        self.assertIn("--glass-accent:#3b9dff", H)
        self.assertIn(".nav-item.active,.exam-pane-item.active{color:#3b9dff}", H)
        self.assertIn(".nav-bar{padding:var(--sp-1);height:62px}", H)

    def test_switches_are_library_switches_green(self):
        self.assertIn("initGlassSwitches", H)
        self.assertIn('label.setAttribute("data-glass", "switch")', H)
        self.assertIn("--glass-accent:#34c759", H)
        self.assertIn(
            '.switch-row input[type="checkbox"]:checked{background:linear-gradient(180deg,#3ddc68',
            H,
        )

    def test_cards_are_dark_frosted_library_panels(self):
        self.assertIn("initGlassCards", H)
        self.assertIn('el.setAttribute("data-glass", "panel")', H)
        self.assertIn(".card,.profile-header,.auth-card{", H)
        self.assertIn("--glass-blur:8", H)
        self.assertIn("background:rgba(36,42,60,.78)", H)
        self.assertNotIn('data-glass="button"', H)

    def test_scope_limited_and_perf_lightened(self):
        self.assertIn("html.perf-mode .nav-bar", H)
        self.assertIn("--glass-drop-rainbow:0", H)
        self.assertIn(".nav-bar.is-scrollable{touch-action:pan-x!important}", H)

    def test_no_sitewide_duskyr(self):
        self.assertNotIn("duskyr", H.lower())


if __name__ == "__main__":
    unittest.main()
