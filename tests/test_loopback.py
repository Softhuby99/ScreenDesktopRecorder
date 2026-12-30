import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import unittest
from unittest import mock

import loopback as lb
from ffmpeg_utils import build_mix_filter, build_record_command

FFMPEG = os.environ.get("TEST_FFMPEG", "ffmpeg")


class TimedBufferTest(unittest.TestCase):
    """1000 Hz mono: 1 Frame = 1 ms = 2 Byte; Blöcke kommen am Ende ihrer 10 ms an."""

    def setUp(self):
        self.b = lb.TimedBuffer(rate=1000, channels=1)

    def feed(self, start_ms, end_ms, value=1, late_ms=0, speed=1.0):
        for t in range(start_ms, end_ms, 10):
            self.b.push(bytes([value, 0]) * 10, (t + 10) / 1000 * speed + late_ms / 1000)

    @staticmethod
    def first(data, value=1):
        return data[::2].find(bytes([value]))

    def test_history_is_cut_at_origin(self):
        self.feed(0, 500, 1)
        self.feed(500, 600, 2)
        self.b.begin(0.5)                      # Bild startet bei 500 ms
        self.assertEqual(self.b.take(100), b"\x02\x00" * 100)

    def test_sound_after_silence_lands_at_its_time(self):
        self.b.begin(0.0)
        out = self.b.take(300)                 # nichts gekommen: Stille
        self.feed(400, 500)
        out += self.b.take(200)
        self.assertEqual(self.first(out), 400)
        self.assertEqual(self.b.silence_frames, 400)

    def test_jitter_and_stall_lose_nothing(self):
        self.b.begin(0.0)
        self.feed(0, 1000)
        self.feed(1000, 1100, 2, late_ms=120)  # ein Schwung kommt verspätet
        self.feed(1100, 9000, 3)               # FFmpeg nimmt lange nichts ab
        out = self.b.take(9000)
        self.assertEqual((self.first(out, 2), self.first(out, 3)), (1000, 1100))
        self.assertEqual(self.b.dropped_frames + self.b.adjusted_frames, 0)

    def test_clock_drift_stays_small(self):
        for speed in (0.999, 1.001):           # Soundkarte 0,1 % zu schnell/langsam
            self.b = lb.TimedBuffer(rate=1000, channels=1)
            self.b.begin(0.0)
            out = bytearray()
            for block in range(6000):          # 60 s in 10-ms-Blöcken, Marke alle 5 s
                now = (block + 1) * 0.01 * speed
                self.b.push(bytes([2 if block % 500 == 0 else 1, 0]) * 10, now)
                due = int((now - 0.15) * 1000) - len(out) // 2
                if due > 0:
                    out += self.b.take(due)
            flat = bytes(out[::2])
            for k in range(1, 12):
                want = k * 5000 * speed
                got = flat.find(b"\x02", int(want) - 100)
                self.assertAlmostEqual(got, want, delta=45)
            self.assertGreater(self.b.adjusted_frames, 0)

    def test_clear(self):
        self.b.begin(0.0)
        self.feed(0, 60)
        self.b.clear()
        self.assertEqual(self.b.take(10), bytes(20))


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
        for _ in range(20):
            be.on_data(b"\x05\x00" * 10)                      # 200 ms echter Ton
            time.sleep(0.01)
        got = b""
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            c.settimeout(0.1)
            try:
                got += c.recv(65536)
            except socket.timeout:
                pass
        # Ca. 0,6 s * 1000 Frames * 2 Byte, lückenlos (Stille aufgefüllt)
        self.assertGreater(len(got), 1000)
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

    def test_picture_clock_line(self):
        src = lb.LoopbackSource(backend=FakeBackend(), clock=lambda: 100.0)
        now = time.time()
        src.on_ffmpeg_line("[aist#0:0/pcm_s16le @ 01] Guessed Channel Layout: stereo")
        src.on_ffmpeg_line("1234567890123456.000000")          # keine plausible Uhrzeit
        self.assertFalse(src._picture_seen.is_set())
        src.on_ffmpeg_line(f"[Eval @ 0x7f] {int((now - 0.5) * 1e6)}.000000")
        self.assertAlmostEqual(src._picture_at, 99.5, delta=0.05)

    def test_without_picture_clock_recording_still_runs(self):
        be = FakeBackend(rate=1000)
        with mock.patch.object(lb, "PICTURE_TIMEOUT_S", 0.2):
            src = lb.LoopbackSource(backend=be, wait_for_picture=True)
            c = self._connect(src.start())
            self.addCleanup(src.stop)
            time.sleep(0.6)
        self.assertGreater(len(c.recv(65536)), 600)
        self.assertIn("keine gemeinsame Uhr", src.summary())

    def test_pause_with_picture_is_silence(self):
        # Die Bildquelle stempelt nach der Uhr: der Ton muss in der Pause weiterlaufen.
        be = FakeBackend(rate=1000)
        src = lb.LoopbackSource(backend=be, wait_for_picture=True)
        self._connect(src.start())
        self.addCleanup(src.stop)
        src.on_ffmpeg_line(f"{int(time.time() * 1e6)}.000000")
        time.sleep(0.3)
        src.pause()
        before = src.sent_frames
        be.on_data(b"\x07\x00" * 100)
        time.sleep(0.4)
        self.assertAlmostEqual(src.sent_frames - before, 400, delta=80)
        self.assertEqual(src._buffer.silence_frames, src.sent_frames)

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


class PictureClockCommandTest(unittest.TestCase):
    ARGS = ["-f", "s16le", "-i", "tcp://127.0.0.1:1"]

    def build(self, ddagrab, **kw):
        import ffmpeg_utils as f
        with mock.patch.object(f, "IS_WINDOWS", True), \
                mock.patch.object(f, "_should_use_ddagrab", return_value=ddagrab):
            return f.build_record_command("o.mp4", "30", "libx264", "veryfast", **kw)

    def test_only_with_system_audio(self):
        from ffmpeg_utils import PICTURE_CLOCK_EXPR as expr
        cmd = self.build(True, system_audio_args=self.ARGS)
        self.assertTrue(any(a.startswith("ddagrab=") and a.endswith("," + expr) for a in cmd))
        self.assertEqual(cmd.count("-vf"), 1)
        cmd = self.build(False, system_audio_args=self.ARGS)
        self.assertEqual(cmd[cmd.index("-vf") + 1], expr)
        self.assertNotIn("RTCTIME", " ".join(self.build(True, audio_device="Mikro")))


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


class PictureClockTest(unittest.TestCase):
    """Echtes FFmpeg: Bildquelle startet 0,7 s nach dem Ton, trotzdem kein Versatz."""

    def record(self, wait=True):
        import array
        import math
        import os
        import tempfile
        from ffmpeg_utils import PICTURE_CLOCK_EXPR
        be = FakeBackend(rate=48000, channels=2)
        src = lb.LoopbackSource(backend=be, wait_for_picture=wait)
        args = src.start()
        self.addCleanup(src.stop)
        stop = threading.Event()
        beeps = []

        def feed():                             # WASAPI: in Stille kommen keine Daten
            t0, n = time.time(), 0
            while not stop.is_set():
                n += 1
                time.sleep(max(0.0, t0 + n * 0.01 - time.time()))
                if n % 100 < 10:                # jede Sekunde 0,1 s Piepton
                    if n % 100 == 0:
                        beeps.append(t0 + (n - 1) * 0.01)
                    a = array.array("h")
                    for i in range(480):
                        v = int(12000 * math.sin(2 * math.pi * i / 48))
                        a.extend((v, v))
                    be.on_data(a.tobytes())
        threading.Thread(target=feed, daemon=True).start()
        slow = socket.socket()                  # zweiter Eingang, der erst spät antwortet
        slow.bind(("127.0.0.1", 0))
        slow.listen(1)
        self.addCleanup(slow.close)

        def answer():
            conn, _ = slow.accept()
            time.sleep(0.7)
            try:
                conn.sendall(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 0x7fffffff, b"WAVE",
                                         b"fmt ", 16, 1, 1, 8000, 16000, 2, 16,
                                         b"data", 0x7ffffff0) + bytes(16000 * 8))
            except OSError:
                pass
        threading.Thread(target=answer, daemon=True).start()
        fd, out = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        self.addCleanup(os.remove, out)
        proc = subprocess.Popen(
            [FFMPEG, "-hide_banner", "-loglevel", "warning", "-y", *args,
             "-f", "wav", "-i", f"tcp://127.0.0.1:{slow.getsockname()[1]}",
             "-f", "lavfi", "-i", "testsrc2=r=30:s=320x180,realtime," + PICTURE_CLOCK_EXPR,
             "-map", "0:a", "-map", "2:v", "-c:v", "libx264", "-preset", "ultrafast",
             "-fps_mode", "cfr", "-r", "30", "-c:a", "aac", "-t", "5", out],
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        picture = []
        for raw_line in proc.stderr:
            line = raw_line.decode(errors="ignore").rstrip()
            src.on_ffmpeg_line(line)
            m = lb._PICTURE_CLOCK_RE.search(line)
            if m:
                picture.append(int(m.group(1)) / 1e6)
        self.assertEqual(proc.wait(timeout=20), 0)
        stop.set()
        self.assertEqual(len(picture), 1)
        import calibration as c
        with mock.patch.object(c, "get_ffmpeg_path", return_value=FFMPEG):
            onsets = c.read_audio_onsets(out)
        self.assertGreaterEqual(len(onsets), 3)
        want = [b - picture[0] for b in beeps]
        errors = [min((o - w for w in want), key=abs) for o in onsets[1:]]
        return max(errors, key=abs), src.summary()

    def test_no_offset_with_picture_clock(self):
        error, summary = self.record()
        self.assertLess(abs(error), 0.03, summary)
        self.assertIn("gemeinsame Uhr mit dem Bild", summary)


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
