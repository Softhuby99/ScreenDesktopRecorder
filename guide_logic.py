"""
guide_logic.py
==============
Ablauf des geführten Assistenten (gui_guide.GuideView) - GUI-frei, damit er
ohne Display testbar ist (tests/test_guide.py).

Beim ersten Start: Willkommen -> Ton -> Systemtest -> ggf. Mikrofon
kalibrieren, danach die eigentliche Aufnahme. Der Systemtest kommt bewusst
VOR der Kalibrierung: diese misst mit Bildrate und Preset der echten Aufnahme.
Später nur noch: Was aufnehmen? -> Bereich -> Starten.
"""

from dataclasses import dataclass

STEP_WELCOME = "welcome"
STEP_SOUND = "sound"
STEP_BENCH = "bench"
STEP_CALIB = "calib"
STEP_KIND = "kind"
STEP_AREA = "area"
STEP_START = "start"

FLOW_SETUP = "setup"      # Ersteinrichtung + erste Aufnahme
FLOW_RECORD = "record"    # nur Aufnahme
FLOW_SOUND = "sound"      # Ton ändern, von der Startseite aus

VIEW_GUIDE = "guide"
VIEW_EXPERT = "expert"


@dataclass
class GuideContext:
    flow: str = FLOW_RECORD
    audio_only: bool = False
    calib_needed: bool = False


def needs_calibration(is_windows: bool, mic_ident: str | None, mic_is_system: bool,
                      has_offset: bool, skipped: bool) -> bool:
    """
    Nur Mikrofone ohne gespeicherten Versatz. Der Systemton braucht keine
    Kalibrierung: sein Versatz wird in jeder Aufnahme gemessen (syncfix.py).
    """
    return bool(is_windows and mic_ident and not mic_is_system
                and not has_offset and not skipped)


def plan_steps(ctx: GuideContext) -> list[str]:
    """Alle Schritte des aktuellen Ablaufs in Reihenfolge."""
    if ctx.flow == FLOW_SOUND:
        calib = ctx.calib_needed and not ctx.audio_only   # Versatz gilt nur für Video
        return [STEP_SOUND] + ([STEP_CALIB] if calib else []) + [STEP_START]
    steps = []
    if ctx.flow == FLOW_SETUP:
        steps += [STEP_WELCOME, STEP_SOUND, STEP_BENCH]
        if ctx.calib_needed:
            steps.append(STEP_CALIB)
    steps.append(STEP_KIND)
    if not ctx.audio_only:
        steps.append(STEP_AREA)
    return steps + [STEP_START]


# Feste Reihenfolge - für den Fall, dass der aktuelle Schritt gerade aus dem
# Plan gefallen ist (Kalibrierung eben erledigt oder übersprungen).
_ORDER = [STEP_WELCOME, STEP_SOUND, STEP_BENCH, STEP_CALIB, STEP_KIND, STEP_AREA, STEP_START]


def next_step(current: str, ctx: GuideContext) -> str:
    pos = _ORDER.index(current)
    return next((s for s in plan_steps(ctx) if _ORDER.index(s) > pos), STEP_START)


def previous_step(current: str, ctx: GuideContext) -> str | None:
    pos = _ORDER.index(current)
    before = [s for s in plan_steps(ctx) if _ORDER.index(s) < pos]
    return before[-1] if before else None


def progress(current: str, ctx: GuideContext) -> tuple[int, int]:
    """
    (Schritt, Gesamtzahl) für die Fortschrittsanzeige, ab 1. Während der
    Einrichtung zählen nur deren Schritte, die Aufnahme zählt danach neu.
    """
    steps = plan_steps(ctx)
    if ctx.flow == FLOW_SETUP:
        steps = steps[:steps.index(STEP_KIND)]
    pos = _ORDER.index(current)
    return max(1, sum(1 for s in steps if _ORDER.index(s) <= pos)), len(steps)


def marker_expected(is_windows: bool, audio_only: bool, system_audio: bool,
                    mic_marker: bool) -> bool:
    """Kommen am Anfang die drei Pieptöne? (siehe gui_main._plan_marker)"""
    return bool(is_windows and not audio_only and (system_audio or mic_marker))


def initial_flow(settings: dict) -> str:
    return FLOW_RECORD if settings.get("guide_setup_done") else FLOW_SETUP


def initial_system_audio(settings: dict) -> bool:
    """Systemton ist Standard, bis der Assistent einmal durchlaufen wurde."""
    if not settings.get("guide_setup_done"):
        return True
    value = settings.get("system_audio")
    return value if isinstance(value, bool) else True
