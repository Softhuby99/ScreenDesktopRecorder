"""
gui_guide.py
============
Geführter Assistent: liegt als Fläche über den Experten-Einstellungen des
Hauptfensters und führt mit Bildern Schritt für Schritt zur Aufnahme.

Der Assistent hat KEINE eigene Aufnahme-, Test- oder Kalibrierlogik. Er
bedient dieselben Variablen und Methoden wie die Experten-Ansicht (gui_main);
beide Ansichten zeigen deshalb immer denselben Stand. Den Ablauf selbst
bestimmt guide_logic.py.
"""

import base64
import io

import customtkinter as ctk

import guide_logic as gl
from calibration import stored_offset
from audio_devices import looks_like_system_audio
from config import (
    APP_NAME, COLOR_ACCENT, COLOR_ACCENT_HOVER, COLOR_BG_CARD, COLOR_BG_HOVER, COLOR_BG_INPUT,
    COLOR_BG_MAIN, COLOR_DANGER, COLOR_DANGER_HOVER, COLOR_SUCCESS, COLOR_TEXT_MUTED,
    COLOR_TEXT_PRIMARY, COLOR_WARNING, MODE_FULLSCREEN, MODE_REGION, NO_AUDIO_LABEL,
    RADIUS_LG, RADIUS_MD, RADIUS_SM,
)
from gui_timer import TimerControls
from gui_widgets import LevelMeterBar
from guide_images import IMAGES
from platform_utils import IS_WINDOWS

NO_MIC_TEXT = "Kein Mikrofon"
WRAP = 440


def load_image(name: str):
    """CTkImage oder None (ohne Pillow läuft der Assistent ohne Bilder)."""
    try:
        from PIL import Image
        w, h, data = IMAGES[name]
        return ctk.CTkImage(Image.open(io.BytesIO(base64.b64decode(data))), size=(w, h))
    except Exception:
        return None


class PictureCard(ctk.CTkFrame):
    """Große anklickbare Karte mit Bild, Titel und Erklärung."""

    def __init__(self, master, image, title: str, text: str, command):
        super().__init__(master, fg_color=COLOR_BG_CARD, corner_radius=RADIUS_LG,
                         border_width=2, border_color=COLOR_BG_INPUT, cursor="hand2")
        self._command = command
        ctk.CTkLabel(self, text="", image=image).pack(pady=(18, 6), padx=10)
        ctk.CTkLabel(self, text=title, font=("Segoe UI", 16, "bold"),
                     text_color=COLOR_TEXT_PRIMARY).pack(padx=10)
        ctk.CTkLabel(self, text=text, font=("Segoe UI", 11), text_color=COLOR_TEXT_MUTED,
                     wraplength=190).pack(padx=12, pady=(4, 18))
        for w in (self, *self.winfo_children()):
            w.bind("<Button-1>", lambda _e: self._command())
            w.bind("<Enter>", lambda _e: self.configure(border_color=COLOR_ACCENT))
            w.bind("<Leave>", lambda _e: self.configure(border_color=COLOR_BG_INPUT))


class GuideView(ctk.CTkFrame):
    """:param app: MainWindow"""

    def __init__(self, app):
        super().__init__(app, fg_color=COLOR_BG_MAIN, corner_radius=0)
        self.app = app
        self.flow = gl.initial_flow(app._saved_settings)
        self.audio_only = False
        self._calib_skipped: set = set()
        self._images: dict = {}
        self._busy = False
        self._page_note = None       # Ergebnis-/Fortschrittstext der aktuellen Seite
        self._mic_meter = None
        self.step = gl.plan_steps(self._ctx())[0]
        self._build_frame()
        self.show(self.step)

    # ------------------------------------------------------------------
    # GERÜST
    # ------------------------------------------------------------------
    def _build_frame(self):
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(side="top", fill="x", padx=24, pady=(18, 4))
        ctk.CTkLabel(head, text=APP_NAME, font=("Segoe UI", 20, "bold"),
                     text_color=COLOR_TEXT_PRIMARY).pack(side="left")
        ctk.CTkButton(
            head, text="Experten-Ansicht", width=130, height=28, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_CARD, hover_color=COLOR_BG_HOVER, text_color=COLOR_TEXT_MUTED,
            font=("Segoe UI", 11), command=lambda: self.app._show_view(gl.VIEW_EXPERT),
        ).pack(side="right")

        self.step_label = ctk.CTkLabel(self, text="", font=("Segoe UI", 11),
                                       text_color=COLOR_TEXT_MUTED, anchor="w")
        self.step_label.pack(side="top", fill="x", padx=24)
        self.step_bar = ctk.CTkProgressBar(self, height=6, corner_radius=3,
                                           fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT)
        self.step_bar.pack(side="top", fill="x", padx=24, pady=(2, 6))

        # Unten zuerst reservieren: Knöpfe bleiben auch im kleinen Fenster sichtbar.
        self.status = ctk.CTkLabel(self, text="", font=("Segoe UI", 11),
                                   text_color=COLOR_TEXT_MUTED, wraplength=500)
        self.status.pack(side="bottom", fill="x", padx=24, pady=(0, 10))
        nav = ctk.CTkFrame(self, fg_color="transparent")
        nav.pack(side="bottom", fill="x", padx=24, pady=(6, 4))
        self.back_btn = self._quiet_button(nav, "‹  Zurück", self.go_back, width=100)
        self.next_btn = ctk.CTkButton(
            nav, text="Weiter  ›", height=46, corner_radius=RADIUS_LG,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER, font=("Segoe UI", 15, "bold"))
        self.skip_btn = self._quiet_button(nav, "Überspringen", self.go_next, width=120)

        self.body = ctk.CTkScrollableFrame(
            self, fg_color="transparent", scrollbar_button_color=COLOR_BG_INPUT,
            scrollbar_button_hover_color=COLOR_BG_HOVER)
        self.body.pack(side="top", fill="both", expand=True, padx=8)
        self.body.bind("<Configure>", self._update_scrollbar, add="+")
        self.body._parent_canvas.bind("<Configure>", self._update_scrollbar, add="+")
        self.body._parent_canvas.bind(
            "<Map>", lambda _e: self.after(50, self._update_scrollbar), add="+")

    def _update_scrollbar(self, _event=None):
        """Scrollleiste nur zeigen, wenn der Inhalt nicht hineinpasst."""
        try:
            canvas, bar = self.body._parent_canvas, self.body._scrollbar
            if not canvas.winfo_ismapped():
                # Vor dem Anzeigen entfernt, bliebe sie trotzdem sichtbar
                # (Tk-Eigenheit) - <Map> ruft dann erneut hier auf.
                return
            if self.body.winfo_reqheight() > canvas.winfo_height() + 2:
                bar.grid()
            else:
                bar.grid_remove()
                canvas.yview_moveto(0)
        except Exception:
            pass

    def _quiet_button(self, parent, text, command, width=120):
        return ctk.CTkButton(
            parent, text=text, width=width, height=46, corner_radius=RADIUS_LG,
            fg_color=COLOR_BG_CARD, hover_color=COLOR_BG_HOVER, text_color=COLOR_TEXT_PRIMARY,
            font=("Segoe UI", 12), command=command)

    def _image(self, name):
        if name not in self._images:
            self._images[name] = load_image(name)
        return self._images[name]

    # ------------------------------------------------------------------
    # ABLAUF
    # ------------------------------------------------------------------
    def _ctx(self) -> gl.GuideContext:
        return gl.GuideContext(self.flow, self.audio_only, self._calib_needed())

    def _calib_needed(self) -> bool:
        app = self.app
        ident = app._current_audio_ident()
        return gl.needs_calibration(
            IS_WINDOWS, ident, looks_like_system_audio(app.audio_var.get()),
            stored_offset(app._audio_offsets, ident) is not None, ident in self._calib_skipped)

    def go_next(self):
        if self._busy:
            return
        if self.step == gl.STEP_CALIB:
            # Übersprungen oder misslungen: in dieser Sitzung nicht erneut fragen.
            self._calib_skipped.add(self.app._current_audio_ident())
        if self.step == gl.STEP_SOUND:
            self.app._save_settings()
        self.show(gl.next_step(self.step, self._ctx()))

    def go_back(self):
        if self._busy:
            return
        target = gl.previous_step(self.step, self._ctx())
        if target:
            self.show(target)

    def change_sound(self):
        self.flow = gl.FLOW_SOUND
        self.show(gl.STEP_SOUND)

    def restart_setup(self):
        self.flow = gl.FLOW_SETUP
        self.audio_only = False
        self._calib_skipped.clear()
        self.show(gl.STEP_SOUND)

    def show(self, step: str):
        if step == gl.STEP_KIND and self.flow == gl.FLOW_SETUP:
            # Einrichtung ist hier erledigt - auch wenn die App jetzt geschlossen wird.
            self.flow = gl.FLOW_RECORD
            self.app._saved_settings["guide_setup_done"] = True
            self.app._save_settings()
        elif step == gl.STEP_START and self.flow == gl.FLOW_SOUND:
            self.flow = gl.FLOW_RECORD
        self.step = step
        self._busy = False
        self._page_note = self._mic_meter = None
        for child in self.body.winfo_children():
            child.destroy()
        number, total = gl.progress(step, self._ctx())
        part = "Einrichtung" if self.flow == gl.FLOW_SETUP else "Aufnahme"
        self.step_label.configure(text=f"{part}: Schritt {number} von {total}")
        self.step_bar.set(number / total)
        for btn in (self.back_btn, self.next_btn, self.skip_btn):
            btn.pack_forget()
        getattr(self, f"_page_{step}")()
        self._update_nav_state()
        self.after_idle(self._update_scrollbar)
        self.after(120, self._update_scrollbar)     # erst jetzt steht die Höhe endgültig fest

    def _nav(self, next_text=None, command=None, skip=None, color=COLOR_ACCENT,
             hover=COLOR_ACCENT_HOVER):
        if gl.previous_step(self.step, self._ctx()):
            self.back_btn.pack(side="left", padx=(0, 8))
        if skip:
            self.skip_btn.configure(text=skip)
            self.skip_btn.pack(side="right", padx=(8, 0))
        if next_text:
            self.next_btn.configure(text=next_text, command=command or self.go_next,
                                    fg_color=color, hover_color=hover)
            self.next_btn.pack(side="left", fill="x", expand=True)

    def _update_nav_state(self):
        state = "disabled" if self._busy else "normal"
        for btn in (self.back_btn, self.next_btn, self.skip_btn):
            btn.configure(state=state)

    def _set_busy(self, busy: bool):
        self._busy = busy
        self._update_nav_state()

    # ------------------------------------------------------------------
    # BAUSTEINE
    # ------------------------------------------------------------------
    def _hero(self, image, title, text):
        ctk.CTkLabel(self.body, text="", image=self._image(image)).pack(pady=(12, 6))
        ctk.CTkLabel(self.body, text=title, font=("Segoe UI", 22, "bold"), wraplength=WRAP,
                     text_color=COLOR_TEXT_PRIMARY).pack(padx=16)
        ctk.CTkLabel(self.body, text=text, font=("Segoe UI", 13), wraplength=WRAP,
                     text_color=COLOR_TEXT_MUTED).pack(padx=16, pady=(6, 12))

    def _card(self):
        card = ctk.CTkFrame(self.body, fg_color=COLOR_BG_CARD, corner_radius=RADIUS_LG)
        card.pack(fill="x", padx=16, pady=6)
        return card

    def _text(self, parent, text, color=COLOR_TEXT_MUTED, size=11, bold=False, pady=(0, 12)):
        label = ctk.CTkLabel(parent, text=text, wraplength=WRAP - 30, justify="left", anchor="w",
                             font=("Segoe UI", size, "bold" if bold else "normal"),
                             text_color=color)
        label.pack(fill="x", padx=16, pady=pady)
        return label

    def _numbered(self, parent, lines):
        for i, (text, color) in enumerate(lines, 1):
            row = ctk.CTkFrame(parent, fg_color="transparent")
            row.pack(fill="x", padx=14, pady=(12 if i == 1 else 2, 12 if i == len(lines) else 4))
            ctk.CTkLabel(row, text=str(i), width=26, height=26, corner_radius=13,
                         fg_color=color, text_color="#FFFFFF",
                         font=("Segoe UI", 12, "bold")).pack(side="left", anchor="n")
            ctk.CTkLabel(row, text=text, font=("Segoe UI", 13), text_color=COLOR_TEXT_PRIMARY,
                         wraplength=WRAP - 70, justify="left", anchor="w",
                         ).pack(side="left", padx=(10, 0), fill="x", expand=True)

    def _note(self, text, color=COLOR_TEXT_MUTED):
        if self._page_note is None:
            self._page_note = self._text(self._card(), "", size=13, pady=14)
        self._page_note.configure(text=text, text_color=color)
        self.after_idle(self._update_scrollbar)

    # ------------------------------------------------------------------
    # SEITEN
    # ------------------------------------------------------------------
    def _page_welcome(self):
        self._hero("welcome", "Willkommen!",
                   "Der Assistent richtet das Programm einmal für diesen PC ein "
                   "und führt dich danach zu deiner ersten Aufnahme.")
        self._numbered(self._card(), [
            ("Ton wählen: PC-Ton und auf Wunsch dein Mikrofon", COLOR_ACCENT),
            ("PC testen, damit das Video flüssig läuft", COLOR_ACCENT),
            ("Aufnehmen", COLOR_ACCENT),
        ])
        self._nav("Los geht's  ›")

    def _page_sound(self):
        app = self.app
        self._hero("sound", "Welcher Ton soll ins Video?",
                   "Der PC-Ton wird direkt digital mitgeschnitten, ohne Umweg über "
                   "Lautsprecher und Mikrofon.")
        card = self._card()
        ctk.CTkSwitch(
            card, text="PC-Ton mitschneiden (Systemton)", variable=app.system_audio_var,
            command=app._on_system_audio_toggle, font=("Segoe UI", 14, "bold"),
            progress_color=COLOR_ACCENT, text_color=COLOR_TEXT_PRIMARY,
        ).pack(anchor="w", padx=16, pady=(14, 4))
        self._text(card, "Empfohlen. Alles, was der PC abspielt, z. B. YouTube, Musik oder "
                         "ein Videoanruf.")
        card = self._card()
        self._text(card, "Eigene Stimme (Mikrofon)", COLOR_TEXT_PRIMARY, 14, True, (14, 6))
        # Eigene Variable: der Eintrag "Kein Audio" hieße hier missverständlich.
        label = app.audio_var.get()
        menu_var = ctk.StringVar(value=NO_MIC_TEXT if label == NO_AUDIO_LABEL else label)
        ctk.CTkOptionMenu(
            card, values=[NO_MIC_TEXT] + list(app.audio_map), variable=menu_var, height=36,
            corner_radius=RADIUS_SM, fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12), command=self._on_mic,
        ).pack(fill="x", padx=16, pady=(0, 8))
        if label != NO_AUDIO_LABEL:
            self._mic_meter = LevelMeterBar(card, height=18)
            self._mic_meter.pack(fill="x", padx=16, pady=(0, 8))
            self._text(card, "Sprich kurz: Der Balken muss ausschlagen. Nimm am besten "
                             "Kopfhörer, sonst hört das Mikrofon den PC-Ton als Echo mit.")
        else:
            self._text(card, "Nur nötig, wenn du selbst etwas dazu sagen möchtest.")
        self._nav("Weiter  ›")

    def _on_mic(self, value):
        self.app.audio_var.set(NO_AUDIO_LABEL if value == NO_MIC_TEXT else value)
        self.after_idle(lambda: self.show(gl.STEP_SOUND))

    def _page_bench(self):
        self._hero("bench", "Wie schnell ist dein PC?",
                   "Das Programm macht eine kurze, unsichtbare Testaufnahme und stellt "
                   "danach Bildrate und Qualität passend ein.")
        self._note("Bitte während des Tests nichts anderes starten.")
        self._nav("⚡  Test starten", self._run_bench, skip="Überspringen")

    def _run_bench(self):
        self.app._start_benchmark()
        thread = self.app.benchmark_thread
        if thread is not None and thread.is_alive():
            self._note("Test läuft …", COLOR_ACCENT)
            self._set_busy(True)

    def _page_calib(self):
        self._hero("calib", "Mikrofon mit dem Bild abgleichen",
                   "Jedes Mikrofon hat eine eigene Verzögerung. Sie wird einmal gemessen "
                   "und für dieses Mikrofon gespeichert.")
        self._numbered(self._card(), [
            ("Lautsprecher einschalten, mittlere Lautstärke (kein Kopfhörer)", COLOR_ACCENT),
            ("Etwa eine Minute ruhig sein: Ein Feld blinkt und es piept", COLOR_ACCENT),
            ("Das blinkende Feld nicht verdecken", COLOR_ACCENT),
        ])
        self._nav("🎯  Messung starten", self._run_calib, skip="Überspringen")

    def _run_calib(self):
        self.app._start_calibration(confirm=False)
        if self.app._calibrating():
            self._note("Messung wird vorbereitet …", COLOR_ACCENT)
            self._set_busy(True)

    def _cards(self, *cards):
        row = ctk.CTkFrame(self.body, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=6)
        for i, (image, title, text, command) in enumerate(cards):
            row.grid_columnconfigure(i, weight=1, uniform="karten")
            PictureCard(row, self._image(image), title, text, command).grid(
                row=0, column=i, sticky="nsew", padx=6)

    def _title(self, title, text):
        ctk.CTkLabel(self.body, text=title, font=("Segoe UI", 22, "bold"), wraplength=WRAP,
                     text_color=COLOR_TEXT_PRIMARY).pack(padx=16, pady=(28, 4))
        ctk.CTkLabel(self.body, text=text, font=("Segoe UI", 13), wraplength=WRAP,
                     text_color=COLOR_TEXT_MUTED).pack(padx=16, pady=(0, 16))

    def _page_kind(self):
        self._title("Was möchtest du aufnehmen?", "Klick auf ein Bild.")
        self._cards(
            ("video", "Video", "Bildschirm mit Ton", lambda: self._choose_kind(False)),
            ("audio", "Nur Ton", "Tondatei ohne Bild", lambda: self._choose_kind(True)))
        ctk.CTkButton(
            self.body, text="Einrichtung wiederholen (Ton, PC-Test, Mikrofon)", height=30,
            fg_color="transparent", hover_color=COLOR_BG_HOVER, text_color=COLOR_TEXT_MUTED,
            font=("Segoe UI", 11), corner_radius=RADIUS_MD, command=self.restart_setup,
        ).pack(pady=(18, 0))
        ctk.CTkButton(
            self.body, text="Ton passt nicht zum Bild? Vorhandenes Video angleichen", height=30,
            fg_color="transparent", hover_color=COLOR_BG_HOVER, text_color=COLOR_TEXT_MUTED,
            font=("Segoe UI", 11), corner_radius=RADIUS_MD, command=self.app.open_sync_window,
        ).pack(pady=(4, 0))
        self._nav()

    def _choose_kind(self, audio_only: bool):
        self.audio_only = audio_only
        self.app._select_kind(audio_only)
        self.go_next()

    def _page_area(self):
        self._title("Was soll im Bild sein?", "Klick auf ein Bild.")
        self._cards(
            ("full", "Vollbild", "Alles, was auf dem Bildschirm zu sehen ist",
             lambda: self._choose_area(MODE_FULLSCREEN)),
            ("region", "Bereich", "Du ziehst mit der Maus einen Rahmen auf",
             lambda: self._choose_area(MODE_REGION)))
        self._nav()

    def _choose_area(self, mode: str):
        self.app.mode_var.set(mode)
        self.app._on_mode_change(mode)
        if mode == MODE_FULLSCREEN:
            self.go_next()
        # Bereich: weiter in region_done(), sobald der Rahmen gezogen ist

    def _marker_expected(self) -> bool:
        app = self.app
        return gl.marker_expected(IS_WINDOWS, self.audio_only, app._system_audio_enabled(),
                                  bool(app._current_audio_ident() and app.sync_marker_var.get()))

    def _page_start(self):
        app = self.app
        marker = self._marker_expected()
        self._hero("start" if marker else "startplain", "Alles bereit",
                   "Das Fenster verschwindet, und oben erscheint ein kleines Bedienfeld "
                   "mit Pause und Stopp.")
        lines = [("Auf „Aufnahme starten“ klicken", COLOR_ACCENT)]
        if marker:
            lines += [
                ("Warten: Es piept und blinkt dreimal (einige Sekunden)", COLOR_WARNING),
                ("Erst wenn im Bedienfeld „Jetzt loslegen“ steht: YouTube, Vortrag "
                 "usw. starten", COLOR_SUCCESS)]
        else:
            lines.append(("Sobald im Bedienfeld „Jetzt loslegen“ steht, geht es los",
                          COLOR_SUCCESS))
        self._numbered(self._card(), lines)
        if marker:
            self._text(self.body, "Das Piepen am Anfang wird danach automatisch "
                                  "abgeschnitten.", pady=(0, 4))

        card = self._card()
        picture = "Nur Ton" if self.audio_only else "Video, Vollbild"
        if not self.audio_only and app.mode_var.get() == MODE_REGION and app.region:
            picture = f"Video, Bereich {app.region[2]} × {app.region[3]}"
        if not self.audio_only:
            picture += f", {app.fps_var.get()} FPS"
        self._summary(card, "Aufnahme", picture, None, (12, 2))
        sounds = (["PC-Ton"] if app._system_audio_enabled() else [])
        if app.audio_var.get() != NO_AUDIO_LABEL:
            sounds.append("Mikrofon")
        self._summary(card, "Ton", " + ".join(sounds) or "kein Ton", self.change_sound, 2,
                      COLOR_TEXT_PRIMARY if sounds else COLOR_WARNING)
        self._summary(card, "Speicherort", app.path_var.get(), self._change_folder, (2, 12))
        TimerControls(self._card(), app,
                      on_change=lambda: self.after(50, self._update_scrollbar),
                      ).pack(fill="x", padx=16, pady=12)
        self._nav("●   Aufnahme starten", self._start, color=COLOR_DANGER,
                  hover=COLOR_DANGER_HOVER)

    def _summary(self, parent, name, value, change, pady, color=COLOR_TEXT_PRIMARY):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=pady)
        ctk.CTkLabel(row, text=name, width=90, anchor="w", font=("Segoe UI", 12),
                     text_color=COLOR_TEXT_MUTED).pack(side="left")
        if change:
            ctk.CTkButton(row, text="Ändern", width=70, height=26, corner_radius=RADIUS_SM,
                          fg_color=COLOR_BG_INPUT, hover_color=COLOR_BG_HOVER,
                          font=("Segoe UI", 11), command=change).pack(side="right")
        if len(value) > 38:
            value = "…" + value[-37:]
        ctk.CTkLabel(row, text=value, anchor="w", font=("Segoe UI", 12),
                     text_color=color).pack(side="left", fill="x", expand=True)

    def _change_folder(self):
        self.app._browse_folder()
        self.show(gl.STEP_START)

    def _start(self):
        # Aufnahmeart erneut setzen: in der Experten-Ansicht kann der Tab
        # inzwischen gewechselt worden sein.
        self.app._select_kind(self.audio_only)
        self.app._start_recording()

    # ------------------------------------------------------------------
    # MELDUNGEN VOM HAUPTFENSTER (alle im GUI-Thread)
    # ------------------------------------------------------------------
    def set_status(self, text, color):
        self.status.configure(text=text, text_color=color)

    def set_level(self, rms, peak):
        if self._mic_meter is not None:
            self._mic_meter.set_level(rms, peak)

    def devices_loaded(self):
        if self.step in (gl.STEP_SOUND, gl.STEP_START):
            self.show(self.step)

    def region_done(self, ok: bool):
        if ok and self.step == gl.STEP_AREA:
            self.go_next()

    def work_progress(self, text: str):
        if self._busy:
            self._note(text, COLOR_ACCENT)

    def bench_done(self, text: str, color, ok: bool):
        self._work_done(gl.STEP_BENCH, text, color, ok)

    def calib_done(self, ok: bool, text: str):
        self._work_done(gl.STEP_CALIB, text, COLOR_SUCCESS if ok else COLOR_WARNING, ok)

    def _work_done(self, step, text, color, ok):
        if self.step != step:
            return
        self._set_busy(False)
        self._note(text, color)
        if ok:
            self.skip_btn.pack_forget()
            self.next_btn.configure(text="Weiter  ›", command=self.go_next)
