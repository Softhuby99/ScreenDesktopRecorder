"""
gui_sync.py
===========
Fenster "Ton und Bild angleichen" (Logik: sync_tool.py): vorhandenes Video
öffnen, Versatz automatisch messen lassen oder die Tonspur von Hand
verschieben, sofort ansehen und als neue Datei speichern.

Rechenarbeit läuft in Threads; sie legen Ergebnisse in eine Warteschlange,
die nur _tick() im GUI-Thread liest.
"""

import io
import os
import queue
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog

import customtkinter as ctk
from PIL import Image, ImageTk

import sync_tool as st
from config import (
    COLOR_ACCENT, COLOR_ACCENT_HOVER, COLOR_BG_CARD, COLOR_BG_HOVER, COLOR_BG_INPUT,
    COLOR_BG_MAIN, COLOR_DANGER, COLOR_SUCCESS, COLOR_TEXT_MUTED, COLOR_TEXT_PRIMARY,
    COLOR_WARNING, RADIUS_MD, RADIUS_SM,
)
from platform_utils import get_subprocess_flags, open_file_manager, open_with_default_app

START_W, START_H = 720, 760     # Fenstergröße beim Öffnen (kleiner, wenn der Bildschirm klein ist)
MIN_W, MIN_H = 640, 500
THUMB_H, WAVE_H = 50, 70
TICK_MS = 33


def clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f"{m:02d}:{s:02d}"


def shift_text(ms: int) -> str:
    if ms == 0:
        return "Ton unverändert"
    return f"Ton {abs(ms)} ms {'früher' if ms > 0 else 'später'}"


class SyncWindow(ctk.CTkToplevel):
    def __init__(self, app):
        super().__init__(app, fg_color=COLOR_BG_MAIN)
        self.app = app
        self.title("Ton und Bild angleichen")
        self.path, self.info, self.scene, self.player = None, None, None, None
        self.shift, self.cut_s = 0, None
        self._thumbs, self._image, self._drag = [], None, None
        self._shown = None              # (Bild, Breite, Höhe), das gerade zu sehen ist
        self._tw = 600                  # Breite der Spuren, folgt der Fenstergröße
        self._resize_job = None
        self._at = 0.0                  # gezeigte Stelle der Szene
        self._results: queue.SimpleQueue = queue.SimpleQueue()
        self._token = 0                 # nur das neueste Laden zählt
        self._job, self._clip = None, None
        self._build()
        scale = self._get_window_scaling()
        self.minsize(MIN_W, MIN_H)
        self.geometry(f"{min(START_W, int(self.winfo_screenwidth() / scale) - 20)}x"
                      f"{max(MIN_H, min(START_H, int((self.winfo_screenheight() - 90) / scale)))}")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<space>", lambda _e: self._toggle_play())
        self.bind("<Left>", lambda _e: self._nudge(10))
        self.bind("<Right>", lambda _e: self._nudge(-10))
        self.bind("<F11>", lambda _e: self._fullscreen())
        self.bind("<Escape>", lambda _e: self._fullscreen(False))
        self._enable(False)
        self._tick()

    # ---- Aufbau --------------------------------------------------------
    def _button(self, master, text, command, width=0, main=False):
        return ctk.CTkButton(
            master, text=text, command=command, height=32, width=width or 60,
            corner_radius=RADIUS_SM, font=("Segoe UI", 12, "bold" if main else "normal"),
            fg_color=COLOR_ACCENT if main else COLOR_BG_INPUT,
            hover_color=COLOR_ACCENT_HOVER if main else COLOR_BG_HOVER)

    def _build(self):
        box = ctk.CTkFrame(self, fg_color="transparent")
        box.pack(padx=16, pady=12, fill="both", expand=True)
        top = ctk.CTkFrame(box, fg_color="transparent")
        top.pack(fill="x")
        self._top = top
        self.open_btn = self._button(top, "Video öffnen …", self.choose, 120, main=True)
        self.open_btn.pack(side="left")
        self.name_label = ctk.CTkLabel(top, text="Noch kein Video gewählt", anchor="w",
                                       font=("Segoe UI", 12), text_color=COLOR_TEXT_MUTED)
        self.name_label.pack(side="left", padx=12, fill="x", expand=True)

        # Alles Übrige sitzt unten fest; die Vorschau bekommt den ganzen Rest und
        # wächst mit dem Fenster (deshalb zuletzt gepackt: sie gibt auch zuerst nach).
        controls = self._controls = ctk.CTkFrame(box, fg_color="transparent")
        controls.pack(side="bottom", fill="x")
        self.screen = tk.Canvas(box, width=200, height=100, bg="black", highlightthickness=0)
        self.screen.pack(fill="both", expand=True, pady=(10, 6))
        self.screen.bind("<Configure>", lambda _e: self._redraw())
        self.screen.bind("<Double-Button-1>", lambda _e: self._fullscreen())
        box = controls

        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x")
        self.play_btn = self._button(row, "▶  Abspielen", self._toggle_play, 110)
        self.play_btn.pack(side="left")
        self.start_btn = self._button(row, "Zum Anfang", lambda: self._go(0.0), 90)
        self.start_btn.pack(side="left", padx=6)
        self.time_label = ctk.CTkLabel(row, text="", width=120, font=("Segoe UI", 11),
                                       text_color=COLOR_TEXT_MUTED)
        self.full_btn = self._button(row, "Vollbild (F11)", self._fullscreen, 110)
        self.full_btn.pack(side="right")
        self.time_label.pack(side="right")
        self.seek = ctk.CTkSlider(row, from_=0, to=1, height=16, progress_color=COLOR_BG_INPUT,
                                  button_color=COLOR_ACCENT, button_hover_color=COLOR_ACCENT_HOVER,
                                  command=lambda v: self.time_label.configure(
                                      text=self._time_text(v)))
        self.seek.set(0)
        self.seek.pack(side="left", fill="x", expand=True, padx=4)
        self.seek.bind("<ButtonRelease-1>", lambda _e: self._go(self.seek.get()))

        card = ctk.CTkFrame(box, fg_color=COLOR_BG_CARD, corner_radius=RADIUS_MD)
        card.pack(fill="x", pady=(10, 0))
        ctk.CTkLabel(card, text="Bild oben, Ton unten. Tonspur mit der Maus ziehen, bis es passt.",
                     font=("Segoe UI", 11), text_color=COLOR_TEXT_MUTED).pack(anchor="w", padx=10,
                                                                             pady=(6, 2))
        self.tracks = tk.Canvas(card, width=200, height=THUMB_H + WAVE_H + 4,
                                bg="#17171b", highlightthickness=0, cursor="sb_h_double_arrow")
        self.tracks.pack(padx=4, fill="x")
        self.tracks.bind("<Configure>", self._tracks_resized)
        self.tracks.bind("<Button-1>", self._drag_start)
        self.tracks.bind("<B1-Motion>", self._drag_move)
        self.tracks.bind("<ButtonRelease-1>", self._drag_end)

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=8)
        self.nudges = []
        for text, ms, side in (("◀◀ 100", 100, "left"), ("◀ 10", 10, "left"),
                               ("100 ▶▶", -100, "right"), ("10 ▶", -10, "right")):
            b = self._button(row, text, lambda ms=ms: self._nudge(ms), 64)
            b.pack(side=side, padx=2)
            self.nudges.append(b)
        self.shift_label = ctk.CTkLabel(row, text="", font=("Segoe UI", 14, "bold"),
                                        text_color=COLOR_TEXT_PRIMARY)
        self.shift_label.pack(expand=True)

        box = self._extras = ctk.CTkFrame(box, fg_color="transparent")
        box.pack(fill="x")
        row = ctk.CTkFrame(box, fg_color="transparent")
        row.pack(fill="x", pady=(10, 0))
        self.auto_btn = self._button(row, "Automatisch messen", self._measure, 150)
        self.auto_btn.pack(side="left")
        self.clip_btn = self._button(row, "Im Videoplayer prüfen", self._make_clip, 160)
        self.clip_btn.pack(side="left", padx=6)
        self.save_btn = self._button(row, "Neue Datei speichern", self._save, 170, main=True)
        self.save_btn.pack(side="right")
        self.cut_var = ctk.BooleanVar(value=True)
        self.cut_box = ctk.CTkCheckBox(box, text="Pieptöne am Anfang abschneiden",
                                       variable=self.cut_var, font=("Segoe UI", 12),
                                       checkbox_width=20, checkbox_height=20,
                                       fg_color=COLOR_ACCENT)
        self.status = ctk.CTkLabel(box, text="Das Original bleibt immer unverändert.",
                                   font=("Segoe UI", 12), text_color=COLOR_TEXT_MUTED,
                                   wraplength=MIN_W - 40, justify="left", anchor="w")
        self.status.pack(fill="x", pady=(8, 0))
        self.bar = ctk.CTkProgressBar(box, height=12, corner_radius=RADIUS_SM,
                                      fg_color=COLOR_BG_INPUT, progress_color=COLOR_ACCENT)
        self._show_shift()

    def _enable(self, on: bool):
        for w in (self.play_btn, self.start_btn, self.seek, self.auto_btn, self.clip_btn,
                  self.save_btn, *self.nudges):
            w.configure(state="normal" if on else "disabled")

    def say(self, text: str, color=COLOR_TEXT_MUTED):
        self.status.configure(text=text, text_color=color)

    def _time_text(self, seconds: float) -> str:
        return f"{clock(seconds)} / {clock((self.info or {}).get('duration') or 0)}"

    # ---- Hintergrundarbeit ---------------------------------------------
    def _work(self, func, done):
        """func() im Thread, done(ergebnis, fehler) im GUI-Thread."""
        def run():
            try:
                result, error = func(), None
            except Exception as exc:
                result, error = None, str(exc) or type(exc).__name__
            self._results.put(lambda: done(result, error))
        threading.Thread(target=run, daemon=True).start()

    def _tick(self):
        try:
            while True:
                self._results.get_nowait()()
        except queue.Empty:
            pass
        if self.player is not None and self.scene is not None:
            self._show_position(self.player.position())
        self._show_saving()
        self._job = self.after(TICK_MS if self.player is not None else 100, self._tick)

    def _saving(self):
        t = getattr(self.app, "_shift_thread", None)
        return t if t is not None and t.is_alive() else None

    def _show_saving(self):
        """Balken, Prozent und Restzeit, solange gespeichert wird."""
        thread = self._saving()
        if thread is None:
            if self.bar.winfo_manager():
                self.bar.pack_forget()
                self.open_btn.configure(state="normal")
            return
        if not self.bar.winfo_manager():
            self.bar.pack(fill="x", pady=(8, 2), before=self.status)
            self.open_btn.configure(state="disabled")
        done, left = thread.progress(), thread.time_left()
        text = f"Video wird gespeichert: {done * 100:.0f} %" + (f", {left}" if left else "")
        if text != self.status.cget("text"):
            self.bar.set(done)
            self.say(text, COLOR_TEXT_PRIMARY)

    # ---- Fenstergröße --------------------------------------------------
    def _fullscreen(self, on: bool | None = None):
        """Vollbild: nur Vorschau, Wiedergabe und Spuren, damit das Bild groß wird."""
        now = bool(self.attributes("-fullscreen"))
        on = not now if on is None else on
        if on != now:
            self.attributes("-fullscreen", on)
            self.full_btn.configure(text="Vollbild beenden" if on else "Vollbild (F11)")
            if on:
                self._top.pack_forget()
                self._extras.pack_forget()
            else:
                self._top.pack(fill="x", before=self._controls)
                self._extras.pack(fill="x")

    def _redraw(self):
        self._shown = None
        if self.scene is not None:
            self._show_position(self.player.position() if self.player is not None else self._at)

    def _tracks_resized(self, event):
        self._tw = max(100, event.width)
        if self._resize_job:
            self.after_cancel(self._resize_job)

        def later():                    # erst zeichnen, wenn das Ziehen kurz ruht
            self._resize_job = None
            if self.scene is not None:
                self._make_thumbs()
                self._draw_wave()
                self._redraw()
        self._resize_job = self.after(120, later)

    def hide(self):
        """Während einer Aufnahme verstecken; das Hauptfenster holt es danach zurück."""
        self._stop()
        self._fullscreen(False)
        self.withdraw()

    # ---- Datei und Ausschnitt ------------------------------------------
    def choose(self):
        path = filedialog.askopenfilename(
            parent=self, title="Video wählen", initialdir=self.app.path_var.get(),
            filetypes=[("Videos", "*.mp4 *.mov *.mkv"), ("Alle Dateien", "*.*")])
        if path:
            self.open(path)

    def open(self, path: str):
        if self._saving():
            return
        self._stop()
        self._enable(False)
        self.path, self.scene, self.cut_s = path, None, None
        self.cut_box.pack_forget()
        self.name_label.configure(text=os.path.basename(path), text_color=COLOR_TEXT_PRIMARY)
        self.say("Video wird geöffnet …")

        def done(info, error):
            if path != self.path:
                return
            if error or not (info["video"] and info["audio"] and info["size"]
                             and info["duration"]):
                self.say(error or "Die Datei braucht eine Bild- und eine Tonspur.", COLOR_DANGER)
                return
            self.info = info
            self.seek.configure(to=max(0.1, info["duration"] - st.SCENE_S))
            self._set_shift(0)
            self._go(0.0, then=self._measure)
        self._work(lambda: st.video_info(path), done)

    def _go(self, start: float, then=None):
        if not self.info or not self.path:
            return
        self._stop()
        start = max(0.0, min(start, self.info["duration"] - st.SCENE_S))
        self._token += 1
        token, path, size = self._token, self.path, self.info["size"]
        self.seek.set(start)
        self.time_label.configure(text=self._time_text(start))

        def done(scene, error):
            if token != self._token:
                return
            if error:
                self.say(error, COLOR_DANGER)
                return
            self.scene = scene
            self._enable(True)
            self._make_thumbs()
            self._draw_wave()
            self._show_position(0.0)
            if then:
                then()
        self._work(lambda: st.load_scene(path, start, size), done)

    # ---- Anzeige -------------------------------------------------------
    def _make_thumbs(self):
        self.tracks.delete("all")
        self._thumbs = []
        w, h = Image.open(io.BytesIO(self.scene.frames[0])).size
        step = max(8, round(w * THUMB_H / h))
        for x in range(0, self._tw, step):
            img = self._photo(self.scene.frame_at(x / self._tw * st.SCENE_S), step, THUMB_H)
            self._thumbs.append(img)
            self.tracks.create_image(x, 0, image=img, anchor="nw")
        self.tracks.create_rectangle(0, THUMB_H, self._tw, THUMB_H + 4, fill="#17171b", width=0)
        self.tracks.create_line(0, 0, 0, 200, fill=COLOR_WARNING, width=2, tags="head")

    def _photo(self, jpeg: bytes, max_w: int, max_h: int):
        """JPEG so groß wie möglich in max_w x max_h einpassen."""
        img = Image.open(io.BytesIO(jpeg))
        k = min(max_w / img.width, max_h / img.height)
        size = max(1, round(img.width * k)), max(1, round(img.height * k))
        img.draft("RGB", size)          # verkleinert schon beim Dekodieren: schont die CPU
        return ImageTk.PhotoImage(img.resize(size, Image.Resampling.BILINEAR), master=self)

    def _draw_wave(self):
        self.tracks.delete("wave")
        if self.scene is None:
            return
        mid = THUMB_H + 4 + WAVE_H / 2
        self.tracks.create_rectangle(0, THUMB_H + 4, self._tw, 300, fill="#17171b", width=0,
                                     tags="wave")
        columns = self._tw // 2
        points = []
        peaks = self.scene.peaks(columns, self.shift)
        for i, p in enumerate(peaks):
            points += [i * 2, mid - max(1, p ** 0.6 * WAVE_H / 2)]
        for i in range(columns - 1, -1, -1):
            points += [i * 2, mid + max(1, peaks[i] ** 0.6 * WAVE_H / 2)]
        self.tracks.create_polygon(points, fill=COLOR_ACCENT, tags="wave")
        self.tracks.tag_raise("head")

    def _show_position(self, pos: float):
        self._at = pos
        frame = self.scene.frame_at(pos)
        w, h = self.screen.winfo_width(), self.screen.winfo_height()
        if frame is not None and w > 1 and self._shown != (frame, w, h):
            self._shown = (frame, w, h)
            self._image = self._photo(frame, w, h)
            self.screen.delete("all")
            self.screen.create_image(w // 2, h // 2, image=self._image)
        x = pos / st.SCENE_S * self._tw
        self.tracks.coords("head", x, 0, x, 200)

    def _show_shift(self):
        self.shift_label.configure(text=shift_text(self.shift))

    # ---- Verschieben ---------------------------------------------------
    def _set_shift(self, ms: float):
        self.shift = int(max(-st.MAX_SHIFT_MS, min(st.MAX_SHIFT_MS, round(ms))))
        if self.player is not None:
            self.player.shift_ms = self.shift
        self._show_shift()
        self._draw_wave()

    def _nudge(self, ms: int):
        if self.scene is not None and not self._saving():
            self._set_shift(self.shift + ms)

    def _drag_start(self, event):
        if self.scene is not None and not self._saving():
            self._drag = (event.x, self.shift)

    def _drag_move(self, event):
        if self._drag:
            x0, shift0 = self._drag          # nach links ziehen = Ton früher
            self._set_shift(shift0 + (x0 - event.x) / self._tw * st.SCENE_S * 1000)

    def _drag_end(self, _event):
        self._drag = None

    # ---- Wiedergabe ----------------------------------------------------
    def _toggle_play(self):
        if self.player is not None:
            self._stop()
        elif self.scene is not None:
            try:
                self.player = st.ScenePlayer(self.scene, self.shift)
                self.play_btn.configure(text="■  Anhalten")
            except Exception as exc:
                self.say(f"Tonausgabe nicht möglich ({exc}). "
                         "„Im Videoplayer prüfen“ geht trotzdem.", COLOR_WARNING)

    def _stop(self):
        player, self.player = self.player, None
        if player is not None:
            player.stop()
            self.play_btn.configure(text="▶  Abspielen")

    # ---- Aktionen ------------------------------------------------------
    def _measure(self):
        path, size = self.path, self.info["size"]
        self.say("Suche Blinken und Pieptöne am Anfang …")
        self.auto_btn.configure(state="disabled")

        def done(res, error):
            if path != self.path:
                return
            self.auto_btn.configure(state="normal")
            if error or not res["ok"]:
                self.say(f"{error or res['reason']}. Bitte den Ton von Hand verschieben.",
                         COLOR_WARNING)
                return
            self._set_shift(res["shift_ms"])
            self.cut_s = res["cut_s"]
            if self.cut_s:
                self.cut_box.pack(anchor="w", pady=(8, 0), before=self.status)
            ms = res["shift_ms"]
            self.say("Gemessen: Ton und Bild passen bereits." if abs(ms) < 20 else
                     f"Gemessen: Der Ton kommt {abs(ms)} ms zu {'spät' if ms > 0 else 'früh'} "
                     "und ist jetzt verschoben. Zum Prüfen abspielen, dann speichern.",
                     COLOR_SUCCESS)
        self._work(lambda: st.measure(path, size), done)

    def _make_clip(self):
        """15 s mit dem eingestellten Versatz im normalen Videoplayer öffnen."""
        self._stop()
        self._remove_clip()
        fd, clip = tempfile.mkstemp(prefix="sync-pruefung-", suffix=".mp4")
        os.close(fd)
        self._clip = clip
        cmd = st.build_clip_command(self.path, clip, self.shift, self.scene.start)
        self.say("Ausschnitt wird erstellt …")
        self.clip_btn.configure(state="disabled")

        def done(proc, error):
            self.clip_btn.configure(state="normal")
            if error or proc.returncode:
                self.say("Der Ausschnitt ließ sich nicht erstellen.", COLOR_DANGER)
                return
            self.say("Der Ausschnitt (15 Sekunden) öffnet sich im Videoplayer.")
            open_with_default_app(clip)
        self._work(lambda: st.subprocess.run(cmd, capture_output=True, timeout=120,
                                             **get_subprocess_flags()), done)

    def _remove_clip(self):
        clip, self._clip = self._clip, None
        if clip:
            try:
                os.remove(clip)
            except OSError:
                pass                    # im Player noch offen

    def _save(self):
        if self._saving():
            return
        self._stop()
        self._enable(False)
        cut = self.cut_s if self.cut_s and self.cut_var.get() else 0.0

        # Der Thread gehört dem Hauptfenster: Speichern läuft weiter, wenn dieses
        # Fenster zugeht oder eine Aufnahme beginnt, und beim Beenden wird gewartet.
        self.app._shift_thread = st.ShiftThread(
            self.path, st.output_name(self.path), self.shift, cut,
            lambda problem, dst: self.app._post_to_gui(self.app.shift_finished, problem, dst))
        self.app._shift_thread.start()

    def saved(self, problem: str, dst: str):
        """Vom Hauptfenster gemeldet: Speichern ist fertig."""
        self.app._shift_thread.join()
        self._show_saving()
        self._enable(self.scene is not None)
        if problem:
            self.say(f"Speichern hat nicht geklappt: {problem}", COLOR_DANGER)
        else:
            self.say(f"✓ Gespeichert: {os.path.basename(dst)}", COLOR_SUCCESS)
            if self.app.recorder is None:       # nicht in eine laufende Aufnahme platzen
                open_file_manager(dst)

    def close(self):
        """Fenster schließen; ein laufendes Speichern läuft im Hintergrund zu Ende."""
        self._stop()
        self._remove_clip()
        self._token += 1
        for job in (self._job, self._resize_job):
            if job:
                self.after_cancel(job)
        if self.app.sync_window is self:
            self.app.sync_window = None
        self.destroy()
