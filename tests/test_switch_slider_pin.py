import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parents[1] / "public" / "index.html").read_text(encoding="utf-8")


class SwitchSliderPinTests(unittest.TestCase):
    def test_switches_ios_size_exempt_from_input_rule(self):
        self.assertIn('input:not([type="checkbox"]):not([type="color"]),select,textarea{min-height:var(--input-h);', HTML)
        self.assertIn("width: 51px; height: 31px; min-width: 51px; min-height: 0;", HTML)
        self.assertIn("width: 22px; height: 22px; min-width: 22px; min-height: 0;", HTML)

    def test_both_sliders_pinned_synchronously_to_visual_viewport(self):
        body = HTML.split("const syncVisibleViewport", 1)[1].split("if (window.visualViewport) {", 1)[0]
        self.assertNotIn("requestAnimationFrame", body)
        self.assertIn('document.getElementById("navDockWrap")', body)
        self.assertIn('document.getElementById("examPaneSlider")', body)
        self.assertIn("tg.viewportHeight / zoomScale", body)
        self.assertIn("scale(${1 / zoomScale})", body)

    def test_lens_original_colour_direct_drag_transform_only(self):
        self.assertNotIn("--lens-shine-x", HTML)
        self.assertIn("state.x = state.targetX", HTML)
        lens_css = HTML.split(".nav-liquid-lens {", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--glass-lens)", lens_css)

    def test_fixed_slider_height_and_saved_label_shrinks(self):
        self.assertIn(".nav-bar{padding:var(--sp-1);height:62px}", HTML)
        self.assertIn('.exam-pane-item[data-exam-pane="saved"] span { font-size:.66rem;', HTML)


if __name__ == "__main__":
    unittest.main()
