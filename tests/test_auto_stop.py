"""Aufnahme-Timer (auto_stop) - ohne Display; es wird nie wirklich heruntergefahren."""
import sys; from pathlib import Path  # noqa: E702
sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

import importlib.util  # noqa: E402
import types  # noqa: E402
import unittest  # noqa: E402
from unittest.mock import Mock, patch  # noqa: E402

import auto_stop as a  # noqa: E402

HAS_GUI = (importlib.util.find_spec("customtkinter") is not None
           and importlib.util.find_spec("tkinter") is not None)


class Logic(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(a.parse_duration("1", "30"), 5400)
        self.assertEqual(a.parse_duration("", "5"), 300)
        self.assertEqual(a.parse_duration("0", "90"), 5400)
        self.assertEqual(a.parse_duration("24", "0"), 86400)
        for bad in (("0", "0"), ("", ""), ("x", "5"), ("1,5", "0"), ("-1", "90"), ("24", "1")):
            self.assertIsNone(a.parse_duration(*bad), bad)

    def test_texts(self):
        self.assertEqual(a.format_duration(5400), "1 Std. 30 Min.")
        self.assertEqual(a.remaining_text(65, a.ACTION_STOP), "Stoppt in 01:05")
        self.assertEqual(a.remaining_text(3900, a.ACTION_SHUTDOWN),
                         "Stoppt in 1:05:00, dann herunterfahren")
        self.assertEqual(a.remaining_text(-3, a.ACTION_STOP), "Stoppt in 00:00")
        for action, label in a.ACTION_LABELS.items():
            self.assertEqual(a.action_from_label(label), action)

    def test_shutdown_is_never_forced(self):
        for windows, first in ((True, "shutdown"), (False, "systemctl")):
            with patch.object(a, "IS_WINDOWS", windows), patch.object(a, "_run") as run:
                a.perform(a.ACTION_SHUTDOWN)
            cmd = run.call_args[0][0]
            self.assertEqual(cmd[0], first)
            self.assertNotIn("/f", cmd)
            if windows:
                self.assertEqual(cmd[cmd.index("/t") + 1], "0")   # > 0 würde erzwingen

    def test_sleep_and_stop(self):
        with patch.object(a, "IS_WINDOWS", True), patch.object(a, "_windows_sleep") as sleep, \
                patch.object(a, "_run") as run:
            a.perform(a.ACTION_STOP)
            sleep.assert_not_called()
            a.perform(a.ACTION_SLEEP)
            sleep.assert_called_once()
            run.assert_not_called()


@unittest.skipUnless(HAS_GUI, "customtkinter nicht installiert")
class WhenToAct(unittest.TestCase):
    def window(self, action, fired=True):
        return types.SimpleNamespace(
            _autostop={"seconds": 60, "limit": 60, "action": action}, _autostop_fired=fired,
            _countdown=None, _closing=False, recorder=None, timer_on_var=Mock(),
            _set_status=Mock(), _save_settings=Mock(), _post_to_gui=Mock())

    def saved(self, win):
        import gui_main as gm
        with patch.object(gm, "CountdownDialog") as dialog:
            return gm.MainWindow._autostop_saved(win), dialog

    def test_countdown_only_after_timer(self):
        result, dialog = self.saved(self.window(a.ACTION_SHUTDOWN, fired=False))
        self.assertFalse(result)
        dialog.assert_not_called()
        win = self.window(a.ACTION_SHUTDOWN)
        result, dialog = self.saved(win)
        self.assertTrue(result)
        dialog.assert_called_once()
        self.assertFalse(win._autostop_fired)
        win.timer_on_var.set.assert_called_once_with(False)

    def test_stop_only_has_no_countdown(self):
        result, dialog = self.saved(self.window(a.ACTION_STOP))
        self.assertFalse(result)
        dialog.assert_not_called()

    def test_cancel_or_new_recording_keeps_pc_on(self):
        import gui_main as gm
        for execute, recorder in ((False, None), (True, Mock())):
            win = self.window(a.ACTION_SHUTDOWN)
            win.recorder = recorder
            with patch.object(gm.auto_stop, "perform") as perform, \
                    patch.object(gm.threading, "Thread") as thread:
                gm.MainWindow._countdown_done(win, a.ACTION_SHUTDOWN, execute)
            perform.assert_not_called()
            thread.assert_not_called()

    def test_due(self):
        import gui_main as gm
        win = self.window(a.ACTION_STOP)
        win.recorder = Mock()
        win.recorder.get_elapsed.return_value = 59.9
        self.assertFalse(gm.MainWindow._autostop_due(win))
        win.recorder.get_elapsed.return_value = 60.1
        self.assertTrue(gm.MainWindow._autostop_due(win))


if __name__ == "__main__":
    unittest.main()
