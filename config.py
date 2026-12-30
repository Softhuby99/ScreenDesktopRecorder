"""
config.py
=========
Zentrale Konfigurationskonstanten für ScreenRec Pro.
Plattformunabhängig - enthält nur Werte, keine Logik.
"""

# ----------------------------------------------------------------------------
# ANWENDUNGS-METADATEN
# ----------------------------------------------------------------------------
APP_NAME = "ScreenRec Pro"
APP_VERSION = "1.2.0"

# ----------------------------------------------------------------------------
# FARBPALETTE (Windows 11 Fluent / Dark Mode - Anthrazit)
# ----------------------------------------------------------------------------
COLOR_BG_MAIN = "#1B1B1F"      # Fensterhintergrund (Anthrazit)
COLOR_BG_CARD = "#25252B"      # Karten-/Panel-Hintergrund
COLOR_BG_INPUT = "#2F2F37"     # Eingabefelder / Dropdowns
COLOR_BG_HOVER = "#3A3A44"     # Hover-Zustand neutraler Elemente

COLOR_ACCENT = "#0E7AD4"       # Akzentblau
COLOR_ACCENT_HOVER = "#1A8CE8"
COLOR_DANGER = "#D13438"       # Stopp-Button Rot
COLOR_DANGER_HOVER = "#E04A4E"
COLOR_SUCCESS = "#3FA34D"
COLOR_WARNING = "#E8A33D"

COLOR_TEXT_PRIMARY = "#F2F2F5"
COLOR_TEXT_MUTED = "#9A9AA5"

# Einheitliche Rundungen für das Fluent-Design
RADIUS_LG = 12
RADIUS_MD = 8
RADIUS_SM = 6

# ----------------------------------------------------------------------------
# ENCODING-PRESETS
# ----------------------------------------------------------------------------
FPS_OPTIONS = ["24", "30", "60"]
DEFAULT_FPS = "30"

ENCODER_OPTIONS = ["libx264", "libx265", "h264_qsv", "hevc_qsv", "av1_qsv"]
DEFAULT_ENCODER = "libx264"

# Intel Quick Sync (Hardware-Encoder). Diese drei kennen weder '-crf' noch
# das 'ultrafast'/'superfast'-Preset von libx264/libx265 - eigene
# Rate-Control-Logik in ffmpeg_utils.py (build_output_args).
QSV_ENCODERS = ("h264_qsv", "hevc_qsv", "av1_qsv")
QSV_GLOBAL_QUALITY = "23"  # vergleichbare Skala wie CRF (kleiner = bessere Qualität)

PRESET_OPTIONS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"]
DEFAULT_PRESET = "faster"

CRF_X264 = "23"
CRF_X265 = "25"

AUDIO_CODEC = "aac"
AUDIO_BITRATE = "192k"
AUDIO_SAMPLERATE = "48000"
NO_AUDIO_LABEL = "Kein Audio (nur Bild)"

PIXEL_FORMAT = "yuv420p"

# ----------------------------------------------------------------------------
# BENCHMARK-ENTSCHEIDUNGSMATRIX
# ----------------------------------------------------------------------------
BENCHMARK_DURATION = 5          # Sekunden CPU-Messung (Echtzeit-Takt)
BENCHMARK_SAMPLE_INTERVAL = 1.0 # psutil-Messintervall

# Durchsatz-Kontrolle nach der CPU-Messung (siehe benchmark.py):
BENCHMARK_THROUGHPUT_SECONDS = 3   # Dauer je geprüftem Preset
# Der Encoder muss die Bildrate um diesen Faktor übertreffen - Reserve für
# Bildschirm abgreifen, Ton und andere Programme während der Aufnahme.
BENCHMARK_HEADROOM = 1.4
# Reihenfolge, in der bei zu geringem Durchsatz auf schnellere Presets
# ausgewichen wird (langsam/gut -> schnell/gröber).
BENCHMARK_PRESET_LADDER = ["medium", "faster", "veryfast", "ultrafast"]
# 60 FPS nur mit höchstens diesem Preset - sonst lieber 30 FPS in besserer Qualität.
BENCHMARK_MAX_PRESET_60FPS = "faster"

BENCHMARK_TIERS = [
    {
        "max_cpu": 60.0,
        "fps": "60",
        "encoder": "libx264",
        "preset": "medium",
        "title": "Hervorragende Performance!",
        "message": "Hervorragende Performance! 60 FPS aktiviert.",
        "color": COLOR_SUCCESS,
    },
    {
        "max_cpu": 85.0,
        "fps": "30",
        "encoder": "libx264",
        "preset": "faster",
        "title": "Gute Performance",
        "message": "Gute Performance. 30 FPS für flüssige Aufnahmen gewählt.",
        "color": COLOR_ACCENT,
    },
    {
        "max_cpu": 1000.0,  # Auffang-Tier (alles über 85 %)
        "fps": "30",
        "encoder": "libx264",
        "preset": "ultrafast",
        "title": "Eco-Modus aktiviert",
        "message": ("Eco-Modus aktiviert. Optimiert für ältere Hardware, "
                    "um Ruckeln zu verhindern."),
        "color": COLOR_WARNING,
    },
]

# ----------------------------------------------------------------------------
# AUFNAHME-MODI (nur noch für den "Video"-Tab - Bereichsauswahl etc.)
# ----------------------------------------------------------------------------
MODE_FULLSCREEN = "Vollbild"
MODE_REGION = "Bereich wählen"
MODE_OPTIONS = [MODE_FULLSCREEN, MODE_REGION]

# Der reine Audio-Modus ist kein Eintrag im Modus-Dropdown mehr, sondern
# ein eigener Tab ("Audio") in der GUI - siehe gui_main.py.
# Dateiendung dafür (kein Container-/Encoder-Wechsel nötig - AAC in einem
# .m4a-Container ist auf allen drei Plattformen ohne Zusatzsoftware
# abspielbar):
AUDIO_ONLY_EXTENSION = "m4a"

# ----------------------------------------------------------------------------
# MIKROFON-/LAUTSPRECHER-VORSCHAU (Audio-Tab)
# ----------------------------------------------------------------------------
METER_REFRESH_MS = 80        # ~12,5 Hz - fluessig genug, ressourcenschonend

MIC_GAIN_MIN = 0.5
MIC_GAIN_MAX = 3.0
MIC_GAIN_DEFAULT = 1.0
MIC_GAIN_STEPS = 25          # Schrittweite des Sliders

# Manuelle Ton-Verschiebung bei Videoaufnahmen ("Ton-Versatz", in ms).
# Negativ = Ton früher, positiv = Ton später. Für die Eigenverzögerung
# mancher Geräte (v. a. Bluetooth-Headsets), die kein Zeitstempel erfasst.
# Bereich ±1000 ms: Messung 03.11.2026 (dshow, Mikrofon über Lautsprecher) ergab
# ca. +610 bis +660 ms Tonverspätung - mehr als der frühere Bereich ±500 ms.
AUDIO_OFFSET_MIN_MS = -1000
AUDIO_OFFSET_MAX_MS = 1000
AUDIO_OFFSET_STEPS = 200     # -> 10-ms-Schritte

# Systemton (WASAPI-Loopback, siehe loopback.py / plan-systemton.md)
SYSTEM_GAIN_MIN = 0.1
SYSTEM_GAIN_MAX = 2.0
SYSTEM_GAIN_DEFAULT = 1.0
SYSTEM_GAIN_STEPS = 19
# Schlüssel des Systemtons im Versatz-Speicher (neben den Mikrofon-IDs)
# Neuer Name seit der gemeinsamen Uhr (loopback.py): früher gemessene Werte
# glichen den Startversatz aus, den es nicht mehr gibt.
SYSTEM_OFFSET_KEY = "__systemton_uhr__"
