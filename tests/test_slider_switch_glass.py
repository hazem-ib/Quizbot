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

    def test_visitor_slider_is_library_tabs_dark(self):
        # Both sliders are the same library control: the visitor
        # slider (three tabs) and the admin slider (four tabs:
        # Banks, Publish quizzes, Collective quizzes, Online
        # quizzes), neither scrolling. The remaining admin sections
        # live in the side drawer.
        self.assertEqual(H.count('data-glass="tabs"'), 2)
        self.assertIn('id="examPaneSlider" data-glass="tabs"', H)
        self.assertIn('<nav class="nav-bar" id="navBar" data-glass="tabs"', H)
        self.assertIn("#navBar .nav-item{flex:1 1 0;min-width:0;max-width:none", H)
        for tab in ("banks", "publish", "collective-quizzes", "exams"):
            self.assertIn(f'class="nav-item', H)
            self.assertIn(f'data-tab="{tab}"', H)
        self.assertIn('id="adminDrawer"', H)
        self.assertIn('id="adminMenuBtn"', H)
        # Every admin section is in the drawer, including the four
        # slider tabs.
        for tab in ("banks", "publish", "collective-quizzes", "exams",
                    "upload", "communities", "diagnostics", "admins", "logs"):
            self.assertIn('admin-drawer-item" data-tab="' + tab + '"', H)
        # The drawer button is a round glass icon button beside the
        # slider inside the pinned dock, not in the header.
        dock = H[H.index('id="navDockWrap"'):H.index('id="adminDrawerBackdrop"')]
        self.assertIn('class="admin-menu-btn" id="adminMenuBtn"', dock)
        header = H[H.index('class="profile-header"'):H.index('id="startupLoadError"')]
        self.assertNotIn('adminMenuBtn', header)
        self.assertIn('#navDockWrap{display:flex;align-items:center;gap:10px}', H)
        self.assertIn('.admin-menu-btn{flex:0 0 auto;width:52px;height:52px', H)
        # Visitor / back-to-admin button is icon-only, label kept
        # for screen readers.
        self.assertIn('id="visitorModeBtn" style="display:none;"', H)
        self.assertIn('aria-label="الدخول كزائر"', H)
        self.assertIn('visitorBtn.setAttribute("aria-label"', H)
        self.assertNotIn('</svg> الدخول كزائر', H)
        self.assertNotIn('</svg> العودة إلى صفحة الإدارة', H)
        # Dropdown chevron is a clean SF-style icon, not a small
        # glyph in a grey circle.
        self.assertIn('<span class="glass-select-chevron" aria-hidden="true"><svg><use href="#i-chevron-down"/></svg></span>', H)
        self.assertNotIn('glass-select-chevron" aria-hidden="true">⌄', H)
        self.assertIn('.glass-select-trigger[aria-expanded="true"] .glass-select-chevron', H)
        self.assertIn("#navBar .nav-liquid-lens{", H)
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
        self.assertIn("background:rgba(28,33,48,.84)", H)
        self.assertNotIn('data-glass="button"', H)
        # Same card as the project picture: no white highlight line
        # on the top edge of cards or inner cards.
        self.assertIn("border:1px solid rgba(255,255,255,.12);\n  box-shadow:0 14px 36px rgba(0,0,0,.45);", H)
        self.assertIn("border:1px solid rgba(255,255,255,.10);\n  box-shadow:0 6px 18px rgba(0,0,0,.32);", H)
        self.assertNotIn("--glass-shine:.35", H)

    def test_scope_limited_and_perf_lightened(self):
        self.assertIn("html.perf-mode .nav-bar", H)
        self.assertIn("--glass-drop-rainbow:0", H)
        self.assertIn(".nav-bar.is-scrollable{touch-action:pan-x!important}", H)

    def test_no_sitewide_duskyr(self):
        self.assertNotIn("duskyr", H.lower())


if __name__ == "__main__":
    unittest.main()
