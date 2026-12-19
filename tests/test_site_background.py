import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
H = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
API = (ROOT / "api" / "index.py").read_text(encoding="utf-8")


class SiteBackgroundTests(unittest.TestCase):
    def test_background_image_shipped_and_served(self):
        img = ROOT / "public" / "site-bg.css"
        self.assertTrue(img.exists())
        self.assertGreater(img.stat().st_size, 10_000)
        self.assertIn('@app.get("/site-bg.css")', API)
        self.assertIn("var(--site-bg-img)", H)

    def test_sway_and_falling_particles(self):
        self.assertIn("@keyframes site-bg-sway", H)
        self.assertIn("animation:site-bg-sway", H)
        self.assertIn("@keyframes site-bg-particles", H)
        self.assertIn("animation:site-bg-particles", H)

    def test_only_figure_sways_background_static(self):
        self.assertIn("--site-bg-figure:url(data:image/png;base64,", (ROOT / "public" / "site-bg.css").read_text(encoding="utf-8"))
        self.assertIn("var(--site-bg-figure)", H)
        # base picture layer carries no animation
        base = H.split("body::before{", 1)[1].split("}", 1)[0]
        self.assertNotIn("animation", base)

    def test_perf_and_reduced_motion_stop_animation(self):
        self.assertIn("html.perf-mode body::after{display:none", H)
        self.assertIn("html.perf-mode::after{animation:none", H)
        self.assertIn("@media (prefers-reduced-motion:reduce)", H)


if __name__ == "__main__":
    unittest.main()


class PerfSmoothnessTests(unittest.TestCase):
    def test_card_panes_stop_painting_in_perf_mode(self):
        self.assertIn("html.perf-mode .card .lg-pane", H)

    def test_slider_animation_untouched_by_perf_pass(self):
        # No perf-mode rule retimes or reshapes the slider/drop motion.
        import re
        for m in re.finditer(r"html\.perf-mode[^{]*\.nav-bar[^{]*\{([^}]*)\}", H):
            self.assertNotIn("transition", m.group(1))
            self.assertNotIn("animation", m.group(1))
