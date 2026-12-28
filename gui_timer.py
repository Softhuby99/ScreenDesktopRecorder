"""
gui_timer.py
============
Oberfläche des Aufnahme-Timers (Logik: auto_stop.py): Einstellzeile für
Assistent und Experten-Ansicht sowie der abbrechbare Countdown.
"""

import customtkinter as ctk

import auto_stop
from config import (
    COLOR_ACCENT, COLOR_BG_CARD, COLOR_BG_HOVER, COLOR_BG_INPUT, COLOR_DANGER,
    COLOR_DANGER_HOVER, COLOR_TEXT_MUTED, COLOR_TEXT_PRIMARY, RADIUS_SM,
)


class TimerControls(ctk.CTkFrame):
    """
    Schalter und - nur bei eingeschaltetem Timer - Dauer und Aktion.
    Beide Ansichten teilen sich die Variablen des Hauptfensters.
    """

    def __init__(self, master, app, on_change=None):
        super().__init__(master, fg_color="transparent")
        self.app, self._on_change = app, on_change
        ctk.CTkSwitch(
            self, text="Timer: Aufnahme automatisch beenden", variable=app.timer_on_var,
            font=("Segoe UI", 12), progress_color=COLOR_ACCENT, text_color=COLOR_TEXT_PRIMARY,
        ).pack(anchor="w")
        self._row = ctk.CTkFrame(self, fg_color="transparent")
        for var, unit in ((app.timer_h_var, "Std."), (app.timer_m_var, "Min.")):
            ctk.CTkEntry(self._row, textvariable=var, width=44, height=32, justify="center",
                         corner_radius=RADIUS_SM, fg_color=COLOR_BG_INPUT, border_width=0,
                         font=("Segoe UI", 13)).pack(side="left")
            ctk.CTkLabel(self._row, text=unit, font=("Segoe UI", 12),
                         text_color=COLOR_TEXT_MUTED).pack(side="left", padx=(4, 10))
        ctk.CTkOptionMenu(
            self._row, values=list(auto_stop.ACTION_LABELS.values()),
            variable=app.timer_action_var, height=32, corner_radius=RADIUS_SM,
            fg_color=COLOR_BG_INPUT, button_color=COLOR_BG_INPUT,
            button_hover_color=COLOR_BG_HOVER, font=("Segoe UI", 12),
        ).pack(side="left", fill="x", expand=True)
        self._trace = app.timer_on_var.trace_add("write", self._sync)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._sync()

    def _sync(self, *_args):
        if self.app.timer_on_var.get():
            self._row.pack(fill="x", pady=(8, 0))
        else:
            self._row.pack_forget()
        if self._on_change:
            self._on_change()

    def _on_destroy(self, _event=None):
        # Die Variable überlebt die Seite des Assistenten - Beobachter abmelden.
        trace, self._trace = self._trace, None
        if trace:
            try:
                self.app.timer_on_var.trace_remove("write", trace)
            except Exception:
                pass


class CountdownDialog(ctk.CTkToplevel):
    """"PC wird in 60 s heruntergefahren" - Abbrechen oder sofort ausführen."""

    def __init__(self, master, action: str, on_done, seconds: int = auto_stop.COUNTDOWN_SECONDS):
        super().__init__(master, fg_color=COLOR_BG_CARD)
        self._on_done, self._left, self._job = on_done, seconds, None
        shutdown = action == auto_stop.ACTION_SHUTDOWN
        self._text = ("Der PC wird in {} Sekunden heruntergefahren." if shutdown
                      else "Der PC geht in {} Sekunden in den Ruhemodus.")
        self.title("Timer abgelaufen")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        x = (self.winfo_screenwidth() - 440) // 2
        self.geometry(f"440x190+{x}+{self.winfo_screenheight() // 3}")
        ctk.CTkLabel(self, text="Die Aufnahme ist gespeichert", font=("Segoe UI", 17, "bold"),
                     text_color=COLOR_TEXT_PRIMARY).pack(pady=(24, 6))
        self._label = ctk.CTkLabel(self, text="", font=("Segoe UI", 13),
                                   text_color=COLOR_TEXT_PRIMARY)
        self._label.pack()
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(24, 0))
        ctk.CTkButton(row, text="Abbrechen", height=42, corner_radius=RADIUS_SM,
                      fg_color=COLOR_ACCENT, font=("Segoe UI", 14, "bold"),
                      command=lambda: self._finish(False),
                      ).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(row, text="Jetzt herunterfahren" if shutdown else "Jetzt Ruhemodus",
                      height=42, corner_radius=RADIUS_SM, fg_color=COLOR_DANGER,
                      hover_color=COLOR_DANGER_HOVER, font=("Segoe UI", 12),
                      command=lambda: self._finish(True)).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", lambda: self._finish(False))
        self.bind("<Escape>", lambda _e: self._finish(False))
        self._tick()

    def _tick(self):
        if self._left <= 0:
            self._finish(True)
            return
        self._label.configure(text=self._text.format(self._left))
        self._left -= 1
        self._job = self.after(1000, self._tick)

    def _finish(self, execute: bool):
        done, self._on_done = self._on_done, None
        if done is None:
            return
        if self._job:
            self.after_cancel(self._job)
        self.destroy()
        done(execute)
