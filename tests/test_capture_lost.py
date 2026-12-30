"""Bildabbruch erkennen und Schließen während des Ton-Abgleichs."""
import sys; from pathlib import Path  # noqa: E702
sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

import importlib.util  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
import unittest  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from recorder import RecorderThread  # noqa: E402

HAS_GUI = (importlib.util.find_spec("customtkinter") is not None
           and importlib.util.find_spec("tkinter") is not None)
LOST = "[Parsed_ddagrab_0 @ 0000019c437a5440] AcquireNextFrame failed: 887a0026"


class Detect(unittest.TestCase):
    def feed(self, *lines, stopped=False):
        lost = Mock()
        rec = RecorderThread({"output_path": "x.mp4"}, on_capture_lost=lost)
        if stopped:
            rec._stop_event.set()
        for line in lines:
            rec._check_capture_lost(line)
        return rec, lost

    def test_reported_once(self):
        rec, lost = self.feed(LOST, "[in#1/lavfi @ 01] Error during demuxing: Generic error")
        lost.assert_called_once_with()
        self.assertIsNotNone(rec.capture_lost_at)

    def test_gdigrab(self):
        self.feed("[in#0/gdigrab @ 01] Error during demuxing: I/O error")[1].assert_called_once()

    def test_harmless_lines(self):
        rec, lost = self.feed("[vf#0:1 @ 0] More than 1000 frames duplicated",
                              "[in#0/s16le @ 0] Error during demuxing: Connection reset")
        lost.assert_not_called()
        self.assertIsNone(rec.capture_lost_at)

    def test_ignored_while_stopping(self):
        self.feed(LOST, stopped=True)[1].assert_not_called()


@unittest.skipUnless(HAS_GUI, "customtkinter nicht installiert")
class CloseDuringSync(unittest.TestCase):
    def window(self, thread, shift=None):
        import gui_main as gm
        win = types.SimpleNamespace(
            _closing=False, _close_dialog_open=False, recorder=None, _close_overlay=None,
            _syncfix_thread=thread, _shift_thread=shift, _begin_closing=Mock(), _pump_events=Mock())
        for name in ("_on_close", "_wait_for_saves", "_wait_for_save", "_syncfix_active",
                     "_shift_active", "_sync_before_close"):
            setattr(win, name, types.MethodType(getattr(gm.MainWindow, name), win))
        win._finish_close = Mock(side_effect=lambda **_: self.alive.append((thread or shift).is_alive()))
        self.alive = []
        return win

    def test_close_waits_until_sync_is_done(self):
        thread = threading.Thread(target=time.sleep, args=(0.4,), daemon=True)
        thread.start()
        win = self.window(thread)
        win._on_close()
        self.assertEqual(self.alive, [False])

    def test_close_waits_for_sync_tool_save(self):
        thread = threading.Thread(target=time.sleep, args=(0.4,), daemon=True)
        thread.start()
        self.window(None, thread)._on_close()
        self.assertEqual(self.alive, [False])

    def test_close_with_save_also_syncs(self):
        win = self.window(None)
        win._active_audio_only, win._separate_tracks = False, False
        win._marker_plan, win._marker_end_s = {"crop": None}, 7.0
        win._run_syncfix = Mock()
        rec = types.SimpleNamespace(success=True, output_path="a.mp4")
        win._sync_before_close(rec, "a.txt")
        self.assertEqual(win._run_syncfix.call_args[0][:2], ("a.mp4", "a.txt"))
        rec.success = False
        win._run_syncfix.reset_mock()
        win._sync_before_close(rec, "a.txt")
        win._run_syncfix.assert_not_called()


if __name__ == "__main__":
    unittest.main()
