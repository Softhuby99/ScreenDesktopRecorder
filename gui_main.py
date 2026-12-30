"""
gui_main.py
===========
Hauptfenster mit allen Einstellungen im Dark-Mode-Fluent-Design.

Zwei Tabs statt einer langen Liste:
  - "Video": Bildschirmaufnahme (Modus, Framerate, Video-Encoder, Preset,
    optional eine Audiospur dazu).
  - "Audio": reine Tonaufnahme - Mikrofon/Systemton auswählen (mit
    Live-Pegelanzeige), Verstärkung/Rauschunterdrückung einstellen.

Der Start-Button ist bewusst EIN gemeinsamer Button unten (nicht zwei
verschiedene) - was er tut, hängt vom gerade aktiven Tab ab. Das hält die
Bedienung konsistent: "welcher Tab ist offen" entscheidet "was wird
aufgenommen".

Thread-Sicherheit: Worker-Threads (Benchmark, Recorder, Optimierung,
Diagnose, Geräteerkennung) rufen NIEMALS direkt Tkinter-Methoden auf. Sie
nutzen ausschließlich self._post_to_gui(...), das die Aktion per
self.after(0, ...) in die Event-Loop des GUI-Threads einreiht - und im
Zustand "schließt" alles außer Protokoll und Statuszeile verwirft.
"""

import os
import threading
import time
from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk

import auto_stop
from audio_devices import (
    audio_inputs_from_command, default_output_device_name,
    find_meter_devices_for, get_audio_sources, guess_microphone_default,
    guess_speaker_monitor_default, list_meter_devices, looks_like_system_audio,
)
from audio_meter import LevelMeter
from calibration import (
    CALIB_FLASH_S, SOURCE_CALIBRATED, SOURCE_MANUAL, CalibrationThread,
    draw_delay_ms, offset_note, remember_offset, stored_offset,
)
from syncfix import CUT_MARGIN_S, MarkerThread, SyncFixThread, describe_fix
from benchmark import BenchmarkThread
from config import (
    APP_NAME, APP_VERSION, AUDIO_OFFSET_MAX_MS, AUDIO_OFFSET_MIN_MS, AUDIO_OFFSET_STEPS,
    AUDIO_ONLY_EXTENSION,
    COLOR_ACCENT, COLOR_ACCENT_HOVER, COLOR_BG_CARD, COLOR_BG_HOVER,
    COLOR_BG_INPUT, COLOR_BG_MAIN, COLOR_DANGER, COLOR_DANGER_HOVER, COLOR_SUCCESS,
    COLOR_TEXT_MUTED, COLOR_TEXT_PRIMARY, COLOR_WARNING,
    DEFAULT_ENCODER, DEFAULT_FPS, DEFAULT_PRESET,
    ENCODER_OPTIONS, FPS_OPTIONS,
    METER_REFRESH_MS, MIC_GAIN_DEFAULT, MIC_GAIN_MAX, MIC_GAIN_MIN, MIC_GAIN_STEPS,
    MODE_FULLSCREEN, MODE_OPTIONS, MODE_REGION,
    NO_AUDIO_LABEL, PRESET_OPTIONS, QSV_ENCODERS,
    SYSTEM_GAIN_DEFAULT, SYSTEM_GAIN_MAX, SYSTEM_GAIN_MIN, SYSTEM_GAIN_STEPS, SYSTEM_OFFSET_KEY,
    RADIUS_LG, RADIUS_MD, RADIUS_SM,
)

try:
    # Wird von re-sync-to-repro.sh bei jedem Sync mit dem aktuellen
    # Zeitstempel ueberschrieben und ganz normal mitcommittet (siehe
    # build_info.py) - so laesst sich einer heruntergeladenen .exe
    # zweifelsfrei ansehen, welcher Stand tatsaechlich drin steckt,
    # unabhaengig von der von Hand gepflegten (und leicht mal
    # vergessenen) APP_VERSION.
    from build_info import BUILD_STAMP
except ImportError:
    BUILD_STAMP = "dev"

from diagnosis import (
    SILENT_AUDIO_MAX_DB, DiagnosisThread, fps_log_line, parse_achieved_fps,
    silent_audio_hint,
)
from ffmpeg_utils import (
    check_encoder_available, check_qsv_available, ffmpeg_version, get_ffmpeg_path,
)
from gui_logic import (
    CLOSE_CANCEL, CLOSE_SAVE, SOURCE_SYSTEM, close_choice, log_stderr, post_allowed,
    recording_running, recording_source_kind, remove_partial_output,
    wait_for_recorder_startup, wait_for_workers,
)
from gui_guide import GuideView
from gui_mini import MiniPanel
from gui_sync import SyncWindow
from gui_timer import CountdownDialog, TimerControls
from guide_logic import VIEW_EXPERT, VIEW_GUIDE, initial_system_audio
from optimizer import (
    OPTIMIZE_PROFILES, OptimizeThread, get_profile, suggest_output_path,
)
from gui_widgets import LevelMeterBar
from platform_utils import (
    IS_WINDOWS, even_dimensions, get_default_videos_dir, get_platform_warning,
    open_file_manager,
)
from recorder import FINALIZE_MAX_SECONDS, RecorderThread
from region_selector import RegionSelector
from settings_store import load_settings, save_settings

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

TAB_VIDEO = "🎥  Video"
TAB_AUDIO = "🎙️  Audio"

# Der Hinweis "Jetzt loslegen" erscheint so lange nach dem Marker, dass der
# Schnittpunkt (syncfix.CUT_MARGIN_S + bis zum nächsten Schlüsselbild) sicher
# vorbei ist - sonst fehlte der Anfang dessen, was der Nutzer dann startet.
GO_HINT_DELAY_MS = int((CUT_MARGIN_S + 0.75) * 1000)
GO_HINT_SHOW_MS = 4000


def tell_guide(win, method: str, *args) -> bool:
    """Meldung an den Assistenten; False, wenn er nicht (sichtbar) da ist."""
    guide = getattr(win, "guide", None)
    if guide is None:
        return False
    getattr(guide, method)(*args)
    return bool(getattr(win, "_guide_visible", False))


class MainWindow(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} v{APP_VERSION} [{BUILD_STAMP}]")
        # Auf kleinen Notebook-Bildschirmen (z. B. 1366 x 768) nicht höher als
        # der Bildschirm - sonst lägen die Knöpfe unten außerhalb.
        height = min(840, int(self.winfo_screenheight() / self._get_window_scaling()) - 90)
        self.geometry(f"560x{max(380, height)}")
        # Deutlich kleinere Mindestgroesse als frueher: das Fenster ist per
        # Maus frei in der Groesse veraenderbar (Tk-Standardverhalten, hier
        # nicht eingeschraenkt), und der Inhalt wird beim Verkleinern
        # automatisch scrollbar (siehe CTkScrollableFrame in _build_ui),
        # statt einfach abgeschnitten zu werden.
        self.minsize(340, 380)
        self.configure(fg_color=COLOR_BG_MAIN)

        # ---- Zustand ----
        self.region: tuple | None = None
        self.audio_map: dict[str, str] = {}
        self.recorder: RecorderThread | None = None
        self.mini_panel: MiniPanel | None = None
        self.benchmark_thread: BenchmarkThread | None = None
        self._diagnosis_thread: DiagnosisThread | None = None
        # Ton-Kalibrierung (siehe calibration.py)
        self._calib_thread: CalibrationThread | None = None
        self._flash_window = None
        self._flash_frame = None
        self._flash_delays: list[float] = []
        # Sync-Marker (siehe syncfix.py)
        self._marker_thread: MarkerThread | None = None
        self._syncfix_thread: SyncFixThread | None = None
        self._shift_thread = None       # Speichern im Sync-Werkzeug (läuft neben Aufnahmen)
        self._marker_plan: dict | None = None
        self._separate_tracks = False
        self._marker_end_s: float | None = None
        self._marker_info: dict | None = None
        self._marker_skip_reason: str | None = None
        self._timer_job = None
        self._region_job = None
        self._blink_state = True

        # Aufnahme-Timer (siehe auto_stop.py). Bewusst nach jedem Programmstart
        # aus; gemerkt werden nur Dauer und Aktion.
        saved = load_settings()
        self.timer_on_var = ctk.BooleanVar(value=False)
        self.timer_h_var = ctk.StringVar(value=str(saved.get("timer_hours", "0")))
        self.timer_m_var = ctk.StringVar(value=str(saved.get("timer_minutes", "30")))
        self.timer_action_var = ctk.StringVar(value=auto_stop.ACTION_LABELS.get(
            saved.get("timer_action"), auto_stop.ACTION_LABELS[auto_stop.ACTION_STOP]))
        self._autostop: dict | None = None    # {"seconds", "action", "limit"} der Aufnahme
        self._autostop_fired = False
        self._countdown: CountdownDialog | None = None
        self.sync_window: SyncWindow | None = None

        # Schließen (siehe _on_close): "schließt" erst nach Ja/Nein der
        # Rückfrage; _close_dialog_open schützt die offene Rückfrage vor
        # einem zweiten _on_close.
        self._closing = False
        self._close_dialog_open = False
        self._close_overlay = None
        # Quelltyp der laufenden Aufnahme (siehe gui_logic.recording_source_kind)
        self._recording_source_kind = "unbekannt"

        # Video nachträglich verkleinern (siehe optimizer.py/_build_optimize_card)
        self._optimize_input_path: str | None = None
        self._optimize_thread: OptimizeThread | None = None

        # Mikrofon-/Lautsprecher-Vorschau (Audio-Tab)
        self._meter_devices: list[tuple[str, int]] = []
        self._active_audio_only = False  # siehe _start_recording/_on_recording_started
        self._recording_had_audio = False  # war eine Tonquelle gewaehlt?
        self._mic_level_meter: LevelMeter | None = None
        self._speaker_level_meter: LevelMeter | None = None
        self._meter_poll_job = None

        # Zuletzt benutzte Einstellungen (siehe settings_store.py). Die
        # Tonquelle kann erst wiederhergestellt werden, wenn die Geraeteliste
        # geladen ist (_apply_audio_devices) - bis dahin darf ein Speichern
        # die gemerkte Quelle nicht mit "Kein Audio" ueberschreiben.
        self._saved_settings: dict = load_settings()
        # Ton-Versatz je Mikrofon: {FFmpeg-ID: {ms, source, date}}
        self._audio_offsets: dict = dict(self._saved_settings.get("audio_offsets") or {})
        self._sync_markers: dict = {k: bool(v) for k, v in
                                    dict(self._saved_settings.get("sync_markers") or {}).items()}
        _legacy_dev = self._saved_settings.get("audio_device")
        try:
            _legacy_ms = int(self._saved_settings.get("audio_offset_ms", 0) or 0)
        except (TypeError, ValueError):
            _legacy_ms = 0
        if _legacy_dev and _legacy_ms and _legacy_dev not in self._audio_offsets:
            # Frueher gab es nur einen globalen Wert: dem zuletzt genutzten
            # Mikrofon zuordnen, damit nichts verloren geht.
            self._audio_offsets = remember_offset(
                self._audio_offsets, _legacy_dev, _legacy_ms, SOURCE_MANUAL)
        self._audio_devices_loaded = False

        self._build_ui()
        self._restore_settings()
        self.system_audio_var.set(initial_system_audio(self._saved_settings))
        self._guide_visible = False
        self.guide = GuideView(self)
        self._show_view(self._saved_settings.get("view", VIEW_GUIDE), save=False)
        self._check_environment()
        self._load_audio_devices_async()
        self._load_meter_devices_async()
        self._poll_meters()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ==================================================================
    # ANSICHT: ASSISTENT / EXPERTEN (siehe gui_guide.py)
    # ==================================================================
    def _show_view(self, view: str, save: bool = True):
        self._guide_visible = view != VIEW_EXPERT
        if self._guide_visible:
            self.guide.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.guide.lift()
            if not self.guide._busy:
                self.guide.show(self.guide.step)   # Änderungen der Experten-Ansicht zeigen
        else:
            self.guide.place_forget()
        if save:
            self._saved_settings["view"] = VIEW_GUIDE if self._guide_visible else VIEW_EXPERT
            self._save_settings()

    def _select_kind(self, audio_only: bool):
        """Video oder nur Ton - entspricht dem Tabwechsel in der Experten-Ansicht."""
        self.tabview.set(TAB_AUDIO if audio_only else TAB_VIDEO)
        self._on_tab_change()

    # ==================================================================
    # UI-AUFBAU
    # ==================================================================
    def _build_ui(self):
        # ---------------- Fixe Bereiche zuerst reservieren -------------------
        # Werden mit side='bottom' direkt auf dem Hauptfenster gepackt (NICHT
        # in einen der scrollbaren Tab-Bereiche), damit sie unabhängig vom
        # aktiven Tab und auch beim Verkleinern des Fensters immer sichtbar
        # bleiben. Reihenfolge der pack(side='bottom', ...)-Aufrufe ist
        # wichtig: jeder weitere Aufruf legt sich direkt ÜBER die vorherigen.
        self.status_label = ctk.CTkLabel(
            self, text="Bereit.", font=("Segoe UI", 11),
            text_color=COLOR_TEXT_MUTED, wraplength=500,
        )
        self.status_label.pack(side="bottom", fill="x", padx=24, pady=(0, 16))

        self.start_btn = ctk.CTkButton(
            self, text="●   Aufnahme starten",
            height=54, corner_radius=RADIUS_LG,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            font=("Segoe UI", 16, "bold"),
            command=self._start_recording,
        )
        self.start_btn.pack(side="bottom", fill="x", padx=24, pady=(8, 6))

        # Speicherort ist für beide Tabs gemeinsam gültig - deshalb geteilt
        # und fix (nicht Teil des scrollbaren Tab-Inhalts).
        save_card = ctk.CTkFrame(self, fg_color=COLOR_BG_CARD, corner_radius=RADIUS_LG)
        save_card.pack(side="bottom", fill="x", padx=24, pady=8)
        self._card_title(save_card, "Speicherort")

        row = ctk.CTkFrame(save_card, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=(0, 14))

        self.path_var = ctk.StringVar(value=get_default_videos_dir())
        ctk.CTkEntry(
            row, textvariable=self.path_var, height=34,
            corner_radius=RADIUS_SM, fg_color=COLOR_BG_INPUT,
            border_width=0, font=("Segoe UI", 12),
        ).pack(side="left", fill="x", expand=True)

        ctk.CTkButton(
            row, text="Durchsuchen", width=110, height=34,
            corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, hover_color=COLOR_BG_HOVER,
            font=("Segoe UI", 12), command=self._browse_folder,
        ).pack(side="left", padx=(8, 0))
        TimerControls(save_card, self).pack(fill="x", padx=14, pady=(0, 14))

        # ---------------- Kopfbereich (fix, oberhalb der Tabs) ----------------
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(side="top", fill="x", padx=24, pady=(22, 8))
        ctk.CTkButton(
            header, text="✨  Assistent", width=110, height=30, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_CARD, hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=lambda: self._show_view(VIEW_GUIDE),
        ).pack(side="right", anchor="n")

        ctk.CTkLabel(
            header, text=APP_NAME,
            font=("Segoe UI", 26, "bold"), text_color=COLOR_TEXT_PRIMARY,
        ).pack(anchor="w")

        ctk.CTkLabel(
            header, text="Ressourcenschonende Bildschirmaufnahme",
            font=("Segoe UI", 12), text_color=COLOR_TEXT_MUTED,
        ).pack(anchor="w")

        # ---------------- Tabs: Video / Audio ----------------
        self.tabview = ctk.CTkTabview(
            self, fg_color="transparent",
            segmented_button_fg_color=COLOR_BG_CARD,
            segmented_button_selected_color=COLOR_ACCENT,
            segmented_button_selected_hover_color=COLOR_ACCENT_HOVER,
            segmented_button_unselected_color=COLOR_BG_CARD,
            segmented_button_unselected_hover_color=COLOR_BG_HOVER,
            text_color=COLOR_TEXT_PRIMARY,
            command=self._on_tab_change,
        )
        self.tabview.pack(side="top", fill="both", expand=True, padx=16, pady=(0, 4))

        video_tab = self.tabview.add(TAB_VIDEO)
        audio_tab = self.tabview.add(TAB_AUDIO)

        self._build_video_tab(video_tab)
        self._build_audio_tab(audio_tab)

    def _build_video_tab(self, parent):
        scroll = ctk.CTkScrollableFrame(
            parent, fg_color="transparent",
            scrollbar_button_color=COLOR_BG_INPUT,
            scrollbar_button_hover_color=COLOR_BG_HOVER,
        )
        scroll.pack(side="top", fill="both", expand=True)
        self._put_scrollbar_on_left(scroll)

        # ---------------- Benchmark-Karte ----------------
        bench_card = self._make_card(scroll)

        self.bench_btn = ctk.CTkButton(
            bench_card, text="⚡  System testen & optimieren",
            height=42, corner_radius=RADIUS_MD,
            fg_color=COLOR_BG_INPUT, hover_color=COLOR_BG_HOVER,
            font=("Segoe UI", 13, "bold"),
            command=self._start_benchmark,
        )
        self.bench_btn.pack(fill="x", padx=14, pady=(14, 8))

        self.bench_status = ctk.CTkLabel(
            bench_card,
            text="Noch nicht getestet – Standardeinstellungen aktiv.",
            font=("Segoe UI", 11), text_color=COLOR_TEXT_MUTED,
            wraplength=410, justify="left",
        )
        self.bench_status.pack(fill="x", padx=14, pady=(0, 14))

        # ---------------- Aufnahme-Einstellungen ----------------
        settings_card = self._make_card(scroll)
        self._card_title(settings_card, "Aufnahme")

        # Modus
        self.mode_var = ctk.StringVar(value=MODE_FULLSCREEN)
        row = self._labeled_row(settings_card, "Modus")
        ctk.CTkOptionMenu(
            row, values=MODE_OPTIONS, variable=self.mode_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=self._on_mode_change,
        ).pack(side="right", fill="x", expand=True)

        self.region_label = ctk.CTkLabel(
            settings_card, text="", font=("Segoe UI", 11),
            text_color=COLOR_ACCENT, anchor="w",
        )
        self.region_label.pack(fill="x", padx=14)

        if IS_WINDOWS:
            # Windows' gdigrab nimmt im Vollbild-Modus IMMER die gesamte
            # virtuelle Anzeige auf - bei mehreren Monitoren also alle
            # zusammen als ein (entsprechend breites/hohes) Video, nicht
            # nur den Hauptbildschirm. Das ist für die meisten Nutzer nicht
            # offensichtlich, deshalb hier einmalig als Hinweis sichtbar
            # (nicht erst nach dem Start als Überraschung im fertigen Video).
            ctk.CTkLabel(
                settings_card,
                text="ℹ  \"Vollbild\" nimmt bei mehreren Monitoren alle "
                     "zusammen auf. Nur einen Bildschirm? \"Bereich\" wählen "
                     "und den gewünschten Monitor aufziehen.",
                font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
                anchor="w", wraplength=410, justify="left",
            ).pack(fill="x", padx=14, pady=(0, 4))

        # Framerate
        self.fps_var = ctk.StringVar(value=DEFAULT_FPS)
        row = self._labeled_row(settings_card, "Framerate")
        self.fps_menu = ctk.CTkOptionMenu(
            row, values=FPS_OPTIONS, variable=self.fps_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
        )
        self.fps_menu.pack(side="right", fill="x", expand=True)

        # Encoder
        self.encoder_var = ctk.StringVar(value=DEFAULT_ENCODER)
        row = self._labeled_row(settings_card, "Video-Encoder")
        self.encoder_menu = ctk.CTkOptionMenu(
            row, values=ENCODER_OPTIONS, variable=self.encoder_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=self._on_encoder_change,
        )
        self.encoder_menu.pack(side="right", fill="x", expand=True)

        self.encoder_warning = ctk.CTkLabel(
            settings_card, text="", font=("Segoe UI", 11, "bold"),
            text_color=COLOR_WARNING, anchor="w",
        )
        self.encoder_warning.pack(fill="x", padx=14)

        # Preset
        self.preset_var = ctk.StringVar(value=DEFAULT_PRESET)
        row = self._labeled_row(settings_card, "Encoder-Preset")
        self.preset_menu = ctk.CTkOptionMenu(
            row, values=PRESET_OPTIONS, variable=self.preset_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
        )
        self.preset_menu.pack(side="right", fill="x", expand=True)

        # Audio (dieselbe Quelle wie im Audio-Tab - gemeinsame StringVar,
        # siehe self.audio_var / _on_audio_source_change)
        self.audio_var = ctk.StringVar(value=NO_AUDIO_LABEL)
        row = self._labeled_row(settings_card, "Audio-Quelle")
        self.audio_menu = ctk.CTkOptionMenu(
            row, values=[NO_AUDIO_LABEL], variable=self.audio_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
        )
        self.audio_menu.pack(side="right", fill="x", expand=True)

        ctk.CTkLabel(settings_card, text="").pack(pady=2)  # Abstand

        # Reagiert auf JEDE Änderung von audio_var - egal ob über dieses
        # Dropdown oder das im Audio-Tab ausgelöst - und hält die
        # Mikrofon-Vorschau synchron (siehe _on_audio_source_change).
        self.audio_var.trace_add("write", self._on_audio_source_change)

        self._build_sync_card(scroll)
        self._build_optimize_card(scroll)

    def _build_sync_card(self, parent):
        card = self._make_card(parent)
        self._card_title(card, "Ton und Bild angleichen (nachträglich)")
        ctk.CTkLabel(
            card, text="Für Videos, bei denen der Ton nicht zum Bild passt: automatisch "
                       "messen oder die Tonspur von Hand verschieben. Das Original "
                       "bleibt erhalten.",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14, pady=(0, 10))
        ctk.CTkButton(
            card, text="Video öffnen und angleichen", height=36, corner_radius=RADIUS_SM,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            font=("Segoe UI", 12, "bold"), command=self.open_sync_window,
        ).pack(fill="x", padx=14, pady=(0, 14))

    def open_sync_window(self):
        """Fenster zum nachträglichen Angleichen (siehe gui_sync.py), höchstens eins."""
        if self.sync_window is None:
            self.sync_window = SyncWindow(self)
        self.sync_window.after(100, self.sync_window.lift)
        self.sync_window.focus()

    def _build_optimize_card(self, parent):
        """
        Nachträgliche Verkleinerung EINER bereits fertigen Videodatei -
        unabhängig von der eigentlichen Aufnahme (siehe optimizer.py).
        Läuft komplett separat vom Aufnahme-Start/Stop-Mechanismus, hat
        also einen eigenen Button/Fortschrittsbalken/Re-Entrancy-Schutz.
        """
        card = self._make_card(parent)
        self._card_title(card, "Video verkleinern (nachträglich)")

        ctk.CTkLabel(
            card,
            text="Kodiert eine bereits aufgenommene Datei mit einem "
                 "langsameren, effizienteren Verfahren neu - deutlich "
                 "kleinere Datei, ohne die Bildqualität sichtbar zu "
                 "verschlechtern. Die Originaldatei bleibt unverändert "
                 "erhalten, es entsteht eine neue Datei daneben.",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14, pady=(0, 10))

        row = self._labeled_row(card, "Datei")
        self.optimize_file_label = ctk.CTkLabel(
            row, text="Keine Datei gewählt", font=("Segoe UI", 12),
            text_color=COLOR_TEXT_MUTED, anchor="w",
        )
        self.optimize_file_label.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            row, text="Wählen …", width=90, height=30,
            corner_radius=RADIUS_SM, fg_color=COLOR_BG_INPUT,
            hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=self._choose_optimize_file,
        ).pack(side="right")

        row = self._labeled_row(card, "Methode")
        self.optimize_profile_var = ctk.StringVar(value=OPTIMIZE_PROFILES[0]["label"])
        ctk.CTkOptionMenu(
            row, values=[p["label"] for p in OPTIMIZE_PROFILES],
            variable=self.optimize_profile_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=self._on_optimize_profile_change,
        ).pack(side="right", fill="x", expand=True)

        self.optimize_profile_desc = ctk.CTkLabel(
            card, text=OPTIMIZE_PROFILES[0]["description"],
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        )
        self.optimize_profile_desc.pack(fill="x", padx=14, pady=(0, 10))

        self.optimize_progress = ctk.CTkProgressBar(
            card, height=10, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT,
        )
        self.optimize_progress.set(0)
        self.optimize_progress.pack(fill="x", padx=14, pady=(0, 6))

        self.optimize_status = ctk.CTkLabel(
            card, text="", font=("Segoe UI", 11),
            text_color=COLOR_TEXT_MUTED, anchor="w",
        )
        self.optimize_status.pack(fill="x", padx=14, pady=(0, 10))

        self.optimize_btn = ctk.CTkButton(
            card, text="🗜  Video verkleinern", height=36,
            corner_radius=RADIUS_SM, fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER, font=("Segoe UI", 12, "bold"),
            command=self._start_optimize,
        )
        self.optimize_btn.pack(fill="x", padx=14, pady=(0, 14))

    def _build_audio_tab(self, parent):
        scroll = ctk.CTkScrollableFrame(
            parent, fg_color="transparent",
            scrollbar_button_color=COLOR_BG_INPUT,
            scrollbar_button_hover_color=COLOR_BG_HOVER,
        )
        scroll.pack(side="top", fill="both", expand=True)
        self._put_scrollbar_on_left(scroll)

        # ---------------- Mikrofon-Karte ----------------
        mic_card = self._make_card(scroll)
        self._card_title(mic_card, "Mikrofon")

        row = self._labeled_row(mic_card, "Aufnahmequelle")
        # Dieselbe StringVar wie das "Audio-Quelle"-Dropdown im Video-Tab -
        # eine Auswahl gilt für beide Tabs, kein doppelter Zustand. Die
        # Werteliste (values=) wird von jedem CTkOptionMenu SEPARAT
        # verwaltet, auch wenn beide dieselbe Variable teilen - deshalb
        # als self.audio_menu_audio_tab merken, damit _apply_audio_devices()
        # auch dieses zweite Dropdown befüllen kann (siehe dort).
        self.audio_menu_audio_tab = ctk.CTkOptionMenu(
            row, values=[NO_AUDIO_LABEL], variable=self.audio_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
        )
        self.audio_menu_audio_tab.pack(side="right", fill="x", expand=True)

        self.mic_meter = LevelMeterBar(mic_card, height=22)
        self.mic_meter.pack(fill="x", padx=14, pady=(6, 12))

        row = self._labeled_row(mic_card, "Verstärkung")
        self.mic_gain_label = ctk.CTkLabel(
            row, text=f"{MIC_GAIN_DEFAULT:.1f}×", font=("Segoe UI", 12),
            text_color=COLOR_TEXT_MUTED, width=48,
        )
        self.mic_gain_label.pack(side="right")
        self.mic_gain_var = ctk.DoubleVar(value=MIC_GAIN_DEFAULT)
        ctk.CTkSlider(
            row, from_=MIC_GAIN_MIN, to=MIC_GAIN_MAX,
            number_of_steps=MIC_GAIN_STEPS, variable=self.mic_gain_var,
            command=self._on_gain_change,
            fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT,
            button_color=COLOR_ACCENT, button_hover_color=COLOR_ACCENT_HOVER,
        ).pack(side="right", fill="x", expand=True, padx=(0, 10))

        ctk.CTkLabel(
            mic_card,
            text="Wirkt nur auf die Aufnahme (die Vorschau oben zeigt den "
                 "unveränderten Rohpegel).",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14)

        # Ton-Versatz (nur Videoaufnahmen mit Ton)
        row = self._labeled_row(mic_card, "Ton-Versatz")
        self.audio_offset_label = ctk.CTkLabel(
            row, text="0 ms", font=("Segoe UI", 12),
            text_color=COLOR_TEXT_MUTED, width=64,
        )
        self.audio_offset_label.pack(side="right")
        self.audio_offset_var = ctk.IntVar(value=0)
        ctk.CTkSlider(
            row, from_=AUDIO_OFFSET_MIN_MS, to=AUDIO_OFFSET_MAX_MS,
            number_of_steps=AUDIO_OFFSET_STEPS, variable=self.audio_offset_var,
            command=self._on_audio_offset_change,
            fg_color=COLOR_BG_INPUT, progress_color=COLOR_BG_INPUT,
            button_color=COLOR_ACCENT, button_hover_color=COLOR_ACCENT_HOVER,
        ).pack(side="right", fill="x", expand=True, padx=(0, 10))

        ctk.CTkLabel(
            mic_card,
            text="Nur bei Videoaufnahmen. Kommt der Ton im Video zu spät "
                 "(z. B. bei Bluetooth-Headsets), nach links schieben – "
                 "zu früh: nach rechts. Am besten über „Ton kalibrieren“ "
                 "messen lassen; der Wert gilt je Mikrofon.",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14)

        calib_row = ctk.CTkFrame(mic_card, fg_color="transparent")
        calib_row.pack(fill="x", padx=14, pady=(8, 0))
        self.calib_btn = ctk.CTkButton(
            calib_row, text="🎯  Ton kalibrieren", width=150, height=30,
            font=("Segoe UI", 12), corner_radius=8,
            fg_color=COLOR_BG_INPUT, hover_color=COLOR_ACCENT_HOVER,
            command=self._start_calibration,
        )
        self.calib_btn.pack(side="left")
        self.offset_note_label = ctk.CTkLabel(
            calib_row, text="nicht kalibriert", font=("Segoe UI", 11),
            text_color=COLOR_TEXT_MUTED, anchor="w",
        )
        self.offset_note_label.pack(side="left", padx=(10, 0))
        self.sync_marker_var = ctk.BooleanVar(value=False)
        self.sync_marker_chk = ctk.CTkCheckBox(
            mic_card, text="Sync-Marker: Versatz in jeder Aufnahme messen und korrigieren",
            variable=self.sync_marker_var, command=self._on_sync_marker_toggle,
            font=("Segoe UI", 12), fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
        )
        self.sync_marker_chk.pack(fill="x", padx=14, pady=(8, 0), anchor="w")
        ctk.CTkLabel(
            mic_card,
            text="Zu Beginn jeder Aufnahme blinkt ca. 6 s lang ein Feld mit Pieptönen "
                 "(Lautsprecher an). Danach wird der Versatz genau dieser Aufnahme "
                 "gemessen, der Ton angepasst und der Anfang weggeschnitten. Ergebnis "
                 "mit VLC oder auf einem anderen Gerät prüfen – nicht mit dem "
                 "Windows-Standard-Player.",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14)
        if not IS_WINDOWS:
            self.calib_btn.configure(state="disabled")
            self.sync_marker_chk.configure(state="disabled")
            self.offset_note_label.configure(text="Kalibrierung nur unter Windows")

        self.denoise_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            mic_card, text="Rauschunterdrückung (Aufnahme, experimentell)",
            variable=self.denoise_var, font=("Segoe UI", 12),
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
        ).pack(fill="x", padx=14, pady=(10, 14), anchor="w")

        # ---------------- Systemton digital mitschneiden (plan-systemton.md) --
        sys_card = self._make_card(scroll)
        self._card_title(sys_card, "Systemton (digital mitschneiden)")
        self.system_audio_var = ctk.BooleanVar(value=False)
        self.system_audio_chk = ctk.CTkCheckBox(
            sys_card, text="Systemton mit aufnehmen (was der PC abspielt)",
            variable=self.system_audio_var, command=self._on_system_audio_toggle,
            font=("Segoe UI", 12), fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
        )
        self.system_audio_chk.pack(fill="x", padx=14, pady=(0, 4), anchor="w")
        row = self._labeled_row(sys_card, "Lautstärke")
        self.system_gain_label = ctk.CTkLabel(
            row, text="1.0×", font=("Segoe UI", 12), text_color=COLOR_TEXT_MUTED, width=48,
        )
        self.system_gain_label.pack(side="right")
        self.system_gain_var = ctk.DoubleVar(value=SYSTEM_GAIN_DEFAULT)
        ctk.CTkSlider(
            row, from_=SYSTEM_GAIN_MIN, to=SYSTEM_GAIN_MAX,
            number_of_steps=SYSTEM_GAIN_STEPS, variable=self.system_gain_var,
            command=lambda v: self.system_gain_label.configure(text=f"{float(v):.1f}×"),
            fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT,
            button_color=COLOR_ACCENT, button_hover_color=COLOR_ACCENT_HOVER,
        ).pack(side="right", fill="x", expand=True, padx=(0, 10))
        sys_row = ctk.CTkFrame(sys_card, fg_color="transparent")
        sys_row.pack(fill="x", padx=14, pady=(6, 0))
        self.system_calib_btn = ctk.CTkButton(
            sys_row, text="🎯  Systemton kalibrieren", width=170, height=30,
            font=("Segoe UI", 12), corner_radius=8,
            fg_color=COLOR_BG_INPUT, hover_color=COLOR_ACCENT_HOVER,
            command=lambda: self._start_calibration(target="system"),
        )
        self.system_calib_btn.pack(side="left")
        self.system_note_label = ctk.CTkLabel(
            sys_row, text="", font=("Segoe UI", 11), text_color=COLOR_TEXT_MUTED, anchor="w",
        )
        self.system_note_label.pack(side="left", padx=(10, 0))
        ctk.CTkLabel(
            sys_card,
            text="Nimmt den Ton des Standard-Wiedergabegeräts digital auf – ohne "
                 "Lautsprecher und Mikrofon, also ohne Blechklang und Lüfter. Wird mit "
                 "dem Mikrofon gemischt, wenn eines gewählt ist. Mit Lautsprechern hört "
                 "das Mikrofon den Systemton zusätzlich (Echo) – dann Kopfhörer nutzen "
                 "oder als Tonquelle „Kein Audio“ wählen.",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        ).pack(fill="x", padx=14, pady=(6, 14))
        if not IS_WINDOWS:
            # Linux: Systemton über die PulseAudio/PipeWire-Monitor-Quelle
            # (loopback.PulseMonitorSource). Kalibrierung gibt es nur unter Windows.
            self.system_calib_btn.configure(state="disabled")
            self.system_note_label.configure(text="Kalibrierung nur unter Windows")
        else:
            self._show_system_note()

        # ---------------- Lautsprecher-Karte (nur Vorschau, keine Aufnahme) --
        speaker_card = self._make_card(scroll)
        self._card_title(speaker_card, "Lautsprecher (Systemton-Vorschau)")

        row = self._labeled_row(speaker_card, "Gerät")
        self.speaker_var = ctk.StringVar(value="")
        self.speaker_menu = ctk.CTkOptionMenu(
            row, values=["Wird geladen …"], variable=self.speaker_var,
            width=250, height=34, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
            command=self._on_speaker_device_change,
        )
        self.speaker_menu.pack(side="right", fill="x", expand=True)

        self.speaker_meter = LevelMeterBar(speaker_card, height=22)
        self.speaker_meter.pack(fill="x", padx=14, pady=(6, 8))

        self.speaker_hint = ctk.CTkLabel(
            speaker_card, text="",
            font=("Segoe UI", 10), text_color=COLOR_TEXT_MUTED,
            anchor="w", wraplength=410, justify="left",
        )
        self.speaker_hint.pack(fill="x", padx=14, pady=(0, 14))

        # ---------------- Hinweis ----------------
        ctk.CTkLabel(
            scroll,
            text=f"ℹ  Wird ohne Bild als AAC/.{AUDIO_ONLY_EXTENSION}-Datei gespeichert.",
            font=("Segoe UI", 11), text_color=COLOR_TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", padx=24, pady=(4, 16))

    # ---- UI-Hilfsfunktionen ----
    def _make_card(self, parent) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=COLOR_BG_CARD, corner_radius=RADIUS_LG)
        card.pack(fill="x", padx=24, pady=8)
        return card

    def _put_scrollbar_on_left(self, scrollable_frame: ctk.CTkScrollableFrame):
        """
        CustomTkinter platziert die Scrollleiste eines CTkScrollableFrame
        standardmaessig rechts - dafuer gibt es keine oeffentliche Option.
        Auf ausdruecklichen Wunsch wird sie hier stattdessen links platziert,
        indem Canvas und Scrollbar nach der Konstruktion in der internen
        Grid-Anordnung vertauscht werden (Nachbau von CTkScrollableFrame.
        _create_grid() fuer orientation='vertical', nur mit getauschten
        Spalten).

        Nutzt bewusst private Attribute (_parent_frame/_parent_canvas/
        _scrollbar) der customtkinter-Bibliothek, da es keinen anderen Weg
        gibt. Falls eine kuenftige customtkinter-Version diese internen
        Namen aendert, faengt der try/except das ab - im schlimmsten Fall
        bleibt die Scrollleiste dann einfach an der Standardposition
        rechts, die App bleibt aber voll funktionsfaehig.
        """
        try:
            parent_frame = scrollable_frame._parent_frame
            canvas = scrollable_frame._parent_canvas
            scrollbar = scrollable_frame._scrollbar

            border_spacing = scrollable_frame._apply_widget_scaling(
                parent_frame.cget("corner_radius") + parent_frame.cget("border_width")
            )
            border_padding = (0, scrollable_frame._border_width + 1)

            canvas.grid_forget()
            scrollbar.grid_forget()

            # WICHTIG: _create_grid() der Basisklasse setzt "weight=1" auf
            # Spalte 0 (dort, wo urspruenglich der Canvas sass). Wird nur der
            # Canvas in Spalte 1 verschoben, OHNE die Spaltengewichtung
            # mitzuziehen, bekommt die (schmale) Scrollbar-Spalte den
            # gesamten zusaetzlichen Platz und der eigentliche Inhalt wird
            # auf einen schmalen Streifen zusammengequetscht. Deshalb hier
            # explizit zuruecksetzen: Spalte 0 (Scrollbar) bleibt bei ihrer
            # natuerlichen (schmalen) Breite, Spalte 1 (Canvas/Inhalt)
            # bekommt das gesamte Stretch-Gewicht.
            parent_frame.grid_columnconfigure(0, weight=0)
            parent_frame.grid_columnconfigure(1, weight=1)

            scrollbar.grid(row=1, column=0, sticky="nsew", padx=border_padding, pady=border_spacing)
            canvas.grid(row=1, column=1, sticky="nsew", padx=(0, border_spacing), pady=border_spacing)
        except Exception:
            pass

    def _card_title(self, parent, text: str):
        ctk.CTkLabel(
            parent, text=text, font=("Segoe UI", 13, "bold"),
            text_color=COLOR_TEXT_PRIMARY, anchor="w",
        ).pack(fill="x", padx=14, pady=(14, 8))

    def _labeled_row(self, parent, label: str) -> ctk.CTkFrame:
        """
        Erzeugt eine Zeile mit Label links und gibt das Row-Frame zurück.
        Das eigentliche Steuerelement (Dropdown etc.) muss ANSCHLIESSEND
        MIT diesem zurückgegebenen 'row' als Parent erzeugt und
        mit .pack(side='right', ...) eingefügt werden.
        """
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=5)
        ctk.CTkLabel(
            row, text=label, font=("Segoe UI", 12),
            text_color=COLOR_TEXT_MUTED, width=130, anchor="w",
        ).pack(side="left")
        return row

    # ==================================================================
    # EINSTELLUNGEN MERKEN (siehe settings_store.py)
    # ==================================================================
    def _restore_settings(self):
        """Uebernimmt die zuletzt gespeicherten Werte - ungueltige werden ignoriert."""
        s = self._saved_settings
        if not s:
            return

        folder = s.get("output_folder")
        if isinstance(folder, str) and os.path.isdir(folder):
            self.path_var.set(folder)
        if s.get("fps") in FPS_OPTIONS:
            self.fps_var.set(s["fps"])
        if s.get("preset") in PRESET_OPTIONS:
            self.preset_var.set(s["preset"])
        encoder = s.get("encoder")
        if encoder in ENCODER_OPTIONS and encoder != self.encoder_var.get():
            self.encoder_var.set(encoder)
            # Zeigt den x265-Hinweis an bzw. prueft QSV erneut und faellt
            # bei fehlender Hardware wieder auf libx264 zurueck.
            self._on_encoder_change(encoder)
        try:
            gain = float(s.get("mic_gain", MIC_GAIN_DEFAULT))
            gain = max(MIC_GAIN_MIN, min(MIC_GAIN_MAX, gain))
            self.mic_gain_var.set(gain)
            self._on_gain_change(gain)
        except (TypeError, ValueError):
            pass
        if isinstance(s.get("system_audio"), bool):
            self.system_audio_var.set(s["system_audio"])
        try:
            sg = float(s.get("system_gain", SYSTEM_GAIN_DEFAULT))
            sg = max(SYSTEM_GAIN_MIN, min(SYSTEM_GAIN_MAX, sg))
            self.system_gain_var.set(sg)
            self.system_gain_label.configure(text=f"{sg:.1f}×")
        except (TypeError, ValueError):
            pass
        if isinstance(s.get("denoise"), bool):
            self.denoise_var.set(s["denoise"])
        try:
            offset = int(s.get("audio_offset_ms", 0))
            offset = max(AUDIO_OFFSET_MIN_MS, min(AUDIO_OFFSET_MAX_MS, offset))
            self.audio_offset_var.set(offset)
            self._update_offset_label(offset)
        except (TypeError, ValueError):
            pass

        self.bench_status.configure(
            text=f"Gespeicherte Einstellungen geladen: {self.fps_var.get()} FPS, "
                 f"{self.encoder_var.get()}, Preset {self.preset_var.get()}."
        )

    def _audio_offset_ms(self) -> int:
        try:
            return int(round(float(self.audio_offset_var.get()) / 10.0) * 10)
        except Exception:
            return 0

    def _save_settings(self):
        try:
            self._save_settings_unchecked()
        except Exception:
            pass  # Einstellungen merken ist Komfort - darf nie etwas blockieren

    def _save_settings_unchecked(self):
        data = dict(self._saved_settings)   # unbekannte Schluessel behalten
        data.update({
            "output_folder": self.path_var.get().strip(),
            "fps": self.fps_var.get(),
            "encoder": self.encoder_var.get(),
            "preset": self.preset_var.get(),
            "mic_gain": round(float(self.mic_gain_var.get()), 3),
            "denoise": bool(self.denoise_var.get()),
            "system_audio": bool(self.system_audio_var.get()),
            "system_gain": round(float(self.system_gain_var.get()), 2),
            "audio_offset_ms": self._audio_offset_ms(),
            "audio_offsets": self._audio_offsets,
            "sync_markers": self._sync_markers,
            "timer_hours": self.timer_h_var.get().strip(),
            "timer_minutes": self.timer_m_var.get().strip(),
            "timer_action": auto_stop.action_from_label(self.timer_action_var.get()),
        })
        if self._audio_devices_loaded:
            label = self.audio_var.get()
            data["audio_device"] = (
                self.audio_map.get(label) if label != NO_AUDIO_LABEL else None
            )
        save_settings(data)
        self._saved_settings = data

    def _set_status(self, text: str, color: str = COLOR_TEXT_MUTED):
        self.status_label.configure(text=text, text_color=color)
        tell_guide(self, "set_status", text, color)

    def _post_to_gui(self, fn, *args):
        """
        Einziger Weg, auf dem Worker-/Hintergrund-Threads etwas im GUI-Thread
        ausführen lassen. Im Zustand "schließt" wird alles außer der
        Erlaubt-Liste (Protokoll schreiben, Statuszeile) verworfen - so
        öffnet kein Warnpfad und kein Worker-Callback mehr einen Dialog.
        Fehler bei bereits zerstörtem Fenster werden geschluckt.
        """
        if not post_allowed(self._closing, fn):
            return
        try:
            self.after(0, self._run_posted, fn, args)
        except Exception:
            pass

    def _run_posted(self, fn, args):
        """Führt einen Auftrag aus _post_to_gui im GUI-Thread aus (erneute Prüfung)."""
        if not post_allowed(self._closing, fn):
            return
        try:
            fn(*args)
        except Exception:
            if not self._closing:
                raise

    def _current_screen_size(self) -> tuple[int, int]:
        """
        Ermittelt die Bildschirmauflösung ÜBER DAS BEREITS VORHANDENE
        Hauptfenster (self) statt ein zweites Tk-Root zu öffnen wie
        platform_utils.get_screen_size() es täte. WICHTIG: nur vom
        GUI-Thread aus aufrufen (self.winfo_...() ist Tkinter) - das
        Ergebnis wird dann an RecorderThread/BenchmarkThread als fertiger
        Wert übergeben, damit diese Worker-Threads selbst NIE Tkinter
        anfassen müssen (siehe platform_utils.get_screen_size-Docstring).
        """
        return even_dimensions(self.winfo_screenwidth(), self.winfo_screenheight())

    def _on_tab_change(self):
        active = self.tabview.get()
        if active == TAB_AUDIO:
            self.start_btn.configure(text="●   Audio aufnehmen")
        else:
            self.start_btn.configure(text="●   Aufnahme starten")

    # ==================================================================
    # UMGEBUNGSPRÜFUNG
    # ==================================================================
    def _check_environment(self):
        """Prüft FFmpeg-Verfügbarkeit und Display-Server beim Start."""
        try:
            path = get_ffmpeg_path()
            self._set_status(f"FFmpeg gefunden: {os.path.basename(path)}", COLOR_SUCCESS)
        except FileNotFoundError as exc:
            self._set_status(str(exc).split("\n")[0], COLOR_DANGER)
            self.start_btn.configure(state="disabled")
            self.bench_btn.configure(state="disabled")
            messagebox.showerror("FFmpeg fehlt", str(exc))
            return

        warning = get_platform_warning()
        if warning:
            self._set_status(warning, COLOR_WARNING)

    def _load_audio_devices_async(self):
        """Geräteerkennung (für die Aufnahme selbst) im Thread – blockiert den Start nicht."""
        def worker():
            try:
                sources = get_audio_sources()
            except Exception:
                sources = []
            self._post_to_gui(self._apply_audio_devices, sources)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_audio_devices(self, sources: list):
        # WICHTIG: NICHT direkt {display: ident for display, ident in sources}
        # - zwei Geräte mit identischem Anzeigenamen (z. B. zwei baugleiche
        # USB-Mikrofone, oder zwei DirectShow-Geräte mit generischem Namen
        # wie "Mikrofon (USB Audio Device)") würden sich sonst im Dict
        # gegenseitig überschreiben: das Dropdown zeigt dann nur EINEN
        # Eintrag, und das erste der beiden echten Geräte wäre dauerhaft
        # nicht auswählbar. Deshalb werden doppelte Anzeigenamen hier mit
        # " (2)", " (3)", ... eindeutig gemacht, bevor sie in die Map
        # wandern - die zugrunde liegende FFmpeg-ID bleibt dabei pro Gerät
        # exakt erhalten.
        self.audio_map = {}
        seen: dict[str, int] = {}
        display_values = []
        for display, ident in sources:
            seen[display] = seen.get(display, 0) + 1
            unique_display = display if seen[display] == 1 else f"{display} ({seen[display]})"
            self.audio_map[unique_display] = ident
            display_values.append(unique_display)
        values = [NO_AUDIO_LABEL] + display_values
        # Beide Dropdowns (Video-Tab UND Audio-Tab) teilen zwar dieselbe
        # StringVar, aber .configure(values=...) muss auf JEDEM der beiden
        # Widgets einzeln aufgerufen werden - sonst bleibt das zweite in
        # seiner Popup-Liste beim Startwert hängen, obwohl der angezeigte
        # Text (über die gemeinsame Variable) korrekt aktualisiert wirkt.
        self.audio_menu.configure(values=values)
        self.audio_menu_audio_tab.configure(values=values)

        # Zuletzt benutzte Tonquelle wiederherstellen - verglichen wird die
        # FFmpeg-ID, nicht der Anzeigename (der kann sich durch das
        # Eindeutig-Machen oben verschieben). Frueher stand hier immer
        # "Kein Audio": wer nach einem Neustart nicht daran dachte, die
        # Quelle neu zu waehlen, nahm stillschweigend ohne Ton auf.
        saved_ident = self._saved_settings.get("audio_device")
        selected = NO_AUDIO_LABEL
        if saved_ident:
            match = next(
                (label for label, ident in self.audio_map.items() if ident == saved_ident),
                None,
            )
            if match:
                selected = match
            else:
                self._set_status(
                    f"⚠ Zuletzt genutzte Tonquelle \"{saved_ident}\" nicht gefunden – "
                    "bitte neu wählen (Aufnahme sonst ohne Ton).",
                    COLOR_WARNING,
                )
        self._audio_devices_loaded = True
        self.audio_var.set(selected)
        tell_guide(self, "devices_loaded")

    # ==================================================================
    # MIKROFON-/LAUTSPRECHER-VORSCHAU (Audio-Tab)
    # ==================================================================
    def _load_meter_devices_async(self):
        """
        Geräteerkennung für die LIVE-VORSCHAU (getrennt von
        _load_audio_devices_async oben - siehe audio_devices.list_meter_devices
        für den Unterschied: PortAudio-Index statt FFmpeg-Bezeichner).
        """
        def worker():
            try:
                devices = list_meter_devices()
            except Exception:
                devices = []
            self._post_to_gui(self._apply_meter_devices, devices)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_meter_devices(self, devices: list[tuple[str, int]]):
        self._meter_devices = devices

        # Mikrofon-Vorschau anhand der aktuell gewählten Audioquelle starten
        # (funktioniert auch, wenn noch "Kein Audio" gewählt ist - zeigt
        # dann einfach das Standard-Mikrofon zur Kontrolle an).
        self._on_audio_source_change()

        # Lautsprecher-Dropdown befüllen
        names = [name for name, _idx in devices]
        if names:
            self.speaker_menu.configure(values=names)
        else:
            self.speaker_menu.configure(values=["Kein Gerät gefunden"])
            self.speaker_var.set("Kein Gerät gefunden")

        speaker_idx = guess_speaker_monitor_default(devices)
        if speaker_idx is not None:
            speaker_name = next((n for n, i in devices if i == speaker_idx), None)
            if speaker_name:
                self.speaker_var.set(speaker_name)
            self._start_speaker_meter(speaker_idx)
            self.speaker_hint.configure(text="")
        else:
            self.speaker_meter.set_unavailable(
                "Kein Systemton-Gerät gefunden" if names else "Kein Eingabegerät gefunden"
            )
            self.speaker_hint.configure(
                text="ℹ  Unter Windows meist nur mit aktiviertem 'Stereo Mix' "
                     "verfügbar (Sound-Systemsteuerung → Aufnahme → rechte "
                     "Maustaste → Deaktivierte Geräte anzeigen). Unter Linux "
                     "hängt es von PulseAudio/PipeWire ab."
            )

    def _index_for_meter_name(self, name: str) -> int | None:
        for n, i in self._meter_devices:
            if n == name:
                return i
        return None

    def _on_audio_source_change(self, *_trace_args):
        """
        Reagiert auf jede Änderung von self.audio_var (Video- ODER
        Audio-Tab-Dropdown - beide teilen sich dieselbe Variable) und hält
        die Mikrofon-Vorschau synchron. Läuft über trace_add, nicht über
        das 'command'-Argument der Dropdowns, damit es unabhängig davon
        funktioniert, über welches der beiden Dropdowns die Auswahl
        geändert wurde.
        """
        # Waehrend einer Aufnahme nichts oeffnen - FFmpeg haelt das Geraet.
        if self.recorder is not None:
            return

        label = self.audio_var.get()
        ident = self.audio_map.get(label) if label != NO_AUDIO_LABEL else None
        if self._audio_devices_loaded:
            self._apply_stored_offset(ident)

        # 1) Genau das Geraet zeigen, das auch aufgenommen wird.
        #    Frueher wurde hier unabhaengig von der Auswahl immer das erste
        #    Mikrofon der Liste geoeffnet: der Balken schlug aus, obwohl ein
        #    ganz anderes (evtl. stummes) Geraet aufgenommen wurde.
        matches = find_meter_devices_for(ident) if ident else []
        if matches:
            self._start_mic_meter_from(matches)
            return
        if ident and IS_WINDOWS:
            # Lieber ehrlich "keine Vorschau" als den Pegel eines anderen
            # Geraets anzeigen. (Unter Linux benutzt FFmpeg PulseAudio-
            # Quellnamen, die PortAudio nicht kennt - dort bleibt es bei
            # der bisherigen Naeherung unten.)
            if self._mic_level_meter:
                self._mic_level_meter.stop()
                self._mic_level_meter = None
            self.mic_meter.set_unavailable("Keine Vorschau für dieses Gerät möglich")
            return

        # 2) Naeherung wie bisher: looks_like_system_audio() prüft
        #    Stichworte im Klartext-Namen, nicht nur ein Emoji-Präfix -
        #    auf Windows/Fallback beginnen sonst ALLE Geräte (auch Stereo
        #    Mix/Loopback) mit "🎤" (siehe audio_devices.looks_like_system_audio).
        is_system_audio = looks_like_system_audio(label)
        idx = (
            guess_speaker_monitor_default(self._meter_devices) if is_system_audio
            else guess_microphone_default(self._meter_devices)
        )
        self._start_mic_meter(idx)

    def _start_mic_meter_from(self, indices: list[int]):
        """Probiert die Treffer der Reihe nach, bis sich einer oeffnen laesst."""
        if self._mic_level_meter:
            self._mic_level_meter.stop()
            self._mic_level_meter = None
        for index in indices:
            meter = LevelMeter(index)
            if meter.start():
                self._mic_level_meter = meter
                return
        self.mic_meter.set_unavailable("Gerät konnte nicht geöffnet werden")

    def _on_speaker_device_change(self, value: str):
        idx = self._index_for_meter_name(value)
        if idx is not None:
            self._start_speaker_meter(idx)
            self.speaker_hint.configure(text="")

    def _on_gain_change(self, value):
        self.mic_gain_label.configure(text=f"{float(value):.1f}×")

    def _update_offset_label(self, value):
        ms = int(round(float(value) / 10.0) * 10)
        self.audio_offset_label.configure(text=f"{ms:+d} ms" if ms else "0 ms")

    def _on_audio_offset_change(self, value):
        """Nur bei Bedienung durch den Nutzer: Wert gilt fuer dieses Mikrofon."""
        self._update_offset_label(value)
        ident = self._current_audio_ident()
        if ident:
            ms = int(round(float(value) / 10.0) * 10)
            self._audio_offsets = remember_offset(self._audio_offsets, ident, ms, SOURCE_MANUAL)
            self._show_offset_note(ident)

    def _current_audio_ident(self) -> str | None:
        label = self.audio_var.get()
        if label == NO_AUDIO_LABEL:
            return None
        return self.audio_map.get(label)

    def _show_offset_note(self, ident: str | None):
        if not IS_WINDOWS:
            return
        self.offset_note_label.configure(
            text=offset_note(stored_offset(self._audio_offsets, ident)) if ident else "kein Mikrofon gewählt"
        )

    def _apply_stored_offset(self, ident: str | None):
        """Mikrofonwechsel: gespeicherten Versatz dieses Mikrofons laden (sonst 0)."""
        entry = stored_offset(self._audio_offsets, ident)
        ms = entry["ms"] if entry else 0
        self.audio_offset_var.set(ms)
        self._update_offset_label(ms)
        self._show_offset_note(ident)
        self.sync_marker_var.set(bool(self._sync_markers.get(ident)) if ident else False)

    def _start_mic_meter(self, index: int | None):
        if self._mic_level_meter:
            self._mic_level_meter.stop()
            self._mic_level_meter = None
        if index is None:
            self.mic_meter.set_unavailable("Kein Mikrofon gefunden")
            return
        meter = LevelMeter(index)
        if meter.start():
            self._mic_level_meter = meter
        else:
            self.mic_meter.set_unavailable("Gerät konnte nicht geöffnet werden")

    def _start_speaker_meter(self, index: int | None):
        if self._speaker_level_meter:
            self._speaker_level_meter.stop()
            self._speaker_level_meter = None
        if index is None:
            self.speaker_meter.set_unavailable("Kein Systemton-Gerät gefunden")
            return
        meter = LevelMeter(index)
        if meter.start():
            self._speaker_level_meter = meter
        else:
            self.speaker_meter.set_unavailable("Gerät konnte nicht geöffnet werden")

    def _pause_meters(self):
        """
        Gibt beide Vorschau-Geräte frei. WICHTIG vor dem Start einer echten
        Aufnahme: manche Systeme (v. a. Windows/DirectShow) erlauben nur
        EINEM Prozess gleichzeitig Zugriff auf ein Aufnahmegerät - ohne
        das hier würde FFmpeg das Mikrofon u. U. nicht öffnen können,
        solange die Live-Vorschau es noch offen hält.
        """
        if self._mic_level_meter:
            self._mic_level_meter.stop()
            self._mic_level_meter = None
        if self._speaker_level_meter:
            self._speaker_level_meter.stop()
            self._speaker_level_meter = None

    def _resume_meters(self):
        self._on_audio_source_change()
        speaker_idx = self._index_for_meter_name(self.speaker_var.get())
        self._start_speaker_meter(speaker_idx)

    def _poll_meters(self):
        if self._closing:
            return  # keine neuen after-Schleifen im Zustand "schließt"
        if self._mic_level_meter:
            rms, peak = self._mic_level_meter.get_level()
            self.mic_meter.set_level(rms, peak)
            tell_guide(self, "set_level", rms, peak)
        if self._speaker_level_meter:
            rms, peak = self._speaker_level_meter.get_level()
            self.speaker_meter.set_level(rms, peak)
        self._meter_poll_job = self.after(METER_REFRESH_MS, self._poll_meters)

    # ==================================================================
    # EVENT-HANDLER
    # ==================================================================
    def _on_mode_change(self, value: str):
        if self._closing:
            return
        if value == MODE_REGION:
            self.region_label.configure(text="")
            self.withdraw()
            self._region_job = self.after(220, self._open_region_selector)
        else:
            self.region = None
            self.region_label.configure(text="")

    def _open_region_selector(self):
        self._region_job = None
        if self._closing:
            return
        try:
            result = RegionSelector(self).select()
        finally:
            self.deiconify()
            self.lift()

        if result:
            x, y, w, h = result
            self.region = result
            self.region_label.configure(text=f"✓ Bereich: {w} × {h} px  (bei {x}, {y})")
        else:
            self.region = None
            self.mode_var.set(MODE_FULLSCREEN)
            self.region_label.configure(text="")
        tell_guide(self, "region_done", bool(result))

    def _on_encoder_change(self, value: str):
        if self._closing:
            return  # im Zustand "schließt" keine neuen Prüf-Threads
        # WICHTIG: sowohl der libx265-Verfügbarkeitscheck als auch der neue
        # QSV-Hardwarecheck laufen NIE mehr synchron auf dem GUI-Thread -
        # beide starten echte FFmpeg-Testkodierungen, die je nach Hardware
        # spürbar dauern können und sonst die GUI kurz einfrieren würden.
        if value in QSV_ENCODERS:
            self.encoder_warning.configure(
                text="⏳  Prüfe Hardware-Unterstützung (Intel Quick Sync) ...",
                text_color=COLOR_WARNING,
            )
            self._check_encoder_async(
                value, check_qsv_available,
                fallback_msg=(
                    f"{value} konnte auf dieser Hardware nicht genutzt werden.\n\n"
                    "Intel Quick Sync setzt eine passende Intel-Grafikeinheit "
                    "(iGPU) mit aktuellem Treiber voraus. Es wird wieder auf "
                    "libx264 (Software-Encoder) umgeschaltet.",
                ),
                success_text="⚙  Intel Quick Sync (Hardware) aktiv.",
            )
        elif value == "libx265":
            self.encoder_warning.configure(
                text="⏳  Prüfe Verfügbarkeit ...", text_color=COLOR_WARNING,
            )
            self._check_encoder_async(
                value, check_encoder_available,
                fallback_msg=(
                    "libx265 ist in dieser FFmpeg-Version nicht enthalten.\n"
                    "Bitte installiere eine Full-Build oder nutze libx264."
                ),
                success_text="⚠  Erfordert hohe CPU-Leistung!",
            )
        else:
            self.encoder_warning.configure(text="")

    def _check_encoder_async(self, encoder: str, check_fn, fallback_msg: str, success_text: str):
        """
        Führt eine (potenziell langsame) Encoder-Verfügbarkeitsprüfung in
        einem Hintergrund-Thread aus und wendet das Ergebnis anschließend
        über self._post_to_gui(...) sicher im GUI-Thread an.
        """
        def worker():
            try:
                available = check_fn(encoder)
            except Exception:
                available = False
            # Falls die App inzwischen geschlossen wird/wurde, verwirft
            # _post_to_gui das Ergebnis bzw. schluckt den Fehler am bereits
            # zerstoerten Fenster (der FFmpeg-Testlauf selbst endet ueber
            # sein eigenes subprocess.run(timeout=...) spaetestens nach ~10s).
            self._post_to_gui(self._apply_encoder_check, encoder, available,
                              fallback_msg, success_text)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_encoder_check(self, encoder: str, available: bool, fallback_msg: str, success_text: str):
        # Falls der Nutzer in der Zwischenzeit (während die Prüfung im
        # Hintergrund lief) bereits einen anderen Encoder gewählt hat, darf
        # dieses veraltete Ergebnis nichts mehr überschreiben.
        if self.encoder_var.get() != encoder:
            return

        if available:
            self.encoder_warning.configure(text=success_text, text_color=COLOR_WARNING)
        else:
            messagebox.showwarning("Encoder nicht verfügbar", fallback_msg)
            self.encoder_var.set(DEFAULT_ENCODER)
            self.encoder_warning.configure(text="")

    def _browse_folder(self):
        folder = filedialog.askdirectory(
            title="Speicherort wählen", initialdir=self.path_var.get()
        )
        if folder:
            self.path_var.set(folder)

    # ==================================================================
    # VIDEO NACHTRÄGLICH VERKLEINERN (siehe optimizer.py)
    # ==================================================================
    def _choose_optimize_file(self):
        path = filedialog.askopenfilename(
            title="Videodatei wählen",
            filetypes=[
                ("Videodateien", "*.mp4 *.mov *.mkv *.avi"),
                ("Alle Dateien", "*.*"),
            ],
        )
        if path:
            self._set_optimize_file(path)

    def _set_optimize_file(self, path: str):
        """
        Setzt die Zieldatei fürs Verkleinern - sowohl per manueller Auswahl
        (_choose_optimize_file) als auch automatisch nach einer fertigen
        Video-Aufnahme (siehe _on_recording_stopped), damit der naheliegende
        Ablauf "gerade aufgenommen -> gleich verkleinern" keinen Umweg über
        den Dateidialog braucht.
        """
        self._optimize_input_path = path
        self.optimize_file_label.configure(
            text=os.path.basename(path), text_color=COLOR_TEXT_PRIMARY,
        )

    def _on_optimize_profile_change(self, label: str):
        profile = next((p for p in OPTIMIZE_PROFILES if p["label"] == label), None)
        if profile:
            self.optimize_profile_desc.configure(text=profile["description"])

    def _start_optimize(self):
        # Re-Entrancy-Schutz, gleiches Prinzip wie bei _start_recording:
        # ein zweiter Klick waehrend eine Optimierung schon laeuft wuerde
        # sonst einen zweiten, konkurrierenden FFmpeg-Prozess auf dieselbe
        # Ausgabedatei starten.
        if self._closing:
            return
        if self._optimize_thread is not None and self._optimize_thread.is_alive():
            return

        if not self._optimize_input_path or not os.path.isfile(self._optimize_input_path):
            messagebox.showwarning(
                "Keine Datei", "Bitte zuerst eine Videodatei auswählen.",
            )
            return

        profile = get_profile(self._profile_id_for_label(self.optimize_profile_var.get()))
        output_path = suggest_output_path(self._optimize_input_path)

        self.optimize_btn.configure(
            text="✕  Abbrechen", fg_color=COLOR_DANGER, hover_color=COLOR_DANGER_HOVER,
            command=self._cancel_optimize,
        )
        self.optimize_progress.set(0)
        self.optimize_status.configure(
            text="Starte Optimierung …", text_color=COLOR_TEXT_MUTED,
        )

        self._optimize_thread = OptimizeThread(
            self._optimize_input_path, output_path, profile,
            on_progress=lambda p: self._post_to_gui(self._on_optimize_progress, p),
            on_finish=lambda out, orig, new: self._post_to_gui(self._on_optimize_finish, out, orig, new),
            on_error=lambda m: self._post_to_gui(self._on_optimize_error, m),
        )
        self._optimize_thread.start()

    def _profile_id_for_label(self, label: str) -> str:
        for profile in OPTIMIZE_PROFILES:
            if profile["label"] == label:
                return profile["id"]
        return OPTIMIZE_PROFILES[0]["id"]

    def _cancel_optimize(self):
        if self._optimize_thread:
            self._optimize_thread.cancel()
        self.optimize_status.configure(text="Wird abgebrochen …", text_color=COLOR_TEXT_MUTED)
        self.optimize_btn.configure(state="disabled")
        self.after(200, self._poll_optimize_cancelled)

    def _poll_optimize_cancelled(self):
        if self._closing:
            return
        if self._optimize_thread and self._optimize_thread.is_alive():
            self.after(200, self._poll_optimize_cancelled)
            return
        self.optimize_status.configure(text="Abgebrochen.", text_color=COLOR_TEXT_MUTED)
        self.optimize_progress.set(0)
        self._reset_optimize_button()

    def _on_optimize_progress(self, percent: float | None):
        if percent is None:
            self.optimize_status.configure(text="Wird verkleinert …")
            return
        self.optimize_progress.set(percent / 100)
        self.optimize_status.configure(text=f"Wird verkleinert … {percent:.0f} %")

    def _on_optimize_finish(self, output_path: str, original_bytes: int, new_bytes: int):
        self.optimize_progress.set(1.0)
        self._reset_optimize_button()

        orig_mb = original_bytes / (1024 * 1024)
        new_mb = new_bytes / (1024 * 1024)
        saved_pct = (1 - new_bytes / original_bytes) * 100 if original_bytes else 0.0
        self.optimize_status.configure(
            text=f"✓ {orig_mb:.1f} MB → {new_mb:.1f} MB  ({saved_pct:.0f} % kleiner)",
            text_color=COLOR_SUCCESS,
        )
        if messagebox.askyesno(
            "Verkleinerung fertig",
            f"Neue Datei:\n{os.path.basename(output_path)}\n\n"
            f"{orig_mb:.1f} MB → {new_mb:.1f} MB  ({saved_pct:.0f} % kleiner)\n\n"
            "Ordner jetzt öffnen?",
        ):
            open_file_manager(output_path)

    def _on_optimize_error(self, message: str):
        self._reset_optimize_button()
        self.optimize_progress.set(0)
        self.optimize_status.configure(text="Fehlgeschlagen.", text_color=COLOR_DANGER)
        messagebox.showerror("Optimierung fehlgeschlagen", message[:600])

    def _reset_optimize_button(self):
        self.optimize_btn.configure(
            state="normal", text="🗜  Video verkleinern",
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            command=self._start_optimize,
        )

    # ==================================================================
    # BENCHMARK
    # ==================================================================
    def _start_benchmark(self):
        if self._closing or self._calibrating():
            return
        self.bench_btn.configure(state="disabled", text="⏳  Test läuft ...")
        self.start_btn.configure(state="disabled")
        self.bench_status.configure(
            text="Testaufnahme läuft ...", text_color=COLOR_TEXT_MUTED
        )

        self.benchmark_thread = BenchmarkThread(
            on_progress=lambda t: self._post_to_gui(self._bench_progress, t),
            on_finish=lambda r: self._post_to_gui(self._bench_finish, r),
            on_error=lambda m: self._post_to_gui(self._bench_error, m),
            screen_size=self._current_screen_size(),
        )
        self.benchmark_thread.start()

    def _bench_progress(self, text: str):
        self.bench_status.configure(text=text, text_color=COLOR_TEXT_MUTED)
        tell_guide(self, "work_progress", text)

    def _bench_finish(self, result: dict):
        # Entscheidungs-Matrix anwenden
        self.fps_var.set(result["fps"])
        self.encoder_var.set(result["encoder"])
        self.preset_var.set(result["preset"])
        self._on_encoder_change(result["encoder"])

        self.bench_status.configure(
            text=(f"{result['message']}\n"
                  f"Ø CPU: {result['avg_cpu']} %  •  Spitze: {result['peak_cpu']} %  •  "
                  f"{result['fps']} FPS / Preset: {result['preset']}"),
            text_color=result["color"],
        )
        self._reset_bench_buttons()
        self._save_settings()
        # Der Assistent zeigt das Ergebnis auf seiner Seite - ohne Dialog.
        if not tell_guide(self, "bench_done", result["message"], result["color"], True):
            messagebox.showinfo(result["title"], result["message"])

    def _bench_error(self, message: str):
        self.bench_status.configure(text=message, text_color=COLOR_DANGER)
        self._reset_bench_buttons()
        if not tell_guide(self, "bench_done", message, COLOR_DANGER, False):
            messagebox.showerror("Benchmark fehlgeschlagen", message)

    def _reset_bench_buttons(self):
        self.bench_btn.configure(state="normal", text="⚡  System testen & optimieren")
        self.start_btn.configure(state="normal")

    # ==================================================================
    # TON KALIBRIEREN + SYNC-MARKER (siehe calibration.py / syncfix.py)
    # ==================================================================
    FLASH_W, FLASH_H = 240, 140      # Blinkfeld (höchstens)
    FLASH_INSET = 8                  # Rand, der bei der Auswertung nicht zählt

    def _calibrating(self) -> bool:
        t = self._calib_thread
        return t is not None and t.is_alive()

    def _capture_area(self, mode_region: bool, region) -> tuple[int, int, int, int]:
        """
        Aufgenommener Bereich in Bildschirmkoordinaten (x, y, w, h).
        Sein Ursprung ist auch der Ursprung des Videobilds - daraus ergibt
        sich der Ausschnitt (crop) des Blinkfelds in der Datei.
        Vollbild: Hauptbildschirm (ddagrab nimmt output_idx=0 auf).
        """
        if mode_region and region:
            x, y, w, h = (int(v) for v in region)
            return x, y, w - w % 2, h - h % 2
        sw, sh = self._current_screen_size()
        return 0, 0, sw, sh

    def _plan_flash_field(self, area) -> dict | None:
        """Blinkfeld mittig im Bereich; None, wenn der Bereich zu klein ist."""
        ax, ay, aw, ah = area
        fw, fh = min(self.FLASH_W, aw - 20), min(self.FLASH_H, ah - 50)
        if fw < 80 or fh < 50:
            return None
        fx = ax + (aw - fw) // 2
        fy = ay + max(0, (ah - fh) // 2 - 15)
        i = self.FLASH_INSET
        return {
            "field": (fx, fy, fw, fh),
            "crop": (fx - ax + i, fy - ay + i, fw - 2 * i, fh - 2 * i),
        }

    def _open_flash_window(self, plan: dict, caption: str):
        """Kleines Fenster mit dem (zunächst schwarzen) Blinkfeld."""
        import tkinter as tk
        self._close_flash_window()
        fx, fy, fw, fh = plan["field"]
        win = tk.Toplevel(self)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#202020")
        win.geometry(f"{fw + 20}x{fh + 45}+{fx - 10}+{fy - 10}")
        flash = tk.Frame(win, bg="black", width=fw, height=fh)
        flash.place(x=10, y=10)
        tk.Label(win, text=caption, bg="#202020", fg="#bbbbbb",
                 font=("Segoe UI", 9)).place(x=0, y=fh + 18, width=fw + 20)
        win.update_idletasks()
        self._flash_window, self._flash_frame = win, flash

    def _flash_timing_note(self) -> str:
        d = list(getattr(self, "_flash_delays", []) or [])
        if not d:
            return "Blinken gezeichnet: keine Messwerte"
        return (f"Blinken gezeichnet: im Mittel {sum(d) / len(d):+.0f} ms, höchstens "
                f"{max(d):+.0f} ms nach dem geplanten Zeitpunkt ({len(d)} Blitze)")

    def _close_flash_window(self):
        win = getattr(self, "_flash_window", None)
        self._flash_window, self._flash_frame = None, None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _flash_at(self, due: float):
        """Blinkfeld zum Zeitpunkt due (perf_counter) kurz weiß schalten."""
        frame = getattr(self, "_flash_frame", None)
        if frame is None:
            return
        delay_ms = max(0, int(round((due - time.perf_counter()) * 1000)))

        def on():
            try:
                frame.configure(bg="white")
                frame.update_idletasks()
                # Kontrolle: wie viel später als geplant wurde gezeichnet?
                self._flash_delays.append((time.perf_counter() - due) * 1000.0)
            except Exception:
                pass

        def off():
            try:
                frame.configure(bg="black")
            except Exception:
                pass

        self.after(delay_ms, on)
        self.after(delay_ms + int(CALIB_FLASH_S * 1000), off)

    # ---- Kalibrierung -------------------------------------------------
    def _syncfix_active(self) -> bool:
        t = getattr(self, "_syncfix_thread", None)
        return t is not None and t.is_alive()

    def _shift_active(self) -> bool:
        t = getattr(self, "_shift_thread", None)
        return t is not None and t.is_alive()

    def shift_finished(self, problem: str, dst: str):
        """Sync-Werkzeug hat gespeichert (im GUI-Thread); sein Fenster kann schon zu sein."""
        name = os.path.basename(dst)
        if problem:
            self._set_status(f"Angeglichenes Video nicht gespeichert: {problem}", COLOR_DANGER)
        else:
            self._set_status(f"✓ Angeglichenes Video gespeichert: {name}", COLOR_SUCCESS)
        if self.sync_window is not None:
            self.sync_window.saved(problem, dst)

    # ---- Systemton --------------------------------------------------
    def _system_audio_enabled(self) -> bool:
        return bool(self.system_audio_var.get())

    def _on_system_audio_toggle(self):
        self._save_settings()
        if self._system_audio_enabled() and IS_WINDOWS:
            self._set_status("Systemton: Am Anfang jeder Aufnahme kommen 3 kurze Pieptöne "
                             "zum Abgleich von Bild und Ton - sie werden danach abgeschnitten.",
                             COLOR_TEXT_MUTED)

    def _show_system_note(self):
        entry = stored_offset(self._audio_offsets, SYSTEM_OFFSET_KEY)
        text = offset_note(entry)
        if entry:
            text = f"{entry['ms']:+d} ms, {text}"
        try:
            self.system_note_label.configure(text=text)
        except Exception:
            pass

    def _system_offset_ms(self) -> int:
        entry = stored_offset(self._audio_offsets, SYSTEM_OFFSET_KEY)
        return int(entry["ms"]) if entry else 0

    def _start_calibration(self, target: str = "mic", confirm: bool = True):
        if self._closing or self._calibrating() or self.recorder is not None:
            return
        if self._syncfix_active():
            self._set_status("Bitte warten – die letzte Aufnahme wird noch synchronisiert.",
                             COLOR_WARNING)
            return
        if self.benchmark_thread is not None and self.benchmark_thread.is_alive():
            return
        system = target == "system"
        label = "Systemton (digital)" if system else self.audio_var.get()
        ident = SYSTEM_OFFSET_KEY if system else self._current_audio_ident()
        if not ident:
            messagebox.showinfo("Ton kalibrieren",
                                "Bitte zuerst ein Mikrofon als Tonquelle wählen.")
            return
        if not system and looks_like_system_audio(label):
            messagebox.showinfo("Ton kalibrieren",
                                "Die Kalibrierung ist für Mikrofone gedacht. Beim Systemton "
                                "ist keine Korrektur nötig.")
            return
        mode_region = self.mode_var.get() == MODE_REGION
        if mode_region and not self.region:
            messagebox.showwarning("Kein Bereich", "Bitte zuerst einen Bereich wählen.")
            return
        plan = self._plan_flash_field(self._capture_area(mode_region, self.region))
        if plan is None:
            messagebox.showwarning("Bereich zu klein",
                                   "Der gewählte Bereich ist für das Blinkfeld zu klein. "
                                   "Bitte einen größeren Bereich oder Vollbild wählen.")
            return
        hints = ("• Lautsprecher oder Kopfhörer – egal, der Ton wird digital abgegriffen\n"
                 "• Windows-Lautstärke nicht stumm\n"
                 "• etwa eine Minute warten, keine anderen Töne abspielen\n\n") if system else (
                 "• Lautsprecher einschalten (kein geschlossener Kopfhörer)\n"
                 "• Lautstärke mittel\n"
                 "• etwa eine Minute ruhig sein\n\n")
        # confirm=False: der Assistent zeigt dieselben Hinweise auf seiner Seite.
        if confirm and not messagebox.askokcancel(
            "Ton kalibrieren",
            f"Gemessen wird für:\n{label}\n\n"
            f"{hints}"
            "Ein Feld blinkt in drei Durchläufen je 5-mal, dazu ertönen Pieptöne. "
            "Aufgenommen wird mit denselben Einstellungen wie bei einer echten "
            "Aufnahme (Bereich, Bildrate, Preset).",
        ):
            return

        self._pause_meters()
        self._flash_delays = []
        self._open_flash_window(plan, "Ton wird kalibriert – bitte nicht verdecken")
        for btn in (self.calib_btn, self.system_calib_btn, self.bench_btn, self.start_btn):
            btn.configure(state="disabled")
        self._calib_note_label = self.system_note_label if system else self.offset_note_label
        self._calib_note_label.configure(text="Messung wird vorbereitet ...")
        self._calib_ident = ident
        folder = self.path_var.get().strip()
        self._calib_thread = CalibrationThread(
            record_settings={
                "fps": self.fps_var.get(), "encoder": self.encoder_var.get(),
                "preset": self.preset_var.get(), "mode_region": mode_region,
                "region": self.region if mode_region else None,
                "audio_device": None if system else ident,
                "gain": self.mic_gain_var.get(), "denoise": self.denoise_var.get(),
                "screen_size": self._current_screen_size(),
                "system_audio": system, "system_gain": self.system_gain_var.get(),
            },
            crop=plan["crop"],
            log_dir=folder if os.path.isdir(folder) else None,
            on_flash=lambda due: self._post_to_gui(self._flash_at, due),
            flash_delays=lambda: list(self._flash_delays),
            on_progress=lambda t: self._post_to_gui(self._calib_progress, t),
            on_finish=lambda r: self._post_to_gui(self._calib_finish, r),
            on_error=lambda m: self._post_to_gui(self._calib_error, m),
        )
        self._calib_thread.start()

    def _calib_progress(self, text: str):
        getattr(self, "_calib_note_label", self.offset_note_label).configure(text=text)
        tell_guide(self, "work_progress", text)

    def _close_calibration(self):
        self._close_flash_window()
        for btn in (self.bench_btn, self.start_btn):
            btn.configure(state="normal")
        if IS_WINDOWS:
            self.calib_btn.configure(state="normal")
            self.system_calib_btn.configure(state="normal")
        try:
            self._resume_meters()
        except Exception:
            pass

    def _calib_finish(self, result: dict):
        self._close_calibration()
        if result.get("log_path"):
            self._append_recording_log(result["log_path"], self._flash_timing_note())
        ident = getattr(self, "_calib_ident", None)
        log_hint = (f"\n\nProtokoll: {os.path.basename(result['log_path'])}"
                    if result.get("log_path") else "")
        if not result.get("ok"):
            self._show_offset_note(self._current_audio_ident())
            self._show_system_note()
            tell_guide(self, "calib_done", False,
                       result.get("reason") or "Die Messung hat nicht geklappt.")
            messagebox.showwarning("Kalibrierung nicht möglich",
                                   (result.get("reason") or "Unbekannter Fehler.") + log_hint)
            return
        ms = int(result["correction_ms"])
        late = -ms
        self._audio_offsets = remember_offset(self._audio_offsets, ident, ms, SOURCE_CALIBRATED)
        if ident == self._current_audio_ident():
            self._apply_stored_offset(ident)
        self._show_system_note()
        self._save_settings()
        tell_guide(self, "calib_done", True, "Fertig. Der Abgleich ist für dieses Mikrofon "
                                             "gespeichert.")
        what = (f"Der Ton kommt {late} ms zu spät." if late > 0 else
                f"Der Ton kommt {-late} ms zu früh." if late < 0 else
                "Ton und Bild sind bereits synchron.")
        rest = ", ".join(f"{r:+d}" for r in result.get("rest_ms", []))
        if ident == SYSTEM_OFFSET_KEY:
            messagebox.showinfo(
                "Systemton kalibriert",
                f"{what}\nSystemton-Versatz auf {ms:+d} ms gesetzt und gespeichert.\n\n"
                f"Gegenprobe über {result['good_runs']} Durchläufe: Rest {rest} ms "
                f"(Schwankung {result['run_spread_ms']} ms)."
                + ("" if result.get("stable") else
                   "\n\nDie Werte schwanken stärker als erwartet – bitte wiederholen.")
                + log_hint,
            )
            return
        if result.get("stable"):
            messagebox.showinfo(
                "Kalibrierung abgeschlossen",
                f"{what}\nTon-Versatz auf {ms:+d} ms gesetzt und für dieses Mikrofon "
                f"gespeichert.\n\nGegenprobe über {result['good_runs']} Durchläufe: "
                f"Rest {rest} ms (Schwankung {result['run_spread_ms']} ms).{log_hint}",
            )
            return
        enable = messagebox.askyesno(
            "Mikrofon schwankt",
            f"{what.replace('kommt', 'kam im Mittel')}\nDie Verzögerung schwankt aber von "
            f"Aufnahme zu Aufnahme um {result['run_spread_ms']} ms (Rest {rest} ms). "
            f"Ein fester Wert ist hier nicht zuverlässig.\n\n"
            f"Der Ton-Versatz ist als Startwert auf {ms:+d} ms gesetzt.\n\n"
            "Sync-Marker für dieses Mikrofon einschalten? Dann wird der "
            "Versatz in jeder Aufnahme gemessen und korrigiert (kurzes Blinken und Piepen "
            "am Anfang, das danach weggeschnitten wird). Bitte das Ergebnis mit VLC oder "
            f"einem anderen Gerät prüfen – nicht mit dem Windows-Standard-Player.{log_hint}",
        )
        if enable and ident:
            self._sync_markers[ident] = True
            if ident == self._current_audio_ident():
                self.sync_marker_var.set(True)
            self._save_settings()

    def _calib_error(self, message: str):
        self._close_calibration()
        self._show_system_note()
        self._show_offset_note(self._current_audio_ident())
        tell_guide(self, "calib_done", False, message.split("\n")[0])
        messagebox.showerror("Kalibrierung fehlgeschlagen", message)

    # ---- Sync-Marker (während der Aufnahme) -----------------------------
    def _on_sync_marker_toggle(self):
        ident = self._current_audio_ident()
        if not ident:
            # Der Haken gilt je Mikrofon - ohne Tonquelle gibt es nichts zu merken.
            self.sync_marker_var.set(False)
            self._set_status("Sync-Marker: bitte zuerst ein Mikrofon als Tonquelle wählen.",
                             COLOR_WARNING)
            return
        self._sync_markers[ident] = bool(self.sync_marker_var.get())
        self._save_settings()

    def _plan_marker(self, audio_device, audio_label: str, audio_only: bool,
                     mode_region: bool, region) -> dict | None:
        """Marker für diese Aufnahme planen - None, wenn er nicht dran ist."""
        if not IS_WINDOWS or audio_only:
            return None
        if self._system_audio_enabled():
            # Systemton: Der Marker läuft IMMER - der Versatz des digital
            # mitgeschnittenen Tons schwankt auf langsamen Rechnern von
            # Aufnahme zu Aufnahme (FFmpeg-Startdauer), ein fester Wert hilft
            # dort nicht. Gemessen wird am digital aufgenommenen Piepton;
            # mit Mikrofon getrennte Tonspuren (siehe syncfix.build_mix_fix_command).
            plan = self._plan_flash_field(self._capture_area(mode_region, region))
            if plan is None:
                self._marker_skip_reason = "Bereich für das Blinkfeld zu klein"
            return plan
        if not audio_device:
            return None
        if not self._sync_markers.get(audio_device) or looks_like_system_audio(audio_label):
            return None
        plan = self._plan_flash_field(self._capture_area(mode_region, region))
        if plan is None:
            self._marker_skip_reason = "Bereich für das Blinkfeld zu klein"
        return plan

    def _marker_active(self) -> bool:
        t = getattr(self, "_marker_thread", None)
        return t is not None and t.is_alive()

    def _start_marker(self):
        plan = self._marker_plan
        if not plan or self._closing:
            return
        self._flash_delays = []
        self._open_flash_window(plan, "Bitte warten, noch nichts starten")
        self._marker_thread = MarkerThread(
            on_flash=lambda due: self._post_to_gui(self._flash_at, due),
            on_done=lambda info: self._post_to_gui(self._marker_done, info),
        )
        self._marker_thread.start()

    def _marker_done(self, info: dict):
        self._close_flash_window()
        self._marker_info = info
        rec = self.recorder
        if info.get("ok") and rec is not None:
            try:
                self._marker_end_s = float(rec.get_elapsed())
            except Exception:
                self._marker_end_s = None
        if rec is not None:
            self.after(GO_HINT_DELAY_MS, self._show_go_hint, self.mini_panel)

    def _run_syncfix(self, path: str, log_path, after):
        """
        Korrektur im Hintergrund; danach after(result, cut_s) im GUI-Thread.
        Das Ergebnis schreibt der Worker selbst ins Log (reine Datei-Ein-/
        Ausgabe) - so steht es auch dann drin, wenn die App gerade schließt
        und _post_to_gui den GUI-Auftrag verwirft.
        """
        self._set_status("Ton wird synchronisiert – bei langen Aufnahmen einige Minuten …", COLOR_TEXT_MUTED)

        def finished(res):
            self._append_recording_log(log_path, describe_fix(res))
            self._post_to_gui(self._syncfix_done, res, after)

        self._syncfix_thread = SyncFixThread(
            path, self._marker_plan["crop"], self._marker_end_s,
            draw_delay_ms=draw_delay_ms(self._flash_delays),
            on_finish=finished,
            mix_tracks=self._separate_tracks,
        )
        self._syncfix_thread.start()

    def _syncfix_done(self, result: dict, after):
        cut = float(result.get("cut_s") or 0.0) if result.get("fixed") else 0.0
        after(result, cut)

    # ==================================================================
    # AUFNAHME
    # ==================================================================
    def _start_recording(self):
        # Re-Entrancy-Schutz: ohne dies würde ein Doppelklick innerhalb des
        # kurzen Fensters, bis FFmpeg tatsächlich gestartet ist (_on_recording_started
        # kommt asynchron erst nach dem Prozessstart), einen zweiten,
        # verwaisten RecorderThread/FFmpeg-Prozess samt zweitem MiniPanel
        # erzeugen. self.recorder ist nur zwischen Start und Stop gesetzt.
        if self._closing or self._calibrating():
            return
        if self.recorder is not None:
            return
        if self._syncfix_active():
            # Die Korrektur liest Zustand dieser Aufnahme (Marker, Tonquelle);
            # eine neue Aufnahme würde ihn überschreiben.
            self._set_status("Bitte warten – die letzte Aufnahme wird noch synchronisiert.",
                             COLOR_WARNING)
            messagebox.showinfo(
                "Einen Moment noch",
                "Die letzte Aufnahme wird gerade noch fertiggestellt (Ton und Bild werden "
                "angeglichen).\n\nBitte gleich noch einmal auf Aufnahme drücken.")
            return

        folder = self.path_var.get().strip()
        if not os.path.isdir(folder):
            messagebox.showerror("Ungültiger Pfad", "Der Speicherort existiert nicht.")
            return

        autostop = None
        if self.timer_on_var.get():
            seconds = auto_stop.parse_duration(self.timer_h_var.get(), self.timer_m_var.get())
            if seconds is None:
                messagebox.showwarning(
                    "Timer", "Bitte für den Timer eine Dauer zwischen 1 Minute und "
                             "24 Stunden eintragen (nur ganze Zahlen).")
                return
            autostop = {"seconds": seconds, "limit": None,
                        "action": auto_stop.action_from_label(self.timer_action_var.get())}
        if self._countdown is not None:
            self._countdown._finish(False)     # neue Aufnahme: PC bleibt an

        audio_only = self.tabview.get() == TAB_AUDIO

        audio_label = self.audio_var.get()
        audio_device = self.audio_map.get(audio_label) if audio_label != NO_AUDIO_LABEL else None

        if self._system_audio_enabled() and audio_device and looks_like_system_audio(audio_label):
            messagebox.showwarning(
                "Systemton doppelt",
                "Als Tonquelle ist bereits ein Systemton-Eingang (Monitor/Stereomix) "
                "gewählt und zusätzlich „Systemton mit aufnehmen“ aktiv – der Ton "
                "käme doppelt (mit Hall) ins Video.\n\nBitte als Tonquelle ein "
                "Mikrofon oder „Kein Audio“ wählen.",
            )
            return

        if audio_only:
            mode_region = False
            region = None
            if not audio_device and not self._system_audio_enabled():
                messagebox.showwarning(
                    "Keine Audioquelle",
                    "Bitte im Audio-Tab zuerst eine Aufnahmequelle "
                    "(Mikrofon oder Systemton) auswählen.",
                )
                return
        else:
            mode_region = self.mode_var.get() == MODE_REGION
            region = self.region
            if mode_region and not region:
                messagebox.showwarning("Kein Bereich", "Bitte zuerst einen Bereich wählen.")
                return

        # Sync-Marker fuer diese Aufnahme planen (siehe syncfix.py)
        self._marker_skip_reason = None
        self._marker_end_s = None
        self._marker_info = None
        self._marker_plan = self._plan_marker(audio_device, audio_label, audio_only,
                                              mode_region, region)
        # Mikrofon + Systemton mit Marker: getrennte Tonspuren, gemischt wird
        # nach der Messung (sonst ließe sich nur beides gemeinsam verschieben).
        system_marker = bool(self._marker_plan and self._system_audio_enabled())
        self._separate_tracks = bool(system_marker and audio_device)

        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        extension = AUDIO_ONLY_EXTENSION if audio_only else "mp4"
        output_path = os.path.join(folder, f"Aufnahme_{timestamp}.{extension}")

        settings = {
            "output_path": output_path,
            "fps": self.fps_var.get(),
            "encoder": self.encoder_var.get(),
            "preset": self.preset_var.get(),
            "mode_region": mode_region,
            "region": region,
            "audio_device": audio_device,
            "audio_only": audio_only,
            "gain": self.mic_gain_var.get(),
            "denoise": self.denoise_var.get(),
            "audio_offset_ms": self._audio_offset_ms(),
            # Auf dem GUI-Thread ermittelt - siehe _current_screen_size().
            "screen_size": self._current_screen_size(),
            "marker_keyframes": self._marker_plan is not None,
            # Systemton (loopback.py)
            "system_audio": self._system_audio_enabled(),
            "system_gain": float(self.system_gain_var.get()),
            # Mit Marker wird der Systemton-Versatz je Aufnahme gemessen.
            "system_offset_ms": 0 if system_marker else self._system_offset_ms(),
            "system_separate": self._separate_tracks,
        }

        # Für _on_recording_started() (siehe dort): merken, WELCHER Modus
        # tatsächlich in diesem FFmpeg-Kommando gelandet ist - der Nutzer
        # kann den Tab ja theoretisch noch wechseln, bevor _on_recording_started
        # (kommt asynchron ~0.8s später) feuert. Dort erneut self.tabview.get()
        # abzufragen würde dann fälschlich den NEUEN Tab statt des tatsächlich
        # aufgenommenen Modus anzeigen (nur die MiniPanel-Beschriftung wäre
        # betroffen, nicht die Aufnahme selbst - aber trotzdem irreführend).
        self._active_audio_only = audio_only
        # Merken, ob ueberhaupt eine Tonquelle im Spiel war - nur dann ist
        # eine fehlende Audiospur in der fertigen Datei ein Befund und
        # keine voellig normale Bild-ohne-Ton-Aufnahme.
        self._recording_had_audio = (bool(settings.get("audio_device")) or audio_only
                                     or bool(settings.get("system_audio")))
        # Quelltyp fuer Diagnose und Stille-Hinweis (Mikrofon/Systemton/unbekannt)
        self._recording_source_kind = (
            SOURCE_SYSTEM if settings.get("system_audio") and not settings.get("audio_device")
            else recording_source_kind(audio_label, self.audio_map))
        self._rec_system_note = (
            f"an, Lautstärke {settings['system_gain']:.1f}×, Versatz "
            f"{settings['system_offset_ms']:+d} ms" if settings.get("system_audio") else "aus")

        # Gewaehlte Einstellungen (v. a. die Tonquelle) fuer den naechsten
        # Programmstart merken.
        self._save_settings()

        # Vorschau-Geräte freigeben, BEVOR FFmpeg versucht, dieselbe
        # Audioquelle zu öffnen (siehe _pause_meters).
        self._pause_meters()

        # Standard-Ausgabegerät zum Aufnahmestart festhalten (fürs Log).
        self._rec_output_device = default_output_device_name()
        offset_ms = self._audio_offset_ms()
        entry = stored_offset(self._audio_offsets, audio_device)
        self._rec_offset_note = (
            f"{offset_ms:+d} ms ({offset_note(entry)})" if entry and entry["ms"] == offset_ms
            else f"{offset_ms:+d} ms"
        ) if offset_ms else "0 ms"

        self.recorder = RecorderThread(
            settings,
            on_started=lambda: self._post_to_gui(self._on_recording_started),
            on_stopped=lambda p, s: self._post_to_gui(self._on_recording_stopped, p, s),
            on_error=lambda m: self._post_to_gui(self._on_recording_error, m),
            on_capture_lost=lambda: self._post_to_gui(self._on_capture_lost),
        )
        self._autostop, self._autostop_fired = autostop, False
        self._capture_lost_at = None
        if self.sync_window is not None:
            self.sync_window.hide()     # käme sonst mit ins Bild; Speichern läuft weiter
        # Standby/Bildschirm-Aus würden die Bildaufnahme abbrechen.
        auto_stop.keep_awake(True)
        self.recorder.start()

        self._set_status("Aufnahme wird gestartet ...", COLOR_ACCENT)

    def _on_recording_started(self):
        if self._closing:
            return  # kein MiniPanel, kein Timer im Zustand "schließt"
        # Hauptfenster ausblenden -> spart RAM/CPU auf schwacher Hardware
        self.withdraw()

        # Den tatsächlich aufgenommenen Modus verwenden (siehe _start_recording),
        # NICHT erneut self.tabview.get() - der Tab könnte inzwischen
        # gewechselt worden sein, während FFmpeg noch startete.
        audio_only = self._active_audio_only

        self.mini_panel = MiniPanel(
            self, fps=self.fps_var.get(),
            on_pause=self._toggle_pause, on_stop=self._stop_recording,
        )
        self.mini_panel.set_fps_text("Audio" if audio_only else f"{self.fps_var.get()} FPS")
        if self._autostop:
            # Vorläufig, falls der Marker nie endet; genau ab "Jetzt loslegen".
            self._autostop["limit"] = self._autostop["seconds"] + 30
        self._tick_timer()
        if self._marker_plan:
            self.mini_panel.set_hint("Bitte warten: 3 Pieptöne …", COLOR_WARNING)
            self._start_marker()
        else:
            self._show_go_hint(self.mini_panel)

    def _show_go_hint(self, panel):
        """"Jetzt loslegen" im Mini-Bedienfeld, verschwindet von selbst wieder."""
        if self._closing or panel is None or panel is not self.mini_panel:
            return      # Aufnahme inzwischen gestoppt (oder schon die nächste)
        if self._picture_lost():
            return      # die Warnung bleibt stehen
        panel.set_hint("✓  Jetzt loslegen", COLOR_SUCCESS)
        if self._autostop and self.recorder is not None:
            self._autostop["limit"] = self.recorder.get_elapsed() + self._autostop["seconds"]

        def clear():
            if panel is self.mini_panel and not self._picture_lost():
                panel.set_hint("")
                if self._autostop:
                    self._autostop["show"] = True   # ab jetzt Restzeit statt Hinweis
                    self._show_remaining()
        self.after(GO_HINT_SHOW_MS, clear)

    def _picture_lost(self) -> bool:
        return getattr(self.recorder, "capture_lost_at", None) is not None

    def _on_capture_lost(self):
        """Bildquelle abgebrochen, nur der Ton läuft weiter: sofort deutlich zeigen."""
        if self._closing or self.mini_panel is None or self.recorder is None:
            return
        self.mini_panel.set_hint("⚠ Bild weg! Bitte Stopp, dann neu starten", COLOR_DANGER)

    @staticmethod
    def _lost_text(seconds: float) -> str:
        m, s = divmod(int(seconds), 60)
        return f"{m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f"{m:02d}:{s:02d}"

    # ---- Aufnahme-Timer (siehe auto_stop.py) ----------------------------
    def _show_remaining(self):
        stop = self._autostop
        if self._picture_lost():
            return
        if stop and stop.get("show") and self.mini_panel and self.recorder:
            self.mini_panel.set_hint(
                auto_stop.remaining_text(stop["limit"] - self.recorder.get_elapsed(),
                                         stop["action"]), COLOR_BG_INPUT)

    def _autostop_due(self) -> bool:
        stop = getattr(self, "_autostop", None)
        return bool(stop and stop["limit"] is not None and self.recorder is not None
                    and self.recorder.get_elapsed() >= stop["limit"])

    def _autostop_saved(self) -> bool:
        """
        Datei ist fertig gespeichert (inkl. Ton-Abgleich). True, wenn der Timer
        sie beendet hat und jetzt der Countdown läuft - dann keine Rückfragen,
        es sitzt vermutlich niemand davor.
        """
        if not getattr(self, "_autostop_fired", False):
            return False
        self._autostop_fired = False
        action = self._autostop["action"]
        self.timer_on_var.set(False)      # die nächste Aufnahme läuft ohne Timer
        if action == auto_stop.ACTION_STOP:
            return False
        self._countdown = CountdownDialog(self, action,
                                          lambda go: self._countdown_done(action, go))
        return True

    def _countdown_done(self, action: str, execute: bool):
        self._countdown = None
        if self._closing:
            return
        if not execute or self.recorder is not None:
            self._set_status("Abgebrochen – der PC bleibt an. Die Aufnahme ist gespeichert.",
                             COLOR_SUCCESS)
            return
        self._save_settings()

        saving = self._shift_thread

        def worker():
            try:
                if saving is not None:
                    saving.join()       # erst das angeglichene Video fertig schreiben
                auto_stop.perform(action)
            except Exception as exc:
                self._post_to_gui(self._set_status, f"Das hat nicht geklappt: {exc}",
                                  COLOR_DANGER)
        threading.Thread(target=worker, daemon=True).start()

    def _tick_timer(self):
        """Aktualisiert Timer + Blinkpunkt im Sekundentakt."""
        if self._closing or not (self.recorder and self.mini_panel):
            return

        try:
            self.mini_panel.update_timer(self.recorder.get_elapsed())
            self._show_remaining()
            if not self.recorder.is_paused:
                self._blink_state = not self._blink_state
                self.mini_panel.blink_dot(self._blink_state)
        except Exception:
            return

        if self._autostop_due():
            self._timer_job = None
            self._autostop_fired = True
            self._stop_recording()
            return
        self._timer_job = self.after(500, self._tick_timer)

    def _toggle_pause(self) -> bool:
        rec = self.recorder
        if self._closing or self._marker_active():
            # Zustand bleibt unverändert - nur den aktuellen melden
            # (während des Sync-Markers darf nicht pausiert werden).
            return bool(rec.is_paused) if rec else False
        return rec.toggle_pause() if rec else False

    def _stop_recording(self):
        if self._closing:
            return
        if self._timer_job:
            try:
                self.after_cancel(self._timer_job)
            except Exception:
                pass
            self._timer_job = None
        if self._marker_active():
            self._marker_thread.cancel()
        rec = self.recorder
        if rec:
            rec.stop()

    def _on_recording_stopped(self, path: str, success: bool):
        if self._closing:
            return  # kein Dialog, kein deiconify im Zustand "schließt"
        # Sync-Marker ggf. noch aktiv (Stopp/Fehler waehrend des Markers)
        if self._marker_active():
            self._marker_thread.cancel()
        self._close_flash_window()
        rec = self.recorder
        # Vor dem Zuruecksetzen sichern - wird gebraucht, um eine evtl.
        # vorzeitig abgeschnittene Aufnahme zu erkennen (siehe
        # DiagnosisThread) UND um im Fehlerfall die rohe
        # FFmpeg-Ausgabe in eine Log-Datei schreiben zu koennen, statt
        # sie nur (gekuerzt) in einer Dialogbox zu zeigen, die leicht
        # weggeklickt wird, bevor jemand den Text kopieren kann.
        # Eingefrorene Erfassungsdauer - die Finalisierungszeit nach dem
        # Stoppen zaehlt bewusst NICHT mit (sonst falscher Abschneide-Verdacht).
        elapsed = rec.get_capture_seconds() if rec else 0.0
        stderr_lines = list(rec._stderr_buffer) if rec else []
        command = list(rec.command) if rec else []
        # Angeforderte Bildrate merken - nur im Vergleich dazu laesst sich
        # sagen, ob die Aufnahme wirklich mitgekommen ist (siehe
        # _check_recording_fps).
        try:
            requested_fps = float(rec.settings.get("fps", 0)) if rec else 0.0
        except (TypeError, ValueError):
            requested_fps = 0.0
        try:
            audio_offset_ms = int(rec.settings.get("audio_offset_ms", 0) or 0) if rec else 0
        except (TypeError, ValueError):
            audio_offset_ms = 0

        if self.mini_panel:
            try:
                self.mini_panel.destroy()
            except Exception:
                pass
            self.mini_panel = None

        self._rec_loopback_summary = getattr(rec, "loopback_summary", "") if rec else ""
        self.deiconify()
        self.lift()
        if self.sync_window is not None:
            self.sync_window.deiconify()
        self.recorder = None
        self._resume_meters()
        self._capture_lost_at = getattr(rec, "capture_lost_at", None)
        if not success:
            auto_stop.keep_awake(False)       # sonst erst nach dem Ton-Abgleich
            self._autostop_fired = False      # nach einem Fehler bleibt der PC an

        # IMMER ein Log schreiben - unabhaengig von Erfolg oder Fehler.
        # Frueher entstand nur im Verdachtsfall eines, wodurch ausgerechnet
        # die schlimmsten Faelle (Datei unbrauchbar oder gar nicht erst
        # angelegt) voellig spurlos blieben. Ein kleines Textfile pro
        # Aufnahme ist der Preis dafuer, dass ein Problem immer
        # nachvollziehbar ist.
        log_path = self._write_recording_log(path, stderr_lines, command, elapsed, success)

        if self._autostop:
            self._append_recording_log(log_path, "Timer:          " + (
                f"{auto_stop.format_duration(self._autostop['seconds'])}, danach "
                f"{auto_stop.ACTION_LABELS[self._autostop['action']]}, "
                + ("abgelaufen" if self._autostop_fired else "vorher beendet")))

        if success:
            marker_note = self._marker_log_note()
            if marker_note:
                self._append_recording_log(log_path, marker_note)
            if not self._active_audio_only and (
                    getattr(self, "_separate_tracks", False)
                    or (self._marker_plan and self._marker_end_s)):
                def after(result, cut_s):
                    self._finish_saved(path, max(0.0, elapsed - cut_s), log_path,
                                       requested_fps, audio_offset_ms, result)
                self._run_syncfix(path, log_path, after)
                return
            self._finish_saved(path, elapsed, log_path, requested_fps, audio_offset_ms)
        else:
            hint = f"  (Details: {os.path.basename(log_path)})" if log_path else ""
            self._set_status(
                f"Aufnahme fehlgeschlagen – keine verwertbare Datei.{hint}",
                COLOR_DANGER,
            )

    def _marker_log_note(self) -> str | None:
        """Zeile zum Sync-Marker fuer das Log, falls er geplant war oder entfiel."""
        if self._marker_skip_reason:
            return f"Sync-Marker:    übersprungen – {self._marker_skip_reason}"
        if not self._marker_plan:
            return None
        info = self._marker_info or {}
        if not self._marker_end_s:
            why = info.get("error") or "Aufnahme vor Ende des Markers gestoppt"
            return f"Sync-Marker:    nicht vollständig abgespielt ({why}) – keine Korrektur"
        note = (f"Sync-Marker:    abgespielt über {info.get('device') or '?'} "
                f"(gemeldete Latenz {info.get('latency_ms')} ms), Ende bei "
                f"{self._marker_end_s:.2f} s\n                {self._flash_timing_note()}")
        note += (f"\n                Tonausgabe: Aussetzer {info.get('underruns', '?')}, "
                 f"größte Taktabweichung {info.get('max_drift_ms', '?')} ms")
        for err in info.get("errors") or []:
            note += f"\n                nicht genutzt: {err}"
        return note

    def _finish_saved(self, path: str, elapsed: float, log_path, requested_fps: float,
                      audio_offset_ms: int, fix_result: dict | None = None):
        """Gespeicherte Aufnahme: Status, Diagnose, Rückfrage 'Ordner öffnen'."""
        auto_stop.keep_awake(False)
        if self._closing:
            return
        try:
            size_mb = os.path.getsize(path) / (1024 * 1024)
        except OSError:
            size_mb = 0.0
        self._set_status(
            f"✓ Gespeichert: {os.path.basename(path)}  ({size_mb:.1f} MB)",
            COLOR_SUCCESS,
        )
        # Nur bei echten VIDEO-Aufnahmen als Vorauswahl für "Video
        # verkleinern" übernehmen - eine reine .m4a-Tonaufnahme hat
        # keinen Videostream, den die Optimierungsprofile (allesamt
        # Video-Encoder) verarbeiten könnten.
        if not self._active_audio_only:
            self._set_optimize_file(path)
        lost = getattr(self, "_capture_lost_at", None)
        if lost is None:        # sonst käme dieselbe Warnung ein zweites Mal
            self._start_diagnosis(path, elapsed, log_path, requested_fps,
                                  self._recording_had_audio, audio_offset_ms)
        else:
            self._set_status(f"⚠ Gespeichert, aber das Bild brach nach {self._lost_text(lost)} ab",
                             COLOR_WARNING)
        if self._autostop_saved():
            return
        if lost is not None:
            messagebox.showwarning(
                "Bild abgebrochen",
                f"Windows hat die Bildaufnahme nach {self._lost_text(lost)} unterbrochen. "
                "Ab da enthält die Datei höchstens noch Ton.\n\n"
                "Typische Auslöser: Bildschirm gesperrt, Standby, geänderte Auflösung "
                "oder eine Administrator-Abfrage.")
        sync_line = ""
        if fix_result is not None:
            if fix_result.get("fixed"):
                sync_line = (f"\nTon synchronisiert ({fix_result['lateness_ms']:+d} ms "
                             "korrigiert, Marker entfernt).")
            else:
                sync_line = (f"\nSync-Marker nicht ausgewertet: "
                             f"{fix_result.get('reason') or '?'} – Datei unverändert.")
        if messagebox.askyesno(
            "Aufnahme fertig",
            f"Datei gespeichert:\n{os.path.basename(path)}  ({size_mb:.1f} MB){sync_line}\n\n"
            "Ordner jetzt öffnen?",
        ):
            open_file_manager(path)

    def _start_diagnosis(self, path: str, capture_seconds: float, log_path: str | None,
                         requested_fps: float = 0.0, had_audio: bool = False,
                         audio_offset_ms: int = 0):
        """
        Startet die nachträgliche Prüfung der fertigen Aufnahme im
        Hintergrund (siehe diagnosis.DiagnosisThread): Dauer, Streams,
        Bildrate, Stille und Spur-Enden - verglichen mit der EINGEFRORENEN
        Erfassungsdauer, nicht mit der Zeit bis zum Ende der Finalisierung.

        Hintergrund: ein Aussetzer der Audioaufnahme (z. B. Puffer-
        Überlauf beim Mikrofon) kann FFmpeg dazu bringen, den Audio-Input
        vorzeitig zu beenden - das passiert mit sauberem Exit-Code, wird
        also von RecorderThread NICHT als Fehler erkannt. Diese Prüfung
        holt das nachträglich sichtbar nach. Im Zustand "schließt" wird
        sie nicht gestartet; beim Schließen bricht _on_close sie ab.
        """
        if self._closing:
            return
        source_kind = self._recording_source_kind
        self._diagnosis_thread = DiagnosisThread(
            path,
            capture_seconds=capture_seconds,
            requested_fps=requested_fps,
            had_audio=had_audio,
            audio_only=self._active_audio_only,
            audio_offset_ms=audio_offset_ms,
            source_kind=source_kind,
            # Protokoll direkt (reine Datei-Ein-/Ausgabe, kein Tkinter)
            log=lambda text: self._append_recording_log(log_path, text),
            warn=lambda kind, *details: self._on_diagnosis_warning(kind, log_path, *details),
        )
        self._diagnosis_thread.start()

    def _on_diagnosis_warning(self, kind: str, log_path: str | None, *details):
        """Läuft im DiagnosisThread: Befund über _post_to_gui an den passenden Dialog."""
        if kind == "unreadable":
            self._post_to_gui(self._warn_unreadable_file, log_path)
        elif kind == "no_audio":
            self._post_to_gui(self._warn_no_audio_stream, log_path)
        elif kind == "silent":
            source_kind = details[0] if details else self._recording_source_kind
            self._post_to_gui(self._warn_silent_audio, log_path, source_kind)
        elif kind == "truncation":
            capture, duration = details[:2]
            self._post_to_gui(self._warn_possible_truncation, capture, duration, log_path)
        elif kind == "track_short":
            capture, duration, warnings, truncated = details[:4]
            self._post_to_gui(self._warn_track_too_short, capture, duration,
                              warnings, truncated, log_path)

    def _write_recording_log(self, video_path: str, stderr_lines: list, command: list,
                             elapsed_seconds: float, success: bool) -> str | None:
        """
        Schreibt nach JEDER Aufnahme ein Protokoll neben die Datei -
        auch bei Erfolg.

        Zweck: eine Dialogbox zeigt nur gekürzten Text und wird leicht
        weggeklickt, bevor jemand ihn kopieren kann; und die frühere
        Variante, nur im Verdachtsfall zu protokollieren, ließ
        ausgerechnet die schlimmsten Fälle (Datei unbrauchbar oder gar
        nicht erst angelegt) spurlos verschwinden.

        Neben der FFmpeg-Ausgabe wird bewusst auch das vollständige
        FFmpeg-Kommando festgehalten: ohne die tatsächlich verwendeten
        Parameter lässt sich ein Fehlerbild kaum nachvollziehen.
        """
        try:
            log_path = os.path.splitext(video_path)[0] + "_aufnahme-log.txt"
            try:
                size_info = f"{os.path.getsize(video_path)} Bytes"
            except OSError:
                size_info = "Datei nicht vorhanden"

            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"ScreenRec Pro v{APP_VERSION} [{BUILD_STAMP}]\n")
                f.write(f"Zeitpunkt:      {datetime.now().isoformat(timespec='seconds')}\n")
                lost = getattr(self, "_capture_lost_at", None)
                f.write("Ergebnis:       " + (
                    "FEHLGESCHLAGEN" if not success else
                    "OK" if lost is None else
                    f"UNVOLLSTÄNDIG - Bild nach {self._lost_text(lost)} abgebrochen") + "\n")
                f.write(f"Aufnahmedauer:  {elapsed_seconds:.1f}s\n")
                f.write(f"Datei:          {os.path.basename(video_path)} ({size_info})\n")
                f.write(f"Aufnahmeverfahren: {self._capture_method_from(command)}\n")
                f.write(f"FFmpeg:         {ffmpeg_version()}\n")
                inputs = audio_inputs_from_command(command)
                f.write(f"Mikrofon/Tonquelle: {' + '.join(inputs) if inputs else 'kein Ton'}\n")
                output = getattr(self, "_rec_output_device", None)
                f.write(f"Ausgabegerät:   {output or 'nicht ermittelbar'} (Windows-Standardgerät beim Aufnahmestart)\n")
                f.write(f"Ton-Versatz:    {getattr(self, '_rec_offset_note', '0 ms')}\n")
                f.write(f"Systemton:      {getattr(self, '_rec_system_note', 'aus')}\n")
                if getattr(self, "_rec_loopback_summary", ""):
                    f.write(f"                {self._rec_loopback_summary}\n")
                f.write("\nFFmpeg-Kommando:\n")
                f.write("-" * 60 + "\n")
                f.write(" ".join(command) if command else "(nicht erfasst)")
                f.write("\n\nFFmpeg-Ausgabe (stderr, letzte Zeilen):\n")
                f.write("-" * 60 + "\n")
                f.write("\n".join(stderr_lines) if stderr_lines else "(keine Ausgabe erfasst)")
                f.write("\n")
            return log_path
        except Exception:
            return None

    @staticmethod
    def parse_achieved_fps(media_info: str) -> float | None:
        """
        Liest die TATSÄCHLICH erreichte Bildrate aus der Stream-Zeile.

        FFmpeg gibt dort zwei Werte aus: "9.17 fps" ist der echte
        Durchschnitt (Bilder geteilt durch Dauer), "60 tbr" nur die im
        Container eingetragene Sollrate. Genau diese Verwechslung
        verschleiert das Problem: eine Datei kann "60 tbr" tragen und
        trotzdem nur 9 Bilder pro Sekunde enthalten.
        (Implementierung GUI-frei in diagnosis.parse_achieved_fps.)
        """
        return parse_achieved_fps(media_info)

    def _check_recording_fps(self, media_info: str, requested_fps: float,
                             log_path: str | None):
        """
        Vergleicht erreichte mit angeforderter Bildrate.

        Wird BEWUSST nur protokolliert und NICHT als Warnung angezeigt.

        Eine niedrige Durchschnittsbildrate hat zwei völlig verschiedene
        Ursachen, die sich im Nachhinein an der Datei nicht
        unterscheiden lassen:
          1) Der Bildschirm hat sich kaum verändert. Unter Windows
             liefern die Aufnahmeverfahren dann von sich aus weniger
             Bilder - die Datei ist klein und trotzdem völlig korrekt,
             die Wiedergabe stimmt (die Zeitstempel passen, die Dauer
             stimmt). Das ist erwünscht und spart Platz.
          2) Der Encoder kam nicht hinterher (zu langsames Preset, zu
             hohe Bildrate) - dann fehlen tatsächlich Bilder.
        Eine Warnung würde nach jeder ruhigen Aufnahme fälschlich
        anschlagen; deshalb steht der Wert nur im Protokoll, wo er beim
        Nachforschen hilft, ohne im Normalbetrieb zu stören.
        (Die Diagnose nutzt dieselbe Funktion diagnosis.fps_log_line.)
        """
        line = fps_log_line(media_info, requested_fps)
        if line:
            self._append_recording_log(log_path, line)

    @staticmethod
    def _capture_method_from(command: list) -> str:
        """
        Liest aus dem tatsächlich ausgeführten Kommando ab, welches
        Bildschirm-Aufnahmeverfahren zum Zug kam. Wichtig fürs Protokoll:
        gdigrab und ddagrab unterscheiden sich auf derselben Hardware um
        ein Vielfaches in der erreichten Bildrate, und ddagrab fällt bei
        fehlender Unterstützung stillschweigend auf gdigrab zurück.
        """
        joined = " ".join(command)
        if "ddagrab" in joined:
            return "ddagrab (Desktop Duplication API, GPU)"
        if "gdigrab" in joined:
            return "gdigrab (GDI - langsamer Rückfallweg)"
        if "x11grab" in joined:
            return "x11grab (Linux)"
        if not command:
            return "(nicht erfasst)"
        return "(nur Ton)"

    def _append_recording_log(self, log_path: str | None, text: str):
        """
        Haengt einen nachtraeglich ermittelten Befund an ein bereits
        geschriebenes Protokoll an (die Dauerpruefung laeuft erst nach
        dem Schreiben des Logs im Hintergrund).
        """
        if not log_path:
            return
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n{text}\n")
        except Exception:
            pass

    def _warn_no_audio_stream(self, log_path: str | None):
        self._set_status("⚠ Aufnahme enthält keine Tonspur", COLOR_WARNING)
        log_hint = (
            f"\n\nDetails im Protokoll:\n{os.path.basename(log_path)}"
            if log_path else ""
        )
        messagebox.showwarning(
            "Keine Tonspur in der Aufnahme",
            "Es war eine Tonquelle ausgewählt, die fertige Datei enthält "
            "aber keinen Audiostream.\n\n"
            "Meist liegt das daran, dass das Aufnahmegerät von einem anderen "
            "Programm belegt ist oder Windows der App den Mikrofonzugriff "
            "verweigert (Einstellungen → Datenschutz → Mikrofon)."
            f"{log_hint}",
        )

    def _warn_silent_audio(self, log_path: str | None, source_kind: str | None = None):
        self._set_status("⚠ Tonspur ist stumm", COLOR_WARNING)
        log_hint = (
            f"\n\nDetails im Protokoll:\n{os.path.basename(log_path)}"
            if log_path else ""
        )
        # Hinweise abhängig vom Quelltyp (Mikrofon/Systemton/unbekannt),
        # siehe diagnosis.silent_audio_hint.
        causes = silent_audio_hint(source_kind or self._recording_source_kind, IS_WINDOWS)
        messagebox.showwarning(
            "Tonspur ist stumm",
            "Die Aufnahme hat zwar eine Tonspur, darauf ist aber nichts zu hören.\n\n"
            "Mögliche Ursachen:\n" + causes + log_hint,
        )

    def _warn_unreadable_file(self, log_path: str | None):
        self._set_status("⚠ Datei beschädigt – Dauer nicht auslesbar", COLOR_DANGER)
        log_hint = (
            f"\n\nDetails wurden gespeichert in:\n{os.path.basename(log_path)}"
            if log_path else ""
        )
        messagebox.showwarning(
            "Aufnahme vermutlich beschädigt",
            "Die Datei wurde zwar angelegt, lässt sich aber nicht auslesen – "
            "sie ist vermutlich unvollständig und nicht abspielbar.\n\n"
            "Das passiert, wenn FFmpeg die Aufnahme nicht sauber abschließen "
            "konnte (die Datei bekommt dann keinen gültigen Abschluss-Block)."
            f"{log_hint}",
        )

    def _warn_possible_truncation(self, elapsed_seconds: float, duration: float, log_path: str | None):
        self._set_status(
            f"⚠ Datei evtl. unvollständig: {duration:.0f}s statt {elapsed_seconds:.0f}s",
            COLOR_WARNING,
        )
        log_hint = (
            f"\n\nDetails wurden gespeichert in:\n{os.path.basename(log_path)}"
            if log_path else ""
        )
        messagebox.showwarning(
            "Aufnahme möglicherweise unvollständig",
            f"Die Aufnahme lief {elapsed_seconds:.0f} s, die gespeicherte Datei "
            f"enthält aber nur {duration:.0f} s.\n\n"
            "Das deutet auf einen Aussetzer der Audioaufnahme während der "
            "Aufnahme hin (z. B. ein kurzzeitiger Mikrofon-Puffer-Überlauf), "
            "durch den Video und Audio vorzeitig beendet wurden.\n\n"
            "Falls das öfter passiert: anderes Mikrofon/Audiogerät probieren "
            "oder testweise ganz ohne Audiospur aufnehmen."
            f"{log_hint}",
        )

    def _warn_track_too_short(self, capture_seconds: float, duration: float,
                              warnings: list, truncated: bool, log_path: str | None):
        """
        EIN Dialog für vorzeitig endende Spuren - ist zusätzlich der Container
        verdächtig kurz, steht das in derselben Meldung (kein zweiter Dialog).
        """
        self._set_status("⚠ Eine Spur der Aufnahme endet vorzeitig", COLOR_WARNING)
        log_hint = (
            f"\n\nDetails wurden gespeichert in:\n{os.path.basename(log_path)}"
            if log_path else ""
        )
        text = "\n".join(f"• {w}" for w in warnings)
        if truncated:
            text += (f"\n• Auch die Datei selbst ist deutlich kürzer: {duration:.0f} s "
                     f"statt {capture_seconds:.0f} s.")
        messagebox.showwarning(
            "Aufnahme möglicherweise unvollständig",
            "Die Aufnahme wurde gespeichert, aber nicht alle Spuren reichen bis "
            "zum Ende:\n\n" + text + "\n\n"
            "Das deutet auf einen Aussetzer der Ton- oder Bildaufnahme hin "
            "(z. B. ein kurzzeitiger Puffer-Überlauf des Audiogeräts)."
            f"{log_hint}",
        )

    def _on_recording_error(self, message: str):
        # Das Protokoll schreibt _on_recording_stopped, das unmittelbar
        # nach diesem Callback ohnehin immer laeuft (auch im Fehlerfall) -
        # hier also bewusst KEIN eigenes Log, sonst wuerde es gleich
        # darauf ueberschrieben.
        short = message.split("\n")[0][:200]
        self._set_status(short, COLOR_DANGER)
        messagebox.showerror(
            "Aufnahmefehler",
            message[:600]
            + "\n\nEin Protokoll mit dem vollständigen FFmpeg-Aufruf und "
              "seiner Ausgabe liegt neben der Aufnahmedatei "
              "(…_aufnahme-log.txt).",
        )

    def _wait_for_recorder_shutdown(self, rec=None):
        """
        Wartet auf das Ende von RecorderThread, OHNE dabei die komplette
        Tk-Ereignisschleife zu blockieren wie ein einzelnes langes join()
        es taete.

        RecorderThread._graceful_stop() wartet, solange FFmpeg noch
        erkennbar arbeitet (Encoder leeren, MP4 per +faststart umschreiben -
        bei grossen Dateien auch mal deutlich laenger als 10 s), und beendet
        nur einen wirklich haengenden Prozess hart (siehe
        RecorderThread._wait_while_finalizing). Ein reines
        `self.recorder.join(timeout=...)` wuerde in dieser Zeit die
        Ereignisschleife komplett anhalten - unter Windows fuehrt das
        typischerweise dazu, dass das Fenster im Titel "(Keine Rückmeldung)"
        anzeigt, obwohl im Hintergrund alles wie vorgesehen laeuft. Deshalb
        hier stattdessen in kleinen Schritten warten und zwischendurch
        self.update() aufrufen, WAEHREND eine Statuszeile anzeigt, dass
        bewusst noch (kurz) gewartet wird.

        Arbeitet mit einer LOKALEN Recorder-Referenz: ein waehrend des
        pumpenden Wartens ausgefuehrter Callback darf self.recorder auf
        None setzen, ohne dass hier ein AttributeError entsteht.
        """
        if rec is None:
            rec = self.recorder
        if rec is None:
            return
        self._set_status("Aufnahme wird finalisiert – bitte warten ...", COLOR_ACCENT)
        try:
            self.update()
        except Exception:
            pass

        # Der Thread entscheidet selbst, wann FFmpeg haengt - hier nur eine
        # Sicherung oberhalb seiner eigenen Obergrenze.
        deadline = time.time() + FINALIZE_MAX_SECONDS + 15
        while rec.is_alive() and time.time() < deadline:
            rec.join(timeout=0.2)
            try:
                self.update()
            except Exception:
                # Fenster wurde zwischenzeitlich zerstoert - nichts mehr zu tun.
                break

        if rec.is_alive():
            # Letzte Instanz: sollte selbst dann nichts geklappt haben
            # (haengender Thread), FFmpeg hart beenden statt die App ewig
            # offenzuhalten oder als Waisenprozess weiterlaufen zu lassen.
            log_stderr("Aufnahme nach Ablauf der Finalisierungsfrist hart beendet.")
            rec.force_kill()
            rec.join(timeout=3)

    # ==================================================================
    # SCHLIESSEN
    # ==================================================================
    def _on_close(self):
        """
        Schließen des Hauptfensters.

        Läuft eine Aufnahme (lebender RecorderThread - auch in der
        Startphase, bevor FFmpeg steht), entscheidet der Nutzer:
          Ja        -> sauber stoppen und speichern, dann schließen
          Nein      -> FFmpeg sofort beenden, Datei löschen, schließen
          Abbrechen -> nichts ändern, Aufnahme läuft weiter
        Der Zustand "schließt" (self._closing) wird erst nach Ja/Nein gesetzt.
        """
        if self._closing or self._close_dialog_open:
            return  # Rückfrage offen oder Schließen läuft schon: No-op

        rec = self.recorder
        if recording_running(rec):
            self._close_dialog_open = True
            try:
                answer = messagebox.askyesnocancel(
                    "Aufnahme läuft",
                    "Es läuft noch eine Aufnahme. Aufnahme speichern?",
                )
            finally:
                self._close_dialog_open = False

            choice = close_choice(answer)
            if choice == CLOSE_CANCEL:
                return  # Aufnahme läuft unverändert weiter

            if choice == CLOSE_SAVE:
                self._begin_closing("Aufnahme wird gespeichert …")
                try:
                    rec.stop()
                    # Bestehendes Verhalten: aktivitätsbasierte Finalisierung
                    # bis FINALIZE_MAX_SECONDS + 15 s, danach force_kill.
                    self._wait_for_recorder_shutdown(rec)
                    log_path = self._write_closing_log(rec)
                    self._sync_before_close(rec, log_path)
                    self._wait_for_saves()
                finally:
                    self._finish_close(wait_recorder=False)
                return

            # Nein: verwerfen - keine Finalisierungswartezeit, kein Dialog.
            self._begin_closing("Aufnahme wird verworfen …")
            try:
                self._discard_recording(rec)
                self._wait_for_saves()
            finally:
                self._finish_close(wait_recorder=False)
            return

        if self._syncfix_active() or self._shift_active():
            # Nicht abbrechen: ohne den Abgleich bliebe der Ton versetzt und
            # der Marker im Video. Das Fenster schließt danach von selbst.
            self._begin_closing("Video wird noch fertiggestellt …")
            try:
                self._wait_for_saves()
            finally:
                self._finish_close(wait_recorder=True)
            return

        # Keine laufende Aufnahme: ohne Rückfrage schließen.
        self._begin_closing("Wird beendet …")
        self._finish_close(wait_recorder=True)

    def _sync_before_close(self, rec, log_path):
        """Schließen mit "Ja": auch diese Aufnahme noch synchronisieren (bzw. mischen)."""
        if not rec.success or getattr(self, "_active_audio_only", False):
            return
        if getattr(self, "_separate_tracks", False) or (
                getattr(self, "_marker_plan", None) and getattr(self, "_marker_end_s", None)):
            self._run_syncfix(rec.output_path, log_path, lambda *_: None)

    def _wait_for_saves(self):
        """Vor dem Schließen: Abgleich der Aufnahme und Speichern im Sync-Werkzeug abwarten."""
        if self._syncfix_active():
            self._wait_for_save(
                self._syncfix_thread, "Aufnahme wird noch fertiggestellt",
                "Ton und Bild werden angeglichen",
                "Trotzdem sofort schließen (Ton bleibt versetzt)")
        if self._shift_active():
            self._wait_for_save(
                self._shift_thread, "Video wird noch gespeichert",
                "Die angeglichene Datei wird geschrieben",
                "Trotzdem sofort schließen (Speichern abbrechen)")

    def _wait_for_save(self, thread, title: str, what: str, skip_text: str):
        """
        Pumpend warten, bis thread fertig ist oder der Nutzer "Sofort
        schließen" wählt (dann bricht _finish_close ihn ab; die
        Originaldatei bleibt unverändert).
        """
        skip = []
        bar = text = None
        overlay = getattr(self, "_close_overlay", None)
        if overlay is not None:
            try:
                overlay.title("Bitte warten")
                w, h = 460, 230
                x = (overlay.winfo_screenwidth() - w) // 2
                overlay.geometry(f"{w}x{h}+{x}+{overlay.winfo_screenheight() // 3}")
                for child in overlay.winfo_children():
                    child.destroy()
                ctk.CTkLabel(
                    overlay, text=title,
                    font=("Segoe UI", 18, "bold"), text_color=COLOR_TEXT_PRIMARY,
                ).pack(pady=(22, 4))
                text = ctk.CTkLabel(
                    overlay, font=("Segoe UI", 12), text_color=COLOR_TEXT_MUTED,
                    text=f"{what}.\n"
                         "Das Programm schließt danach von selbst.")
                text.pack()
                bar = ctk.CTkProgressBar(overlay, height=12, corner_radius=RADIUS_SM,
                                         fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT)
                bar.set(0)
                bar.pack(fill="x", padx=28, pady=(16, 16))
                ctk.CTkButton(
                    overlay, text=skip_text, height=32,
                    corner_radius=RADIUS_SM, fg_color=COLOR_BG_INPUT, hover_color=COLOR_BG_HOVER,
                    font=("Segoe UI", 12), command=lambda: skip.append(True),
                ).pack()
            except Exception:
                bar = None
        while thread.is_alive() and not skip:
            thread.join(timeout=0.05)
            if bar is not None:
                try:
                    done = thread.progress()
                    bar.set(done)
                    text.configure(text=f"{what}: {done * 100:.0f} %\n"
                                        "Das Programm schließt danach von selbst.")
                except Exception:
                    bar = None
            self._pump_events()

    def _begin_closing(self, overlay_text: str):
        """
        Zustand "schließt" setzen: ab hier keine Dialoge, keine neuen Threads,
        keine neuen after-Schleifen. Laufende after-Jobs werden abbestellt,
        das MiniPanel reagiert nicht mehr auf Pause/Leertaste, und ein modales
        Sperr-Overlay (grab_set) fängt alle Klicks und Tasten ab, solange
        gepumpt gewartet wird.
        """
        self._closing = True

        for job in (self._timer_job, self._meter_poll_job, self._region_job):
            if job:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
        self._timer_job = None
        self._meter_poll_job = None
        self._region_job = None

        panel = self.mini_panel
        if panel is not None:
            try:
                panel.unbind("<space>")
            except Exception:
                pass
            panel.on_pause = None

        self._show_close_overlay(overlay_text)

    def _show_close_overlay(self, text: str):
        """Modales Sperr-Overlay; Fehler (z. B. Fenster nicht sichtbar) werden geschluckt."""
        try:
            overlay = ctk.CTkToplevel(self)
            overlay.title(APP_NAME)
            overlay.geometry("380x110")
            overlay.resizable(False, False)
            overlay.protocol("WM_DELETE_WINDOW", lambda: None)
            try:
                overlay.attributes("-topmost", True)
            except Exception:
                pass
            ctk.CTkLabel(
                overlay, text=text, font=("Segoe UI", 14),
                text_color=COLOR_TEXT_PRIMARY,
            ).pack(expand=True, fill="both", padx=20, pady=20)
            self._close_overlay = overlay
            overlay.update()
            overlay.grab_set()
        except Exception:
            pass

    def _discard_recording(self, rec):
        """
        Nein-Pfad: Reihenfolge ist wichtig (auch in der Startphase):
        1) stop() setzt das Abbruch-Flag unter dem Worker-Lock - danach
           startet der Thread keinen FFmpeg-Prozess mehr;
        2) force_kill() beendet einen bereits gestarteten Prozess sofort;
        3) in der Startphase (noch kein FFmpeg-Prozess, z. B. ddagrab-
           Prüfung) wird kurz auf das Ende der Vorprüfung gewartet, damit
           deren Kindprozess nicht verwaist (SRP1-IR-02);
        4) die unfertige Ausgabedatei wird gelöscht.
        """
        path = getattr(rec, "output_path", "") or ""
        rec.stop()
        rec.force_kill()
        wait_for_recorder_startup(rec, pump=self._pump_events)
        remove_partial_output(path)
        log_stderr(f"Aufnahme beim Schließen verworfen: {path or '(ohne Datei)'}")

    def _write_closing_log(self, rec):
        """Aufnahmeprotokoll nach dem Ja-Pfad (der normale Stopp-Callback entfällt)."""
        try:
            self._capture_lost_at = getattr(rec, "capture_lost_at", None)
            return self._write_recording_log(
                rec.output_path, list(rec._stderr_buffer), list(rec.command),
                rec.get_capture_seconds(), bool(rec.success),
            )
        except Exception:
            pass

    def _pump_events(self):
        try:
            self.update()
        except Exception:
            pass

    def _finish_close(self, wait_recorder: bool = True):
        """
        Gemeinsamer Abschluss aller Schließwege: ggf. lebenden Recorder
        sauber stoppen, Einstellungen sichern, Vorschau freigeben,
        Optimierung/Leistungstest/Diagnose abbrechen (zusammen höchstens
        10 s, danach hart) und das Fenster IMMER zerstören.
        """
        try:
            rec = self.recorder
            if wait_recorder and recording_running(rec):
                # Schließweg ohne Rückfrage, aber mit lebendem RecorderThread
                rec.stop()
                self._wait_for_recorder_shutdown(rec)

            self._save_settings()
            try:
                self._pause_meters()
            except Exception:
                pass

            # Kein Datenverlust-Risiko wie bei einer laufenden Aufnahme (die
            # Originaldatei bleibt unangetastet) - deshalb ohne Rückfrage
            # abbrechen; die unfertige Ausgabedatei räumt OptimizeThread
            # selbst auf.
            wait_for_workers(
                [self.benchmark_thread, self._optimize_thread, self._diagnosis_thread,
                 getattr(self, "_calib_thread", None),
                 getattr(self, "_marker_thread", None),
                 getattr(self, "_syncfix_thread", None),
                 getattr(self, "_shift_thread", None)],
                pump=self._pump_events,
            )
        finally:
            try:
                self.destroy()
            except Exception:
                pass
