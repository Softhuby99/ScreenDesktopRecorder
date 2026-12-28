"""Ablauf des geführten Assistenten (guide_logic) - ohne Display."""
import sys; from pathlib import Path  # noqa: E702
sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

import base64  # noqa: E402
import unittest  # noqa: E402

import guide_logic as g  # noqa: E402


def walk(ctx, start):
    steps = [start]
    while steps[-1] != g.STEP_START:
        steps.append(g.next_step(steps[-1], ctx))
    return steps


class GuideFlow(unittest.TestCase):
    def test_first_run_video(self):
        ctx = g.GuideContext(g.FLOW_SETUP, False, True)
        self.assertEqual(walk(ctx, g.STEP_WELCOME),
                         ["welcome", "sound", "bench", "calib", "kind", "area", "start"])

    def test_first_run_without_calibration(self):
        self.assertNotIn("calib", walk(g.GuideContext(g.FLOW_SETUP), g.STEP_WELCOME))

    def test_later_runs_are_short(self):
        self.assertEqual(walk(g.GuideContext(), g.STEP_KIND), ["kind", "area", "start"])
        self.assertEqual(walk(g.GuideContext(audio_only=True), g.STEP_KIND), ["kind", "start"])

    def test_change_sound_returns_to_start(self):
        self.assertEqual(walk(g.GuideContext(g.FLOW_SOUND, False, True), g.STEP_SOUND),
                         ["sound", "calib", "start"])
        self.assertEqual(walk(g.GuideContext(g.FLOW_SOUND, True, True), g.STEP_SOUND),
                         ["sound", "start"])

    def test_calibration_finished_step_left_plan(self):
        # Nach der Messung ist calib nicht mehr im Plan - weiter und zurück gehen trotzdem.
        ctx = g.GuideContext(g.FLOW_SETUP, False, False)
        self.assertEqual(g.next_step("calib", ctx), "kind")
        self.assertEqual(g.previous_step("calib", ctx), "bench")
        number, total = g.progress("calib", ctx)
        self.assertLessEqual(number, total)

    def test_progress_counts_setup_separately(self):
        self.assertEqual(g.progress("bench", g.GuideContext(g.FLOW_SETUP, False, True)), (3, 4))
        self.assertEqual(g.progress("kind", g.GuideContext()), (1, 3))

    def test_back_from_first_step(self):
        self.assertIsNone(g.previous_step("kind", g.GuideContext()))

    def test_needs_calibration(self):
        self.assertTrue(g.needs_calibration(True, "mic", False, False, False))
        for args in ((False, "mic", False, False, False), (True, None, False, False, False),
                     (True, "mic", True, False, False), (True, "mic", False, True, False),
                     (True, "mic", False, False, True)):
            self.assertFalse(g.needs_calibration(*args))

    def test_marker_expected(self):
        self.assertTrue(g.marker_expected(True, False, True, False))
        self.assertTrue(g.marker_expected(True, False, False, True))
        self.assertFalse(g.marker_expected(True, True, True, True))
        self.assertFalse(g.marker_expected(False, False, True, True))

    def test_system_audio_default(self):
        self.assertTrue(g.initial_system_audio({}))
        self.assertTrue(g.initial_system_audio({"system_audio": False}))   # vor dem Assistenten
        self.assertFalse(g.initial_system_audio({"system_audio": False, "guide_setup_done": True}))

    def test_images_are_png(self):
        from guide_images import IMAGES
        for name, (w, h, data) in IMAGES.items():
            self.assertTrue(base64.b64decode(data).startswith(b"\x89PNG"), name)


if __name__ == "__main__":
    unittest.main()
