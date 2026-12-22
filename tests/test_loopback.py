import shutil
import socket
import subprocess
import threading
import time
import unittest
from unittest import mock

import loopback as lb
from ffmpeg_utils import build_mix_filter, build_record_command


class PacedBufferTest(unittest.TestCase):
    def setUp(self):
        self.b = lb.PacedBuffer(rate=1000, channels=2)     # 4 Byte je Frame

    def test_silence_until_primed(self):
        self.b.push(b"\x01" * 4 * 20)                       # 20 ms < 50 ms Vorpuffer
        self.assertEqual(self.b.take(10), bytes(40))
        self.assertEqual(self.b.silence_frames, 10)

    def test_data_after_priming_then_pad(self):
        self.b.push(b"\x01" * 4 * 60)
        out = self.b.take(100)
        self.assertEqual(out[:240], b"\x01" * 240)
        self.assertEqual(out[240:], bytes(160))
        self.assertEqual(self.b.silence_frames, 40)

    def test_drops_excess(self):
        self.b.push(b"\x02" * 4 * 300)                      # 300 ms > 250 ms
        self.assertEqual(self.b.dropped_frames, 250)
        self.assertEqual(len(self.b.take(50)), 200)

    def test_drops_split_start_vs_running(self):
        self.b.push(b"\x02" * 4 * 300)                      # vor dem Start
        self.b.running = True
        self.b.push(b"\x02" * 4 * 250)                      # während der Aufnahme
        self.assertEqual(self.b.dropped_start_frames, 250)
        self.assertEqual(self.b.dropped_running_frames, 250)
        self.assertEqual(self.b.dropped_frames, 500)

    def test_clear(self):
        self.b.push(b"\x01" * 4 * 60)
        self.b.clear()
        self.assertEqual(self.b.take(10), bytes(40))


class FakeBackend:
    def __init__(self, rate=1000, channels=1, fail=None):
        self.rate, self.channels, self.fail = rate, channels, fail
        self.on_data = None
        self.closed = False

    def open(self, on_data):
        if self.fail:
            raise lb.LoopbackUnavailable(self.fail)
        self.on_data = on_data
        return {"name": "Testlautsprecher", "rate": self.rate, "channels": self.channels}

    def close(self):
        self.closed = True


class LoopbackSourceTest(unittest.TestCase):
    def _connect(self, args):
        port = int(args[-1].rsplit(":", 1)[1])
        c = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.addCleanup(c.close)
        return c

    def test_args_and_continuous_stream(self):
        be = FakeBackend(rate=1000, channels=1)
        src = lb.LoopbackSource(backend=be)
        args = src.start()
        self.addCleanup(src.stop)
        self.assertEqual(args[:6], ["-f", "s16le", "-ar", "1000", "-ac", "1"])
        self.assertIn("-probesize", args)
        c = self._connect(args)
        be.on_data(b"\x05\x00" * 200)                        # 200 ms echter Ton
        got = b""
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            c.settimeout(0.1)
            try:
                got += c.recv(65536)
            except socket.timeout:
                pass
        # Ca. 0,6 s * 1000 Frames * 2 Byte, lückenlos (Stille aufgefüllt)
        self.assertGreater(len(got), 900)
        self.assertLess(len(got), 1500)
        self.assertIn(b"\x05\x00" * 50, got)
        src.stop()
        self.assertTrue(be.closed)
        self.assertIn("Testlautsprecher", src.summary())

    def test_pause_discards_audio(self):
        be = FakeBackend(rate=1000)
        src = lb.LoopbackSource(backend=be)
        args = src.start()
        self.addCleanup(src.stop)
        c = self._connect(args)
        time.sleep(0.1)
        src.pause()
        be.on_data(b"\x07\x00" * 300)                        # Ton während der Pause
        time.sleep(0.2)
        src.resume()
        got = b""
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            c.settimeout(0.05)
            try:
                got += c.recv(65536)
            except socket.timeout:
                pass
        self.assertNotIn(b"\x07\x00", got)

    def test_start_phase_then_running_in_summary(self):
        be = FakeBackend(rate=1000)
        with mock.patch.object(lb, "START_PHASE_S", 0.2):
            src = lb.LoopbackSource(backend=be)
            args = src.start()
            self.addCleanup(src.stop)
            be.on_data(b"\x01\x00" * 400)                    # Rückstau vor dem Verbinden
            c = self._connect(args)
            time.sleep(0.4)
            self.assertTrue(src._buffer.running)
            c.settimeout(0.1)
            try:
                c.recv(65536)
            except socket.timeout:
                pass
        s = src.summary()
        self.assertIn("verworfen beim Start 350 ms", s)
        self.assertIn("während der Aufnahme 0 ms", s)

    def test_unavailable(self):
        src = lb.LoopbackSource(backend=FakeBackend(fail="kein WASAPI"))
        with self.assertRaises(lb.LoopbackUnavailable):
            src.start()

    def test_no_connection_times_out(self):
        with mock.patch.object(lb, "CONNECT_TIMEOUT_S", 0.3):
            src = lb.LoopbackSource(backend=FakeBackend())
            src.start()
            time.sleep(0.8)
            src.stop()
        self.assertIn("nicht verbunden", src.error)


class CommandTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch("ffmpeg_utils.get_ffmpeg_path", return_value="ffmpeg"),
                  mock.patch("ffmpeg_utils._should_use_ddagrab", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        self.sys_args = ["-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "tcp://127.0.0.1:5000"]

    def test_mic_plus_system_video(self):
        cmd = build_record_command("o.mp4", "30", "libx264", "ultrafast", audio_device="Mic",
                                   screen_size=(640, 360), gain=1.5, audio_offset_ms=-150,
                                   system_audio_args=self.sys_args, system_gain=0.8,
                                   system_offset_ms=-20)
        inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
        self.assertEqual(len(inputs), 3)
        self.assertTrue(inputs[1].startswith("tcp://"))
        fc = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("[0:a]", fc)
        self.assertIn("[1:a]", fc)
        self.assertIn("volume=1.500", fc)
        self.assertIn("volume=0.800", fc)
        self.assertIn("amix=inputs=2", fc)
        self.assertIn("[aout]", cmd)
        self.assertEqual(cmd[cmd.index("[aout]") + 2], "2:v:0")
        self.assertNotIn("-af", cmd)
        # Versatz je Eingang
        self.assertEqual(cmd[cmd.index("-itsoffset") + 1], "-0.150")
        self.assertIn("-0.020", cmd)

    def test_system_only_audio_file(self):
        cmd = build_record_command("o.m4a", "30", "libx264", "ultrafast", audio_only=True,
                                   system_audio_args=self.sys_args)
        self.assertEqual(sum(1 for a in cmd if a == "-i"), 1)
        self.assertEqual(cmd[cmd.index("-filter_complex") + 1],
                         "[0:a]aresample=async=1,alimiter=limit=0.95[aout]")
        self.assertIn("-vn", cmd)

    def test_without_system_unchanged(self):
        cmd = build_record_command("o.mp4", "30", "libx264", "ultrafast", audio_device="Mic",
                                   screen_size=(640, 360))
        self.assertNotIn("-filter_complex", cmd)
        self.assertIn("-af", cmd)
        self.assertEqual(cmd[cmd.index("-map") + 1], "0:a:0")

    def test_no_source_at_all_rejected(self):
        with self.assertRaises(ValueError):
            build_record_command("o.m4a", "30", "libx264", "ultrafast", audio_only=True)


class RecorderLoopbackTest(unittest.TestCase):
    def test_unavailable_reports_error(self):
        from recorder import RecorderThread

        class Bad:
            def start(self):
                raise lb.LoopbackUnavailable("kein WASAPI")

            def stop(self):
                pass

        errors, stopped = [], []
        rec = RecorderThread({"output_path": "x.mp4", "fps": "30", "encoder": "libx264",
                              "preset": "ultrafast", "system_audio": True},
                             on_error=errors.append, on_stopped=lambda p, s: stopped.append(s))
        rec._loopback_factory = Bad
        rec.start()
        rec.join(5)
        self.assertEqual(stopped, [False])
        self.assertIn("Systemton", errors[0])
        self.assertIn("kein WASAPI", rec.loopback_summary)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg fehlt")
class EndToEndTest(unittest.TestCase):
    """FFmpeg liest den TCP-Strom mit und mischt ihn mit einer zweiten Quelle."""

    def test_ffmpeg_reads_and_mixes(self):
        import array
        import math
        import os
        import tempfile

        be = FakeBackend(rate=48000, channels=2)
        src = lb.LoopbackSource(backend=be)
        args = src.start()
        self.addCleanup(src.stop)
        stop = threading.Event()

        def feed():                                          # 1 kHz ab 1,0 s, 0,3 s lang
            t0 = time.monotonic()
            n = 0
            while not stop.is_set():
                t = time.monotonic() - t0
                if src.connected and 1.0 <= t < 1.3:
                    a = array.array("h")
                    for i in range(480):
                        v = int(12000 * math.sin(2 * math.pi * 1000 * (n + i) / 48000))
                        a.extend((v, v))
                    be.on_data(a.tobytes())
                n += 480
                time.sleep(0.01)
        th = threading.Thread(target=feed, daemon=True)
        th.start()
        fd, out = tempfile.mkstemp(suffix=".m4a")
        os.close(fd)
        self.addCleanup(os.remove, out)
        cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
               "sine=f=300:r=48000,volume=0.05,arealtime", *args,
               "-filter_complex", build_mix_filter(0, 1, 1.0, False, 1.0),
               "-map", "[aout]", "-c:a", "aac", "-t", "3", out]
        started = time.monotonic()
        subprocess.run(cmd, check=True, timeout=30)
        stop.set()
        self.assertLess(time.monotonic() - started, 6.0)     # kein langes Proben beim Start
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "csv=p=0", out], capture_output=True,
                                   text=True).stdout.strip())
        self.assertAlmostEqual(dur, 3.0, delta=0.15)
        import calibration as c
        with mock.patch.object(c, "get_ffmpeg_path", return_value="ffmpeg"):
            onsets = c.read_audio_onsets(out)
        self.assertEqual(len(onsets), 1)
        self.assertAlmostEqual(onsets[0], 1.0, delta=0.35)


class InputQueueOptionTest(unittest.TestCase):
    """FFmpeg 9.1 kennt -thread_queue_size nur noch für Ausgaben."""

    def tearDown(self):
        import ffmpeg_utils
        ffmpeg_utils._INPUT_QUEUE_SUPPORTED = None

    def _cmd(self, supported):
        import ffmpeg_utils
        ffmpeg_utils._INPUT_QUEUE_SUPPORTED = supported
        with mock.patch("ffmpeg_utils.get_ffmpeg_path", return_value="ffmpeg"), \
             mock.patch("ffmpeg_utils._should_use_ddagrab", return_value=False):
            src = lb.LoopbackSource(backend=FakeBackend())
            src.info = {"rate": 48000, "channels": 2}
            sys_args = src.ffmpeg_input_args(5000)
            return build_record_command("o.mp4", "30", "libx264", "ultrafast", audio_device="Mic",
                                        screen_size=(640, 360), system_audio_args=sys_args)

    def test_omitted_for_new_ffmpeg(self):
        cmd = self._cmd(False)
        # Nur die Ausgabe darf sie noch haben - wir setzen sie dort nicht.
        self.assertNotIn("-thread_queue_size", cmd)

    def test_kept_for_old_ffmpeg(self):
        cmd = self._cmd(True)
        self.assertGreaterEqual(cmd.count("-thread_queue_size"), 2)

    def test_probe_detects_rejection(self):
        import ffmpeg_utils
        ffmpeg_utils._INPUT_QUEUE_SUPPORTED = None
        err = (b"Option thread_queue_size (set the maximum number of queued packets per stream "
               b"on the muxer) cannot be applied to input url anullsrc -- you are trying to "
               b"apply an input option to an output file or vice versa.")
        with mock.patch("ffmpeg_utils.subprocess.run",
                        return_value=mock.Mock(stderr=err, returncode=1)):
            self.assertFalse(ffmpeg_utils.supports_input_thread_queue())
        ffmpeg_utils._INPUT_QUEUE_SUPPORTED = None
        with mock.patch("ffmpeg_utils.subprocess.run", side_effect=FileNotFoundError):
            self.assertTrue(ffmpeg_utils.supports_input_thread_queue())


if __name__ == "__main__":
    unittest.main()


class PulseMonitorTest(unittest.TestCase):
    """Linux: Systemton über die PulseAudio/PipeWire-Monitor-Quelle."""

    def test_default_sink_monitor(self):
        class R:
            stdout = "alsa_output.pci-0000_00_1f.3.analog-stereo\n"
        src, name = lb.default_monitor_source(run=lambda *a, **k: R())
        self.assertEqual(src, "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor")
        self.assertEqual(name, "alsa_output.pci-0000_00_1f.3.analog-stereo")

    def test_fallback_placeholder(self):
        def boom(*a, **k):
            raise FileNotFoundError("pactl")
        self.assertEqual(lb.default_monitor_source(run=boom)[0], "@DEFAULT_MONITOR@")

    def test_source_args_and_summary(self):
        s = lb.PulseMonitorSource(resolve=lambda: ("x.monitor", "x"))
        with mock.patch.object(lb, "input_queue_args", lambda n: []):
            self.assertEqual(s.start(), ["-f", "pulse", "-i", "x.monitor"])
        s.pause(); s.resume(); s.stop()
        self.assertIn("x.monitor", s.summary())

    def test_factory_per_platform(self):
        with mock.patch.object(lb.sys, "platform", "linux"):
            self.assertIsInstance(lb.default_system_source_factory(), lb.PulseMonitorSource)
        with mock.patch.object(lb.sys, "platform", "win32"):
            self.assertIsInstance(lb.default_system_source_factory(), lb.LoopbackSource)

    def test_mixed_command_linux(self):
        from ffmpeg_utils import build_record_command
        with mock.patch.object(lb, "input_queue_args", lambda n: []):
            sys_args = lb.PulseMonitorSource(resolve=lambda: ("x.monitor", "x")).start()
        cmd = build_record_command(output_path="/tmp/a.m4a", fps="30", encoder="libx264",
                                   preset="ultrafast", mode_region=False, region=None,
                                   audio_device=None, audio_only=True,
                                   system_audio_args=sys_args)
        self.assertIn("x.monitor", cmd)
        self.assertIn("[aout]", cmd)
