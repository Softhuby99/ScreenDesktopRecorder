"""
tipp_test.py - Referenzmessung Ton/Bild ohne Player und ohne Lautsprecher.

Aufnahme: Texteditor mit großer Schrift, ca. alle 2 s kräftig eine Taste
drücken (10x), Sync-Marker und Rauschfilter aus. Tastenklick (Ton) und
erscheinender Buchstabe (Bild) passieren praktisch gleichzeitig; der
Buchstabe braucht nur die Anzeigeverzögerung des Editors (ca. 20-50 ms,
Word deutlich mehr und schwankend -> Word nicht verwenden).

Aufruf:
  python tipp_test.py AUFNAHME.mp4 --crop B:H:X:Y
    --crop: Ausschnitt mit der Textzeile in Pixeln der Aufnahme
            (ohne Uhr/Statusleiste, die sich ebenfalls ändern)

Ergebnis "Ton - Bild": ca. -20 bis -50 ms = synchron. Deutlich darunter:
Ton zu früh, darüber: Ton zu spät. Ausreißer (falsch zugeordnete Paare,
z. B. Fenster im Bild verschoben) über den Median ignorieren.

Benötigt nur FFmpeg/ffprobe im PATH, kein NumPy.
"""
import argparse
import array
import subprocess


def frame_changes(path, crop, scale=4, pixel_threshold=60):
    w, h, _x, _y = (int(v) for v in crop.split(":"))
    sw, sh = max(2, w // scale), max(2, h // scale)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:v:0",
                          "-vf", f"crop={crop},scale={sw}:{sh},format=gray",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    rate = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                           "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", path],
                          capture_output=True, text=True, check=True).stdout.strip()
    num, den = rate.split("/")
    n = sw * sh
    frames = [raw[i:i + n] for i in range(0, len(raw) - n + 1, n)]
    changes = [0]
    for f0, f1 in zip(frames, frames[1:]):
        changes.append(sum(1 for a, b in zip(f0, f1) if abs(a - b) > pixel_threshold))
    return changes, float(den) / float(num)


def click_envelope(path, rate=8000, block=0.005):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0",
                          "-af", "highpass=f=1500", "-ac", "1", "-ar", str(rate),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    s = array.array("h")
    s.frombytes(raw[:len(raw) - len(raw) % 2])
    k = int(rate * block)
    return [sum(abs(v) for v in s[i:i + k]) / k for i in range(0, len(s) - k + 1, k)], block


def onsets(signal, step, frac, min_gap=0.8):
    ordered = sorted(signal)
    noise = ordered[len(ordered) // 2]
    loud = ordered[int(len(ordered) * 0.995)]
    thr = noise + (loud - noise) * frac
    out, last = [], -1e9
    for i in range(1, len(signal)):
        t = i * step
        if signal[i - 1] < thr <= signal[i] and t - last >= min_gap:
            out.append(t)
            last = t
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("video")
    ap.add_argument("--crop", required=True, help="B:H:X:Y der Textzeile")
    args = ap.parse_args()
    changes, vstep = frame_changes(args.video, args.crop)
    env, astep = click_envelope(args.video)
    pictures = onsets(changes, vstep, 0.3)
    clicks = onsets(env, astep, 0.25)
    diffs = []
    for t in pictures:
        if clicks:
            c = min(clicks, key=lambda z: abs(z - t))
            if abs(c - t) < 0.7:
                diffs.append(round((c - t) * 1000))
    print("Bild ", [round(t, 2) for t in pictures])
    print("Klick", [round(t, 2) for t in clicks])
    print("Ton - Bild (ms):", diffs)
    if diffs:
        ordered = sorted(diffs)
        print("Median:", ordered[len(ordered) // 2], "ms")


if __name__ == "__main__":
    main()
