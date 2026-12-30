"""Werkzeug "Ton und Bild angleichen" (sync_tool) an künstlichen Videos mit Marker."""
import sys; from pathlib import Path  # noqa: E702
sys.path[:0] = [str(Path(__file__).resolve().parents[1])]

import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import types  # noqa: E402
import unittest  # noqa: E402
from unittest.mock import Mock, patch  # noqa: E402

import sync_tool as st  # noqa: E402


def make_video(path, late_ms: int, marker=True, seconds=24):
    """Blitze bei 2,7/4,7/6,7 s (0,2 s lang, mittig), Pieptöne late_ms später."""
    on = "+".join(f"between(t,{t},{t + 0.2:.1f})" for t in (2.7, 4.7, 6.7))
    x, y, w, h = st.marker_crop(640, 360)
    draw = (f",drawbox={x - 8}:{y - 8}:{w + 16}:{h + 16}:black:fill:enable='lt(t,7.2)'"
            f",drawbox={x}:{y}:{w}:{h}:white:fill:enable='{on}'") if marker else ""
    tone = "+".join(f"between(t,{t + late_ms / 1000:.3f},{t + late_ms / 1000 + 0.1:.3f})"
                    for t in (2.7, 4.7, 6.7))
    audio = f"aevalsrc='0.5*sin(2*PI*1000*t)*({tone})':s=48000:d={seconds}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=s=640x360:r=30:d={seconds}{draw}", "-f", "lavfi", "-i", audio,
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(path)], check=True)


class Pure(unittest.TestCase):
    def test_marker_crop_matches_recorder(self):
        # Raunaechte-Aufnahme 1246x700: Feld 240x140 mittig, 8 px Rand
        self.assertEqual(st.marker_crop(1246, 700), (511, 273, 224, 124))
        self.assertIsNone(st.marker_crop(90, 60))

    def test_scene_audio_shift_and_silence(self):
        rate = st.RATE
        pcm = b"".join(int(i // rate + 1).to_bytes(2, "little") * 2 for i in range(3 * rate))
        scene = st.Scene(1.0, [], pcm, 0.0)               # Sekunde n hat den Wert n+1
        value = lambda pos, ms: scene.audio(pos, 1, ms)[0]  # noqa: E731
        self.assertEqual(value(0.5, 0), 2)
        self.assertEqual(value(0.5, 1000), 3)             # früher: späterer Ton rückt vor
        self.assertEqual(value(0.5, -1000), 1)
        self.assertEqual(scene.audio(0.5, 4, -2000), bytes(16))
        self.assertEqual(scene.audio(5.0, 4, 0), bytes(16))
        self.assertEqual(len(scene.audio(0.0, 1000, -999)), 4000)

    def test_time_left(self):
        self.assertEqual(st.time_left(0.5, 1.0), "")
        self.assertEqual(st.time_left(0.5, 30.0), "noch etwa 30 s")
        self.assertEqual(st.time_left(0.25, 100.0), "noch etwa 5 Min.")
        self.assertEqual(st.time_left(0.99, 100.0), "wird abgeschlossen")

    def test_preview_size_and_jpeg_split(self):
        self.assertEqual(st.preview_size((1246, 700)), (1246, 700))
        self.assertEqual(st.preview_size((1920, 1080)), (1280, 720))
        a, b = b"\xff\xd8a\xff\xd9", b"\xff\xd8bb\xff\xd9"
        self.assertEqual(st._jpeg_frames(a + b + a), [a, b, a])
        self.assertEqual(st._jpeg_frames(b""), [])

    def test_later_uses_delay(self):
        cmd = st.build_shift_command("a", "b", -250)
        self.assertIn("adelay=250:all=1", cmd)
        self.assertNotIn("-af", st.build_shift_command("a", "b", 250))

    def test_player_wraps_and_reports_heard_position(self):
        stream = Mock(latency=0.1, time=10.0)
        with patch.dict(sys.modules, sounddevice=types.SimpleNamespace(
                RawOutputStream=Mock(return_value=stream))):
            player = st.ScenePlayer(st.Scene(0.0, [], b"", 0.0), 0)
        n = int(st.SCENE_S * st.RATE) - 100
        player._pos = n
        out = bytearray(200 * 4)
        player._callback(out, 200, types.SimpleNamespace(outputBufferDacTime=10.5), None)
        self.assertEqual(player._pos, n + 200)
        self.assertAlmostEqual(player.position(), (n / st.RATE) - 0.5, places=3)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg fehlt")
class WithFfmpeg(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def shift(self, src, ms, cut):
        got = []
        dst = st.output_name(str(src))
        t = st.ShiftThread(str(src), dst, ms, cut, lambda *a: got.append(a))
        t.start()
        t.join(60)
        self.assertEqual(got, [("", dst)])
        return dst

    def test_measure_fix_and_measure_again(self):
        for late in (620, -180):
            src = self.dir / f"v{late}.mp4"
            make_video(src, late)
            info = st.video_info(str(src))
            self.assertEqual(info["size"], (640, 360))
            res = st.measure(str(src), info["size"])
            self.assertTrue(res["ok"], res)
            self.assertAlmostEqual(res["shift_ms"], late, delta=25)
            before = src.stat().st_size
            dst = self.shift(src, res["shift_ms"], 0.0)
            again = st.measure(dst, info["size"])
            self.assertTrue(again["ok"], again)
            self.assertAlmostEqual(again["shift_ms"], 0, delta=25)
            self.assertEqual(src.stat().st_size, before)
            short = self.shift(src, res["shift_ms"], res["cut_s"])
            self.assertFalse(st.measure(short, info["size"])["ok"])       # Marker ist weg
            self.assertAlmostEqual(st.video_info(short)["duration"], 24 - res["cut_s"], delta=0.7)

    def test_fast_cut_after_recording_keeps_sync(self):
        # Marker abschneiden und Ton verschieben, ohne irgendetwas neu zu kodieren.
        import calibration
        import syncfix
        src, dst = str(self.dir / "f.mp4"), str(self.dir / "f2.mp4")
        for late in (0, 330, 620):
            make_video(src, late)
            cmd = syncfix.build_fix_command(src, dst, 4.0, late)
            self.assertNotIn("aac", cmd)
            subprocess.run(cmd, check=True)
            frames, _ = calibration.read_video_info(dst, st.marker_crop(640, 360), max_seconds=3)
            flashes = calibration.flash_onsets(frames)
            beeps = calibration.read_audio_onsets(dst, max_seconds=3)
            self.assertEqual((len(flashes), len(beeps)), (2, 2))
            for f, b in zip(flashes, beeps):
                self.assertAlmostEqual(f, b, delta=0.035)

    def test_copied_audio_is_exact_even_without_edit_list(self):
        src, dst = str(self.dir / "n.mp4"), str(self.dir / "n2.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=320x180:r=30:d=20", "-f", "lavfi", "-i",
                        "aevalsrc='0.5*sin(2*PI*1000*t)*between(t,9.3,9.5)':s=48000:d=20",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-c:a", "aac",
                        src], check=True)
        self.assertTrue(st.video_info(src)["aac"])
        cmd = st.build_shift_command(src, dst, 777, 4.0, copy_audio=True)
        self.assertNotIn("aac", cmd)
        subprocess.run(cmd, check=True)

        def tone(*extra):
            pcm = subprocess.run(["ffmpeg", "-v", "error", *extra, "-i", dst, "-map", "0:a",
                                  "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar",
                                  "8000", "-f", "s16le", "-"], capture_output=True).stdout
            return next(i for i in range(0, len(pcm), 2) if abs(
                int.from_bytes(pcm[i:i + 2], "little", signed=True)) > 3000) / 16000
        self.assertAlmostEqual(tone(), 9.3 - 4.0 - 0.777, delta=0.004)
        self.assertAlmostEqual(tone("-ignore_editlist", "1"), 9.3 - 4.0 - 0.777, delta=0.026)

    def test_other_audio_is_encoded(self):
        self.assertIn("aac", st.build_shift_command("a", "b", 250))
        self.assertIn("aac", st.build_shift_command("a", "b", -250, copy_audio=True))

    def test_no_marker(self):
        src = self.dir / "ohne.mp4"
        make_video(src, 0, marker=False, seconds=9)
        self.assertFalse(st.measure(str(src), (640, 360))["ok"])

    def test_scene_and_cancel(self):
        src = self.dir / "s.mp4"
        make_video(src, 0, seconds=12)
        scene = st.load_scene(str(src), 2.0, (640, 360))
        self.assertAlmostEqual(len(scene.frames), st.SCENE_S * st.SCENE_FPS, delta=2)
        self.assertTrue(all(f[:2] == b"\xff\xd8" and f[-2:] == b"\xff\xd9" for f in scene.frames))
        peaks = scene.peaks(60, 0)
        self.assertGreater(peaks[7], 0.3)                 # Piepton bei 2,7 s
        self.assertLess(peaks[4], 0.05)
        got = []
        t = st.ShiftThread(str(src), str(self.dir / "x.mp4"), 0, 0.0, lambda *a: got.append(a[0]))
        t.cancel()
        t.run()
        self.assertEqual(got, ["abgebrochen"])
        self.assertFalse(os.path.exists(self.dir / "x.mp4"))


if __name__ == "__main__":
    unittest.main()
