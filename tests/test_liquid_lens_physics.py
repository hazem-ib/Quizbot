import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parents[1] / "public" / "index.html").read_text(encoding="utf-8")


class LiquidLensPhysicsTests(unittest.TestCase):
    def test_shared_apple_style_lens_engine_for_both_sliders(self):
        self.assertIn("function createLiquidLens(bar, lens, itemSelector, onSelect)", HTML)
        self.assertIn('".nav-item"', HTML)
        self.assertIn('".exam-pane-item"', HTML)
        self.assertIn("examLensController()", HTML)
        self.assertIn("navLensController()", HTML)

    def test_drag_stretch_bulge_and_settle_physics(self):
        for marker in (
            "state.x = state.targetX",                  # drag follows finger directly
            "105 * (state.targetX - state.x)",          # settle spring
            "speed * 0.00042",                          # stretch grows with speed
            "desired = Math.min(desired, 0.94)",        # bulge on deceleration/reverse
            "state.vx * 0.09",                          # velocity-aware release target
            "Rubber-band past the ends",
            "Pull the leading edge ahead",
        ):
            self.assertIn(marker, HTML)

    def test_keyboard_and_reduced_motion(self):
        for marker in ("ArrowRight", "ArrowLeft", "Home", "End",
                       "aria-selected", "prefers-reduced-motion: reduce",
                       "liquidLensReducedMotion()"):
            self.assertIn(marker, HTML)

    def test_transform_only_for_fake_glass_perf(self):
        lens_css = HTML.split(".nav-liquid-lens {", 1)[1].split("}", 1)[0]
        self.assertIn("will-change: transform", lens_css)
        self.assertNotIn("backdrop-filter", lens_css)


if __name__ == "__main__":
    unittest.main()
