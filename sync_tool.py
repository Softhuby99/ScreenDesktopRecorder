"""
sync_tool.py
============
Ton-Bild-Versatz in vorhandenen Videos beheben (GUI-frei, Oberfläche:
gui_sync.py).

  measure()       Versatz automatisch am Sync-Marker (3 Blitze + Pieptöne am
                  Anfang) messen - auch ohne Log und bei umbenannten Dateien.
  load_scene()    kurzer Ausschnitt (Bilder + Ton) in den Speicher, damit die
                  Vorschau beim Verschieben sofort reagiert.
  ShiftThread     neue Datei schreiben; das Original bleibt unverändert.

shift_ms > 0: der Ton wird FRÜHER abgespielt (behebt Ton, der nachhinkt).
"""

import array
import os
import re
import subprocess
import sys
import threading
import time

from calibration import evaluate, flash_onsets, read_audio_onsets, read_video_info
from config import AUDIO_BITRATE
from ffmpeg_utils import get_ffmpeg_path
from platform_utils import get_subprocess_flags
from syncfix import (
    COPY_AUDIO_ARGS, FileProgress, MARKER_BEEPS, check_fixed_file, choose_cut, coarse_lag,
    earliest_cut, pick_marker_flashes, probe_file,
)

MAX_SHIFT_MS = 5000
SCENE_S = 6.0
SCENE_FPS = 15
SCENE_MAX = (1280, 720)         # Vorschaubilder höchstens so groß (als JPEG im Speicher)
RATE = 48000
FRAME_BYTES = 4                 # Stereo, 16 Bit
MARKER_SEARCH_S = 20.0          # so weit vorn wird nach dem Marker gesucht
FLASH_MAX = (240, 140)          # wie gui_main.FLASH_W/FLASH_H
FLASH_INSET = 8

_AUDIO_RE = re.compile(r"Audio: (\w+)")
_SIZE_RE = re.compile(r"Video: .*?\b(\d{2,5})x(\d{2,5})\b")


def video_info(path: str, run=subprocess.run) -> dict:
    """{"duration", "video", "audio", "size": (Breite, Höhe) | None, "aac": Ton nur AAC}"""
    texts = []

    def keep(*args, **kwargs):
        proc = run(*args, **kwargs)
        texts.append((proc.stderr or b"").decode("utf-8", errors="ignore"))
        return proc
    info = probe_file(path, run=keep)
    m = _SIZE_RE.search(texts[0])
    info["size"] = (int(m.group(1)), int(m.group(2))) if m else None
    info["aac"] = set(_AUDIO_RE.findall(texts[0])) == {"aac"}
    return info


def marker_crop(width: int, height: int):
    """Innenfläche des Blinkfelds: es liegt immer mittig (gui_main._plan_flash_field)."""
    fw, fh = min(FLASH_MAX[0], width - 20), min(FLASH_MAX[1], height - 50)
    if fw < 80 or fh < 50:
        return None
    x, y = (width - fw) // 2, max(0, (height - fh) // 2 - 15)
    i = FLASH_INSET
    return x + i, y + i, fw - 2 * i, fh - 2 * i


def measure(path: str, size) -> dict:
    """
    {"ok", "shift_ms", "cut_s", "reason"}: cut_s = Schlüsselbild hinter dem
    Marker (dort lässt er sich ohne Neukodierung des Bildes abschneiden).
    """
    crop = marker_crop(*size) if size else None
    if crop is None:
        return {"ok": False, "reason": "Bild zu klein für den Marker"}
    frames, keys = read_video_info(path, crop, max_seconds=MARKER_SEARCH_S)
    flashes = pick_marker_flashes(flash_onsets(frames))
    if len(flashes) < MARKER_BEEPS:
        return {"ok": False, "reason": "Am Anfang ist kein Blinken zu sehen"}
    beeps = read_audio_onsets(path, max_seconds=MARKER_SEARCH_S)
    lag = coarse_lag(flashes, beeps) if beeps else 0.0
    res = evaluate(flashes, [b - lag for b in beeps], min_pairs=MARKER_BEEPS,
                   expected=MARKER_BEEPS)
    if not res["ok"]:
        return {"ok": False, "reason": "Die Pieptöne am Anfang sind nicht eindeutig zu hören"}
    return {"ok": True, "reason": "", "shift_ms": int(round(res["lateness_ms"] + lag * 1000)),
            "cut_s": choose_cut(keys, earliest_cut(flashes[-1] + 0.4, flashes[-1]))}


# ---------------------------------------------------------------------------
# Vorschau
# ---------------------------------------------------------------------------
class Scene:
    """Ausschnitt [start, start + SCENE_S]; der Ton reicht MAX_SHIFT_MS darüber hinaus."""

    def __init__(self, start: float, frames: list, pcm: bytes, pcm_start: float):
        self.start, self.frames = start, frames
        self.pcm, self.pcm_start = pcm, pcm_start      # pcm_start: Dateizeit von Sample 0

    def audio(self, pos_s: float, count: int, shift_ms: int) -> bytes:
        """count Stereo-Samples ab Szenenzeit pos_s; außerhalb der Datei Stille."""
        first = round((self.start + pos_s + shift_ms / 1000.0 - self.pcm_start) * RATE)
        lead = min(count, max(0, -first))
        a = max(0, first) * FRAME_BYTES
        data = self.pcm[a:a + (count - lead) * FRAME_BYTES]
        out = bytes(lead * FRAME_BYTES) + data
        return out + bytes(count * FRAME_BYTES - len(out))

    def frame_at(self, pos_s: float):
        if not self.frames:
            return None
        return self.frames[max(0, min(len(self.frames) - 1, int(pos_s * SCENE_FPS)))]

    def peaks(self, columns: int, shift_ms: int) -> list[float]:
        """Lautstärke je Spalte (0..1) über die ganze Szene."""
        per = max(1, int(SCENE_S * RATE / columns))
        samples = array.array("h")
        samples.frombytes(self.audio(0.0, per * columns, shift_ms))
        if sys.byteorder != "little":
            samples.byteswap()
        step = max(2, per // 60 * 2)                   # nicht jedes Sample: schwache Rechner
        return [max(map(abs, samples[c * per * 2:(c + 1) * per * 2:step]), default=0) / 32768.0
                for c in range(columns)]


def _jpeg_frames(raw: bytes) -> list:
    """Aneinandergehängte JPEG-Bilder trennen (Ende FFD9, direkt danach Anfang FFD8)."""
    parts = raw.split(b"\xff\xd9\xff\xd8")
    last = len(parts) - 1
    return [(b"\xff\xd8" if i else b"") + p + (b"\xff\xd9" if i < last else b"")
            for i, p in enumerate(parts) if p]


def preview_size(size) -> tuple[int, int]:
    """Größe der Vorschaubilder: wie das Video, aber höchstens SCENE_MAX, gerade Zahlen."""
    k = min(1.0, SCENE_MAX[0] / size[0], SCENE_MAX[1] / size[1])
    return tuple(max(2, round(v * k / 2) * 2) for v in size)


def load_scene(path: str, start: float, size, run=subprocess.run) -> Scene:
    w, h = preview_size(size)
    base = [get_ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "error"]
    flags = dict(capture_output=True, timeout=60, **get_subprocess_flags())
    video = run([*base, "-ss", f"{start:.3f}", "-t", f"{SCENE_S:.3f}", "-i", path, "-map", "0:v:0",
                 "-vf", f"fps={SCENE_FPS}:start_time=0,scale={w}:{h}",
                 "-c:v", "mjpeg", "-q:v", "4", "-pix_fmt", "yuvj420p", "-f", "image2pipe", "-"],
                **flags)
    margin = MAX_SHIFT_MS / 1000.0
    a0 = max(0.0, start - margin)
    audio = run([*base, "-ss", f"{a0:.3f}", "-t", f"{start - a0 + SCENE_S + margin:.3f}",
                 "-i", path, "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
                 "-ar", str(RATE), "-ac", "2", "-f", "s16le", "-"], **flags)
    frames = _jpeg_frames(video.stdout or b"")
    if not frames:
        raise OSError("Dieser Abschnitt lässt sich nicht lesen.")
    return Scene(start, frames, audio.stdout or b"", a0)


class ScenePlayer:
    """
    Spielt die Szene in Schleife. shift_ms darf sich während der Wiedergabe
    ändern. position() ist die gerade HÖRBARE Stelle (Ausgabelatenz
    abgezogen), daran richtet sich das Bild aus.
    """

    def __init__(self, scene: Scene, shift_ms: int):
        import sounddevice as sd
        self.scene, self.shift_ms = scene, shift_ms
        self._total = int(SCENE_S * RATE)
        self._pos = 0
        self._mark = (0, None)              # (Sample, Ausgabezeit) des letzten Blocks
        self._stream = sd.RawOutputStream(samplerate=RATE, channels=2, dtype="int16",
                                          callback=self._callback)
        self._stream.start()

    def _callback(self, out, frames, time_info, _status):
        dac = getattr(time_info, "outputBufferDacTime", 0.0) or None
        self._mark = (self._pos, dac)
        data, need = b"", frames
        while need:
            here = self._pos % self._total
            n = min(need, self._total - here)
            data += self.scene.audio(here / RATE, n, self.shift_ms)
            self._pos += n
            need -= n
        out[:] = data

    def position(self) -> float:
        pos, dac = self._mark
        if dac is None:
            now = pos - self._stream.latency * RATE
        else:
            now = pos + (self._stream.time - dac) * RATE
        return max(0.0, now) % self._total / RATE

    def stop(self):
        try:
            self._stream.abort()
            self._stream.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Neue Datei
# ---------------------------------------------------------------------------
def build_shift_command(src: str, dst: str, shift_ms: int, cut_s: float = 0.0,
                        max_s: float | None = None, copy_audio: bool = False) -> list:
    """
    Bild ab cut_s unverändert kopieren, Ton um shift_ms früher (negativ:
    später). copy_audio (nur bei AAC): auch den Ton nur kopieren, das dauert
    Sekunden statt Minuten. Muss vorn Stille dazu, wird er immer neu kodiert.
    max_s: nur so viel (Prüfausschnitt).
    """
    start = cut_s + shift_ms / 1000.0
    limit = ["-t", f"{max_s:.3f}"] if max_s else []
    cmd = [get_ffmpeg_path(), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-ss", f"{cut_s:.6f}", *limit, "-i", src,
           "-ss", f"{max(0.0, start):.6f}", *limit, "-i", src,
           "-map", "0:v:0", "-map", "1:a", "-c:v", "copy"]
    if start < 0:
        cmd += ["-af", f"adelay={round(-start * 1000)}:all=1"]
    elif copy_audio:
        return cmd + [*COPY_AUDIO_ARGS, "-movflags", "+faststart", dst]
    return cmd + ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-movflags", "+faststart", dst]


def build_clip_command(src: str, dst: str, shift_ms: int, start_s: float,
                       length_s: float = 15.0) -> list:
    """Kurzer Ausschnitt zum Prüfen im normalen Videoplayer (Bild neu kodiert: bildgenau)."""
    cmd = build_shift_command(src, dst, shift_ms, start_s, length_s)
    i = cmd.index("-c:v")
    cmd[i:i + 2] = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
                    "-pix_fmt", "yuv420p"]
    return cmd


def time_left(progress: float, elapsed_s: float) -> str:
    """Restzeit in Worten; leer, solange sie noch nicht abschätzbar ist."""
    if elapsed_s < 2.0 or progress < 0.02:
        return ""
    if progress >= 0.99:
        return "wird abgeschlossen"
    left = elapsed_s * (1.0 - progress) / progress
    if left < 60:
        return f"noch etwa {max(5, round(left / 5) * 5)} s"
    return f"noch etwa {round(left / 60)} Min."


def background_flags() -> dict:
    """Wie get_subprocess_flags, aber nachrangig: eine Aufnahme nebenher geht vor."""
    flags = get_subprocess_flags()
    if "creationflags" in flags:
        flags["creationflags"] |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    return flags


def output_name(path: str) -> str:
    root, _ext = os.path.splitext(path)
    n, out = 1, f"{root}_sync.mp4"
    while os.path.exists(out):
        n += 1
        out = f"{root}_sync{n}.mp4"
    return out


class ShiftThread(threading.Thread):
    """
    Schreibt die verschobene Kopie. on_finish(fehlertext | "", ausgabepfad).
    cancel()/kill()/progress() wie syncfix.SyncFixThread.
    """

    def __init__(self, src: str, dst: str, shift_ms: int, cut_s: float, on_finish,
                 popen=subprocess.Popen, probe=probe_file):
        super().__init__(daemon=True)
        self.src, self.dst, self.shift_ms, self.cut_s = src, dst, shift_ms, cut_s
        self._on_finish, self._popen, self._probe = on_finish, popen, probe
        self._tmp = os.path.splitext(dst)[0] + ".tmp.mp4"
        self._progress = FileProgress(src, self._tmp)
        self._began = time.monotonic()
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._process = None

    def cancel(self):
        with self._lock:
            self._cancelled.set()
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    kill = cancel

    def progress(self) -> float:
        return self._progress.value()

    def time_left(self) -> str:
        return time_left(self.progress(), time.monotonic() - self._began)

    def _work(self) -> str:
        info = video_info(self.src)
        with self._lock:
            if self._cancelled.is_set():
                return "abgebrochen"
            self._process = self._popen(
                build_shift_command(self.src, self._tmp, self.shift_ms, self.cut_s,
                                    copy_audio=info["aac"]),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                **background_flags())
        _out, err = self._process.communicate()
        self._progress.done()
        if self._cancelled.is_set():
            return "abgebrochen"
        if self._process.returncode != 0:
            lines = (err or b"").decode("utf-8", errors="ignore").strip().splitlines()
            return lines[-1] if lines else "FFmpeg-Fehler"
        problem = check_fixed_file(info, self._probe(self._tmp), self.cut_s,
                                   tolerance_s=2.0 + abs(self.shift_ms) / 1000.0)
        if not problem:
            os.replace(self._tmp, self.dst)
        return problem

    def run(self):
        try:
            problem = self._work()
        except Exception as exc:
            problem = str(exc) or type(exc).__name__
        try:
            os.remove(self._tmp)
        except OSError:
            pass
        self._on_finish(problem, self.dst)
