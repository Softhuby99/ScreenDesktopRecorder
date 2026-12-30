"""
loopback.py
===========
Systemton (WASAPI-Loopback) digital abgreifen und FFmpeg als lückenlosen
PCM-Strom über eine lokale TCP-Verbindung liefern (GUI-frei).

Warum so (siehe plan-systemton.md):
  * FFmpeg (gyan-Build) kann unter Windows keinen WASAPI-Loopback lesen,
    dshow kennt ihn nur, wenn der Treiber "Stereomix" anbietet.
  * PyAudioWPatch (PortAudio-Fork, Apache-2.0, ohne NumPy) bietet für jedes
    Wiedergabegerät ein Loopback-Gegenstück.
  * stdin von FFmpeg ist für das saubere Stoppen ('q') belegt -> TCP:
    FFmpeg verbindet sich als Client zu 127.0.0.1:<port>.
  * WASAPI-Loopback liefert in Stille KEINE Daten. Der Schreib-Thread gibt
    deshalb im Takt der Systemuhr fortlaufend PCM aus und füllt Lücken mit
    Nullen - sonst würde die Tonspur in Stillephasen schrumpfen.

Gemeinsame Uhr mit dem Bild (wait_for_picture=True):
  * FFmpeg öffnet erst den Ton, dann die Bildquelle (auf dem Notebook
    0,6-1,4 s später), lässt in der Datei aber beide bei 0 beginnen -> der
    Ton hinkte um genau diese Zeit hinterher.
  * Deshalb meldet die Bildquelle die Uhrzeit ihres ersten Bildes
    (ffmpeg_utils.PICTURE_CLOCK_EXPR, eine Zeile auf stderr ->
    on_ffmpeg_line). Das ist der Nullpunkt; jeder Tonblock kommt an die
    Stelle, die zu seiner Ankunftszeit gehört.
  * Der Schreib-Thread läuft DELAY_S hinter der Uhr. So bleibt Zeit für
    verspätete Blöcke, ohne dass der Ton in der Datei später liegt.
"""

import re
import shutil
import socket
import subprocess
import sys
import threading
import time

from ffmpeg_utils import input_queue_args

# Ausgabe von PICTURE_CLOCK_EXPR: Unix-Zeit in Mikrosekunden
_PICTURE_CLOCK_RE = re.compile(r"(?:^|\]\s*)(\d{16})\.\d+\s*$")

DELAY_S = 0.15              # so weit läuft die Ausgabe hinter der Uhr her
MAX_BUFFER_S = 30.0         # Obergrenze, falls FFmpeg lange nichts abnimmt
HISTORY_S = 10.0            # so viel Ton wird bis zum ersten Bild aufgehoben
DRIFT_WINDOW_S = 3.0        # über so lange wird die Lage gegen die Uhr beurteilt
DRIFT_TOL_S = 0.03          # erst ab dieser Abweichung wird nachgestellt
PREROLL_S = 0.1             # Stille, damit FFmpeg den Eingang öffnet und weitermacht
PICTURE_TIMEOUT_S = 8.0     # so lange auf das erste Bild warten, dann ohne gemeinsame Uhr
TICK_S = 0.01               # Schreibtakt
CONNECT_TIMEOUT_S = 20.0    # so lange darf FFmpeg zum Verbinden brauchen


class LoopbackUnavailable(RuntimeError):
    """Systemton lässt sich auf diesem Gerät nicht abgreifen."""


# ---------------------------------------------------------------------------
# Backend: PyAudioWPatch (nur Windows)
# ---------------------------------------------------------------------------
class PyAudioWPatchBackend:
    """Öffnet den Loopback des Windows-Standard-Wiedergabegeräts."""

    def __init__(self):
        self._pa = None
        self._stream = None

    def open(self, on_data):
        """
        Startet die Aufnahme. on_data(bytes) wird aus dem Audio-Thread mit
        int16-PCM (Kanäle verschränkt) aufgerufen.
        :return: {"name", "rate", "channels"}
        """
        try:
            import pyaudiowpatch as pyaudio
        except Exception as exc:
            raise LoopbackUnavailable(f"PyAudioWPatch fehlt ({exc})") from exc
        try:
            self._pa = pyaudio.PyAudio()
            dev = self._pa.get_default_wasapi_loopback()
        except Exception as exc:
            self.close()
            raise LoopbackUnavailable(f"kein WASAPI-Loopback gefunden ({exc})") from exc
        rate = int(round(float(dev.get("defaultSampleRate") or 48000)))
        channels = max(1, int(dev.get("maxInputChannels") or 2))

        def callback(in_data, frame_count, time_info, status):
            try:
                on_data(bytes(in_data))
            except Exception:
                pass
            return (None, pyaudio.paContinue)

        try:
            self._stream = self._pa.open(
                format=pyaudio.paInt16, channels=channels, rate=rate, input=True,
                input_device_index=int(dev["index"]), frames_per_buffer=int(rate * 0.01),
                stream_callback=callback,
            )
            self._stream.start_stream()
        except Exception as exc:
            self.close()
            raise LoopbackUnavailable(f"Loopback lässt sich nicht öffnen ({exc})") from exc
        name = str(dev.get("name", "")).replace(" [Loopback]", "").strip()
        return {"name": name, "rate": rate, "channels": channels}

    def close(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            for fn in (stream.stop_stream, stream.close):
                try:
                    fn()
                except Exception:
                    pass
        pa, self._pa = self._pa, None
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Linux: PulseAudio/PipeWire-"Monitor" direkt von FFmpeg lesen lassen
# ---------------------------------------------------------------------------
DEFAULT_MONITOR = "@DEFAULT_MONITOR@"


def default_monitor_source(run=subprocess.run) -> tuple[str, str]:
    """
    Monitor-Quelle des Standard-Wiedergabegeräts ermitteln.
    :return: (FFmpeg-Quellname, Anzeigename)
    Ohne pactl (oder bei Fehler) den von PulseAudio und pipewire-pulse
    verstandenen Platzhalter @DEFAULT_MONITOR@.
    """
    if shutil.which("pactl") is None and run is subprocess.run:
        return DEFAULT_MONITOR, "Standard-Wiedergabegerät"
    try:
        out = run(["pactl", "get-default-sink"], capture_output=True, text=True,
                  timeout=3).stdout.strip()
    except Exception:
        out = ""
    if not out:
        return DEFAULT_MONITOR, "Standard-Wiedergabegerät"
    return f"{out}.monitor", out


class PulseMonitorSource:
    """
    Systemton unter Linux: Jedes Wiedergabegerät hat in PulseAudio/PipeWire
    eine "Monitor"-Quelle mit genau dem Ton, der gerade abgespielt wird.
    FFmpeg liest sie direkt (-f pulse) - ohne Hilfs-Thread und TCP-Brücke.
    Gleiche Schnittstelle wie LoopbackSource (start/pause/resume/stop/summary).
    Pause: FFmpeg wird angehalten (SIGSTOP), wie beim Mikrofon.
    """

    def __init__(self, resolve=default_monitor_source):
        self._resolve = resolve
        self.info: dict = {}
        self.error = ""
        self.disconnect_reason = ""

    def start(self) -> list:
        source, name = self._resolve()
        self.info = {"name": name, "source": source}
        return self.ffmpeg_input_args(source)

    @staticmethod
    def ffmpeg_input_args(source: str) -> list:
        return ["-f", "pulse", *input_queue_args(1024), "-i", source]

    def pause(self):
        pass

    def resume(self):
        pass

    def stop(self):
        pass

    def summary(self) -> str:
        if not self.info:
            return "nicht verfügbar"
        return f"{self.info.get('name') or '?'} (PulseAudio-Monitor: {self.info['source']})"


def default_system_source_factory():
    """Passende Systemton-Quelle für dieses Betriebssystem."""
    if sys.platform.startswith("win"):
        return LoopbackSource()
    return PulseMonitorSource()


# ---------------------------------------------------------------------------
# Taktgeber (rein rechnerisch, testbar)
# ---------------------------------------------------------------------------
class TimedBuffer:
    """
    Ordnet Tonblöcke nach ihrer Ankunftszeit auf der Zeitachse der Aufnahme ein.

    push(data, now)  Block, der gerade (now, Sekunden) angekommen ist
    begin(origin)    Nullpunkt der Zeitachse; vorher wird nur gesammelt
    take(frames)     die nächsten Frames; Fehlendes wird Stille

    Nach einer Lücke bestimmt die Ankunftszeit die Stelle. Danach laufen die
    Blöcke lückenlos weiter, und nur eine anhaltende Abweichung (Soundkarte
    läuft anders als die Systemuhr) wird in kleinen Schritten ausgeglichen.
    """

    def __init__(self, rate: int, channels: int):
        self.frame_bytes = 2 * channels
        self.rate = rate
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._origin = None
        self._last_push = 0.0
        self._pos = 0                   # Frames, die schon ausgegeben sind
        self._placed = False            # hängt der Puffer an der richtigen Stelle?
        self._drift = None              # (Fensterbeginn, kleinster Rückstand in Frames)
        self.silence_frames = 0
        self.dropped_frames = 0
        self.adjusted_frames = 0        # Summe aller Nachstellungen (Betrag)

    def _drop(self, frames: int) -> int:
        n = max(0, min(frames, len(self._buf) // self.frame_bytes))
        del self._buf[:n * self.frame_bytes]
        return n

    def _behind(self, now: float) -> int:
        """Frames, um die das Pufferende vor (<0) oder hinter (>0) der Uhr liegt."""
        return round((now - self._origin) * self.rate) - (
            self._pos + len(self._buf) // self.frame_bytes)

    def begin(self, origin: float):
        with self._lock:
            self._origin = origin
            if self._buf:
                self._align(self._behind(self._last_push))
                self._placed = True

    def _align(self, behind: int):
        """Pufferanfang so versetzen, dass das Ende zur Uhr passt."""
        if behind > 0:
            self._buf[:0] = bytes(behind * self.frame_bytes)
            self.silence_frames += behind
        elif behind < 0:
            self._drop(-behind)

    def push(self, data: bytes, now: float):
        with self._lock:
            first = not self._placed
            if first and self._origin is not None:
                self._buf.clear()
            self._buf += data
            self._last_push = now
            if self._origin is None:
                self._drop(len(self._buf) // self.frame_bytes - int(HISTORY_S * self.rate))
                return
            behind = self._behind(now)
            if first:
                self._align(behind)
                self._placed, self._drift = True, None
                return
            self._watch_drift(behind, now)
            self.dropped_frames += self._drop(          # nur bei echtem Überlauf > 0
                len(self._buf) // self.frame_bytes - int(MAX_BUFFER_S * self.rate))

    def _watch_drift(self, behind: int, now: float):
        # Der pünktlichste Block im Fenster zählt: einzelne verspätete sind
        # normal und kein Grund, etwas zu verschieben.
        start, least = self._drift or (now, behind)
        least = min(least, behind)
        if now - start < DRIFT_WINDOW_S:
            self._drift = (start, least)
            return
        self._drift = None
        if abs(least) > DRIFT_TOL_S * self.rate:
            self._align(least)
            self.adjusted_frames += abs(least)

    def clear(self):
        with self._lock:
            self._buf.clear()
            self._placed, self._drift = False, None

    def take(self, frames: int) -> bytes:
        want = frames * self.frame_bytes
        with self._lock:
            out = bytes(self._buf[:want])
            del self._buf[:want]
            self._pos += frames
            missing = want - len(out)
            if missing:
                self._placed = False        # Lücke: der nächste Block wird neu eingeordnet
                self.silence_frames += missing // self.frame_bytes
            return out + bytes(missing)


# ---------------------------------------------------------------------------
# Quelle für FFmpeg
# ---------------------------------------------------------------------------
class LoopbackSource:
    """
    start() öffnet Loopback + TCP-Server und gibt die FFmpeg-Eingabeparameter
    zurück. Der Schreib-Thread wartet auf FFmpegs Verbindung und liefert dann
    fortlaufend PCM im Takt der Systemuhr. pause()/resume() verwerfen den Ton
    der Pause. stop() beendet alles (idempotent).
    """

    def __init__(self, backend=None, clock=time.monotonic, sleep=time.sleep,
                 wait_for_picture: bool = False):
        self._backend = backend or PyAudioWPatchBackend()
        self._clock, self._sleep = clock, sleep
        self._server = None
        self._conn = None
        self._thread = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._buffer: TimedBuffer | None = None
        # True: Nullpunkt ist das erste Bild (siehe Modulkopf)
        self.wait_for_picture = wait_for_picture
        self._picture_at = None
        self._picture_seen = threading.Event()
        self.clock_note = ""
        self.info: dict = {}
        self.error = ""
        self.sent_frames = 0
        self.connected = False
        # Ende der Verbindung (normal beim Stoppen von FFmpeg) - kein Fehler
        self.disconnect_reason = ""

    # -- Öffentliche API ----------------------------------------------------
    def start(self) -> list:
        self.info = self._backend.open(self._on_data_placeholder)
        self._buffer = TimedBuffer(self.info["rate"], self.info["channels"])
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self._server.settimeout(0.2)
        port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="LoopbackWriter")
        self._thread.start()
        return self.ffmpeg_input_args(port)

    def ffmpeg_input_args(self, port: int) -> list:
        return [
            "-f", "s16le", "-ar", str(self.info["rate"]), "-ac", str(self.info["channels"]),
            *input_queue_args(1024),
            # Nicht vorab "proben": das Format ist vollständig angegeben. Sonst
            # liest FFmpeg beim Öffnen sekundenlang im Echtzeit-Takt Daten,
            # bevor die übrigen Eingänge starten -> Systemton zu früh.
            "-probesize", "32", "-analyzeduration", "0",
            "-i", f"tcp://127.0.0.1:{port}",
        ]

    def on_ffmpeg_line(self, line: str):
        """Jede stderr-Zeile von FFmpeg: enthält irgendwann die Uhrzeit des ersten Bildes."""
        if self._picture_seen.is_set():
            return
        m = _PICTURE_CLOCK_RE.search(line)
        if m:
            age = time.time() - int(m.group(1)) / 1e6
            if -1.0 < age < 60.0:
                self._picture_at = self._clock() - age
                self._picture_seen.set()

    def pause(self):
        self._paused.set()
        if self._buffer:
            self._buffer.clear()

    def resume(self):
        if self._buffer:
            self._buffer.clear()
        self._paused.clear()

    def stop(self):
        self._stop.set()
        try:
            self._backend.close()
        except Exception:
            pass
        for sock in (self._conn, self._server):
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2)

    def summary(self) -> str:
        """Zeile fürs Aufnahme-Log."""
        if not self.info:
            return "nicht verfügbar"
        b = self._buffer
        rate = self.info["rate"]
        parts = [f"{self.info.get('name') or '?'} ({rate} Hz, {self.info['channels']} Kan.)"]
        if b is not None:
            parts.append(f"Stille aufgefüllt {b.silence_frames / rate:.1f} s")
            parts.append(f"verworfen {b.dropped_frames / rate * 1000:.0f} ms")
            parts.append(f"an die Uhr angepasst {b.adjusted_frames / rate * 1000:.0f} ms")
        if self.clock_note:
            parts.append(self.clock_note)
        if self.error:
            parts.append(f"Fehler: {self.error}")
        return ", ".join(parts)

    # -- Intern ---------------------------------------------------------------
    def _on_data_placeholder(self, data: bytes):
        # Bis start() den Puffer angelegt hat, laufende Daten ignorieren.
        b = self._buffer
        if b is not None and not self._paused.is_set():
            b.push(data, self._clock())

    def _accept(self) -> bool:
        deadline = self._clock() + CONNECT_TIMEOUT_S
        while not self._stop.is_set():
            try:
                conn, _addr = self._server.accept()
            except socket.timeout:
                if self._clock() > deadline:
                    self.error = "FFmpeg hat sich nicht verbunden"
                    return False
                continue
            except OSError:
                return False
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._conn = conn
            self.connected = True
            return True
        return False

    def _run(self):
        if not self._accept():
            return
        rate = self.info["rate"]
        t0 = self._clock()                  # Nullpunkt der Tonspur
        paused_total = 0.0
        pause_start = None
        try:
            if self.wait_for_picture:
                t0 = self._wait_for_picture(rate, t0)
            self._buffer.begin(t0)
            while not self._stop.is_set():
                now = self._clock()
                # Mit Bild zählt die Pause mit: die Bildquelle stempelt nach der
                # Uhr, in der Datei steht dort ein Standbild. Der Ton schweigt so
                # lange, sonst liefe er danach um die Pausenlänge voraus.
                if self._paused.is_set() and not self.wait_for_picture:
                    if pause_start is None:
                        pause_start = now
                    self._sleep(TICK_S)
                    continue
                if pause_start is not None:
                    paused_total += now - pause_start
                    pause_start = None
                    self._buffer.begin(t0 + paused_total)
                due = int((now - t0 - paused_total - DELAY_S) * rate) - self.sent_frames
                if due > 0:
                    # Nach langer Blockade in Portionen nachliefern.
                    self._send(min(due, rate // 2))
                self._sleep(TICK_S)
        except OSError as exc:
            # FFmpeg hat die Verbindung geschlossen (beim Stoppen normal).
            # Ob das ein Fehler war, entscheidet der Aufrufer (lief FFmpeg
            # da noch?); hier nur festhalten.
            if not self._stop.is_set():
                self.disconnect_reason = str(exc)

    def _send(self, frames: int):
        self._conn.sendall(self._buffer.take(frames))
        self.sent_frames += frames

    def _wait_for_picture(self, rate: int, connected_at: float) -> float:
        """Uhrzeit des ersten Bildes; bis dahin bekommt FFmpeg nur etwas Stille."""
        self._send(int(PREROLL_S * rate))
        while not self._stop.is_set() and not self._picture_seen.wait(0.02):
            if self._clock() - connected_at > PICTURE_TIMEOUT_S:
                self.clock_note = "ACHTUNG: Startzeit des Bildes nicht gemeldet, keine gemeinsame Uhr"
                return connected_at
        if self._picture_at is None:
            return connected_at
        self.clock_note = (f"gemeinsame Uhr mit dem Bild (Bild startete "
                           f"{(self._picture_at - connected_at) * 1000:.0f} ms nach dem Ton)")
        return self._picture_at
