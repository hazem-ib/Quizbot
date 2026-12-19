import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parents[1] / "public" / "index.html").read_text(encoding="utf-8")


class DuskyrGlassTests(unittest.TestCase):
    def test_one_glass_material_site_wide(self):
        self.assertIn("Duskyr-style glass material, site-wide", HTML)
        for selector in (".nav-bar", ".btn", ".glass-choice", ".cat-chip",
                         ".glass-chooser", ".card", ".exam-option"):
            self.assertIn(selector, HTML.split("Duskyr-style glass material", 1)[1])
        self.assertIn("--glass-bg:var(--duskyr-glass)", HTML)
        self.assertIn("--glass-lens:var(--duskyr-lens)", HTML)

    def test_switch_and_lens_use_same_glass(self):
        block = HTML.split("Duskyr-style glass material", 1)[1]
        self.assertIn('.switch-row input[type="checkbox"]{', block)
        self.assertIn(".nav-liquid-lens{", block)
        self.assertIn("background:var(--duskyr-lens)", block)

    def test_android_perf_same_hue_no_blur(self):
        block = HTML.split("html.android,html.perf-mode{", 1)[1].split("}", 1)[0]
        self.assertIn("--glass-blur:none", block)
        self.assertIn("rgba(150,168,192", block)

    def test_slider_geometry_unchanged(self):
        self.assertIn(".nav-bar{padding:var(--sp-1);height:62px}", HTML)
        self.assertIn("state.x = state.targetX", HTML)


if __name__ == "__main__":
    unittest.main()
