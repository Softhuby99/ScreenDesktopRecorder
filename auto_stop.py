"""
auto_stop.py
============
Aufnahme-Timer (GUI-frei): Dauer prüfen, Restzeit anzeigen und die Aktion am
Ende - nur stoppen, PC herunterfahren oder Ruhemodus.

Sicherheitsregeln (umgesetzt in gui_main):
  - Herunterfahren/Ruhemodus nur, wenn der TIMER die Aufnahme beendet hat und
    die Datei fertig gespeichert ist - nie nach einem Stopp von Hand oder
    nach einem Fehler.
  - Vorher läuft ein Countdown, der sich abbrechen lässt.
  - Herunterfahren ohne Zwang (/f): Programme mit ungespeicherten Daten
    dürfen es anhalten.
"""

import subprocess

from platform_utils import IS_WINDOWS, get_subprocess_flags

ACTION_STOP = "stop"
ACTION_SHUTDOWN = "shutdown"
ACTION_SLEEP = "sleep"

ACTION_LABELS = {
    ACTION_STOP: "Aufnahme beenden",
    ACTION_SHUTDOWN: "Beenden + PC herunterfahren",
    ACTION_SLEEP: "Beenden + Ruhemodus",
}
_SHORT = {ACTION_STOP: "", ACTION_SHUTDOWN: ", dann herunterfahren",
          ACTION_SLEEP: ", dann Ruhemodus"}

MAX_MINUTES = 24 * 60
COUNTDOWN_SECONDS = 60


def action_from_label(label: str) -> str:
    return next((a for a, text in ACTION_LABELS.items() if text == label), ACTION_STOP)


def parse_duration(hours: str, minutes: str) -> int | None:
    """Dauer in Sekunden; None bei ungültiger Eingabe, 0 oder mehr als 24 Stunden."""
    try:
        h, m = int(hours.strip() or 0), int(minutes.strip() or 0)
    except ValueError:
        return None
    if h < 0 or m < 0 or not 1 <= h * 60 + m <= MAX_MINUTES:
        return None
    return (h * 60 + m) * 60


def format_duration(seconds: int) -> str:
    h, m = divmod(seconds // 60, 60)
    return " ".join(([f"{h} Std."] if h else []) + ([f"{m} Min."] if m else []))


def remaining_text(remaining_s: float, action: str) -> str:
    """Zeile im Mini-Bedienfeld, z. B. "Stoppt in 1:05:00, dann herunterfahren"."""
    total = max(0, int(remaining_s + 0.999))
    h, rest = divmod(total, 3600)
    clock = f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60:02d}:{rest % 60:02d}"
    return f"Stoppt in {clock}{_SHORT[action]}"


# ---------------------------------------------------------------------------
# Energie-Aktionen
# ---------------------------------------------------------------------------
def _run(cmd: list) -> None:
    result = subprocess.run(cmd, capture_output=True, timeout=30, **get_subprocess_flags())
    if result.returncode != 0:
        text = (result.stderr or result.stdout or b"").decode("utf-8", errors="ignore").strip()
        raise OSError(text or f"{cmd[0]} meldet Code {result.returncode}")


def _windows_sleep() -> None:
    """Energiesparmodus (S3) über powrprof; sonst Ruhezustand."""
    import ctypes
    from ctypes import wintypes

    # SetSuspendState verlangt das Recht SeShutdownPrivilege (sonst Fehler 1314).
    class Luid(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]

    class Privileges(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("luid", Luid), ("attributes", wintypes.DWORD)]

    advapi, kernel = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.HANDLE)]
    advapi.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                             ctypes.POINTER(Luid)]
    advapi.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL,
                                             ctypes.POINTER(Privileges), wintypes.DWORD,
                                             ctypes.c_void_p, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    token = wintypes.HANDLE()
    if advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(token)):
        try:
            priv = Privileges(1, Luid(), 0x00000002)          # SE_PRIVILEGE_ENABLED
            if advapi.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(priv.luid)):
                advapi.AdjustTokenPrivileges(token, False, ctypes.byref(priv), 0, None, None)
        finally:
            kernel.CloseHandle(token)

    suspend = ctypes.WinDLL("powrprof").SetSuspendState
    suspend.argtypes = [ctypes.c_ubyte] * 3
    suspend.restype = ctypes.c_ubyte
    if not suspend(0, 0, 0):                                  # kehrt erst nach dem Aufwachen zurück
        _run(["shutdown", "/h"])


def perform(action: str) -> None:
    """
    Führt die Aktion aus (in einem Hintergrund-Thread aufrufen: der Ruhemodus
    kehrt erst nach dem Aufwachen zurück). :raises Exception: mit Klartext
    """
    if action == ACTION_SHUTDOWN:
        # /t 0 ist wichtig: jede Wartezeit > 0 schließt /f (erzwingen) mit ein.
        _run(["shutdown", "/s", "/t", "0"] if IS_WINDOWS else ["systemctl", "poweroff"])
    elif action == ACTION_SLEEP:
        if IS_WINDOWS:
            _windows_sleep()
        else:
            _run(["systemctl", "suspend"])


def keep_awake(on: bool) -> None:
    """
    Windows: Standby und Bildschirm-Aus während einer Timer-Aufnahme
    verhindern (sonst bricht eine unbeaufsichtigte Aufnahme ab bzw. wird
    schwarz). Gilt je Thread - an und aus im selben (GUI-)Thread aufrufen.
    """
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000003 if on else 0x80000000)
    except Exception:
        pass
