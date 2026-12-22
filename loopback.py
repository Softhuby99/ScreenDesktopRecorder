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
"""

import shutil
import socket
import subprocess
import sys
import threading
import time

from ffmpeg_utils import input_queue_args

TARGET_BUFFER_S = 0.05      # so viel Puffer, bevor echte Daten ausgegeben werden
MAX_BUFFER_S = 0.25         # mehr Gepuffertes wird verworfen (Taktdrift, Stau)
TICK_S = 0.01               # Schreibtakt
CONNECT_TIMEOUT_S = 20.0    # so lange darf FFmpeg zum Verbinden brauchen
START_PHASE_S = 2.0         # so lange nach dem Verbinden zählt Verworfenes als "Start"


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
class PacedBuffer:
    """
    Puffer zwischen unregelmäßig ankommenden Daten und gleichmäßiger Ausgabe.

    take(frames) liefert immer genau frames Frames: zuerst gepufferte Daten,
    der Rest Stille. Bevor echte Daten nach einer Stille ausgegeben werden,
    wird gewartet, bis TARGET_BUFFER_S beisammen ist (gegen Knacksen durch
    stoßweise Lieferung). Über MAX_BUFFER_S wird Altes verworfen.
    """

    def __init__(self, rate: int, channels: int):
        self.frame_bytes = 2 * channels
        self.rate = rate
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._primed = False
        self.dropped_frames = 0
        # Aufteilung von dropped_frames: Rückstau beim Start (harmlos, FFmpeg
        # öffnet noch die anderen Eingänge) vs. während der laufenden Aufnahme
        # (Taktdrift/Stau - hörbarer Sprung möglich).
        self.running = False
        self.dropped_start_frames = 0
        self.dropped_running_frames = 0
        self.silence_frames = 0

    def push(self, data: bytes):
        with self._lock:
            self._buf += data
            limit = int(MAX_BUFFER_S * self.rate) * self.frame_bytes
            if len(self._buf) > limit:
                keep = int(TARGET_BUFFER_S * self.rate) * self.frame_bytes
                cut = len(self._buf) - keep
                cut -= cut % self.frame_bytes
                del self._buf[:cut]
                n = cut // self.frame_bytes
                self.dropped_frames += n
                if self.running:
                    self.dropped_running_frames += n
                else:
                    self.dropped_start_frames += n

    def clear(self):
        with self._lock:
            self._buf.clear()
            self._primed = False

    def take(self, frames: int) -> bytes:
        want = frames * self.frame_bytes
        with self._lock:
            if not self._primed:
                if len(self._buf) >= int(TARGET_BUFFER_S * self.rate) * self.frame_bytes:
                    self._primed = True
                else:
                    self.silence_frames += frames
                    return bytes(want)
            n = min(want, len(self._buf))
            n -= n % self.frame_bytes
            out = bytes(self._buf[:n])
            del self._buf[:n]
            if n < want:
                self._primed = False          # leergelaufen: wieder vorpuffern
                self.silence_frames += (want - n) // self.frame_bytes
                out += bytes(want - n)
            return out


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

    def __init__(self, backend=None, clock=time.monotonic, sleep=time.sleep):
        self._backend = backend or PyAudioWPatchBackend()
        self._clock, self._sleep = clock, sleep
        self._server = None
        self._conn = None
        self._thread = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._buffer: PacedBuffer | None = None
        self.info: dict = {}
        self.error = ""
        self.sent_frames = 0
        self.connected = False
        # Ende der Verbindung (normal beim Stoppen von FFmpeg) - kein Fehler
        self.disconnect_reason = ""

    # -- Öffentliche API ----------------------------------------------------
    def start(self) -> list:
        self.info = self._backend.open(self._on_data_placeholder)
        self._buffer = PacedBuffer(self.info["rate"], self.info["channels"])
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
            parts.append(f"verworfen beim Start {b.dropped_start_frames / rate * 1000:.0f} ms"
                         f" (normal), während der Aufnahme "
                         f"{b.dropped_running_frames / rate * 1000:.0f} ms")
        if self.error:
            parts.append(f"Fehler: {self.error}")
        return ", ".join(parts)

    # -- Intern ---------------------------------------------------------------
    def _on_data_placeholder(self, data: bytes):
        # Bis start() den Puffer angelegt hat, laufende Daten ignorieren.
        b = self._buffer
        if b is not None and not self._paused.is_set():
            b.push(data)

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
        t0 = self._clock()
        paused_total = 0.0
        pause_start = None
        try:
            while not self._stop.is_set():
                now = self._clock()
                if self._paused.is_set():
                    if pause_start is None:
                        pause_start = now
                    self._sleep(TICK_S)
                    continue
                if pause_start is not None:
                    paused_total += now - pause_start
                    pause_start = None
                if not self._buffer.running and now - t0 >= START_PHASE_S:
                    self._buffer.running = True
                due = int((now - t0 - paused_total) * rate) - self.sent_frames
                if due > 0:
                    # Nach langer Blockade (z. B. suspendiertes FFmpeg ohne
                    # pause()) nicht mehr als 0,5 s auf einmal nachschieben.
                    due = min(due, rate // 2)
                    self._conn.sendall(self._buffer.take(due))
                    self.sent_frames += due
                self._sleep(TICK_S)
        except OSError as exc:
            # FFmpeg hat die Verbindung geschlossen (beim Stoppen normal).
            # Ob das ein Fehler war, entscheidet der Aufrufer (lief FFmpeg
            # da noch?); hier nur festhalten.
            if not self._stop.is_set():
                self.disconnect_reason = str(exc)
