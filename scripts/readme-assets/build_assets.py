#!/usr/bin/env python3
"""Generate the README artwork (docs/assets/readme/*.svg), light and dark.

    python scripts/readme-assets/build_assets.py --font-dir /path/to/node_modules [--out DIR]

See docs/assets/readme/SOURCES.md. Needs fonttools, uharfbuzz and brotli only for the native-script names
(nativetext.py); everything else is plain string building. Not run in CI.
"""
import argparse
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nativetext  # noqa: E402
from nativetext import text_path  # noqa: E402
from svgkit import (  # noqa: E402
    THEMES, box, esc, flow, frame, lit, pill, rect, text, tw, MONO, SANS,
)

_ap = argparse.ArgumentParser(description="Generate the README artwork.")
_ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs", "assets", "readme"),
                 help="output directory (default: docs/assets/readme)")
_ap.add_argument("--font-dir", default=os.environ.get("FONT_DIR"),
                 help="a node_modules directory holding @fontsource-variable/anek-bangla and @fontsource/noto-sans-chakma "
                      "(or set FONT_DIR); needed for the native-script names")
_args = _ap.parse_args()
OUT = _args.out
nativetext.configure(_args.font_dir)


def native(T, s, kind, size, x, y, anchor="start", weight=700, fill=None):
    d, _ = text_path(s, kind, size, x, y, weight, anchor)
    return f'<path d="{d}" style="fill:{fill or T["ink"]}"/>'


def write(name, theme, svg):
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"{name}-{theme}.svg")
    with open(path, "w", encoding="utf-8") as f:
        f.write(svg)
    print("wrote", os.path.relpath(path), len(svg) // 1024, "KB")


# --------------------------------------------------------------------------------------------- hero
def hero(T):
    w, h = 960, 360
    rnd = random.Random(7)
    cols, rows = 7, 5
    x0, y0, cw, ch = 486, 52, 66, 52
    V = [[(x0 + c * cw + (rnd.uniform(-9, 9) if 0 < c < cols else 0),
           y0 + r * ch + (rnd.uniform(-8, 8) if 0 < r < rows else 0)) for c in range(cols + 1)] for r in range(rows + 1)]
    cells = []
    # (col,row): state, delay
    states = {
        (0, 0): ("done", 0.0), (1, 0): ("done", 0.7), (2, 1): ("done", 1.4), (0, 2): ("done", 2.1),
        (3, 0): ("done", 2.8), (4, 2): ("done", 3.5), (5, 1): ("done", 4.2), (1, 3): ("done", 4.9),
        (6, 3): ("done", 5.6), (3, 4): ("done", 6.3), (5, 4): ("done", 7.0), (2, 3): ("work", 0.0),
        (4, 0): ("work", 1.1), (6, 1): ("review", 0.0), (0, 4): ("done", 7.7), (1, 1): ("done", 8.4),
    }
    for r in range(rows):
        for c in range(cols):
            p = [V[r][c], V[r][c + 1], V[r + 1][c + 1], V[r + 1][c]]
            pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in p)
            cells.append((c, r, pts, p))
    body = []
    for c, r, pts, p in cells:
        st = states.get((c, r))
        body.append(f'<polygon points="{pts}" fill="{T["panel"]}" fill-opacity="{0.55 if T["name"]=="light" else 0.25}" stroke="{T["line"]}" stroke-opacity=".6" stroke-width="1.2"/>')
        if st:
            kind, delay = st
            cx = sum(px for px, _ in p) / 4
            cy = sum(py for _, py in p) / 4
            if kind == "done":
                body.append(f'<polygon points="{pts}" fill="{T["contour"]}" fill-opacity=".55" class="hl fx" style="animation:fillin 14s linear {delay}s infinite"/>')
            elif kind == "work":
                body.append(f'<polygon points="{pts}" fill="{T["ochre"]}" fill-opacity=".85" class="hl fx" style="animation:breathe 2.6s ease-in-out {delay}s infinite;opacity:.5"/>')
            else:
                body.append(f'<polygon points="{pts}" fill="{T["verm"]}" fill-opacity=".8" class="hl fx" style="animation:breathe 3.2s ease-in-out infinite;opacity:.5"/>')
    # static state for reduced motion: a few filled plots always visible
    for key in [(0, 0), (3, 0), (4, 2), (1, 3)]:
        c, r = key
        p = [V[r][c], V[r][c + 1], V[r + 1][c + 1], V[r + 1][c]]
        body.append(f'<polygon points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in p)}" fill="{T["contour"]}" fill-opacity=".35"/>')
    # grid references on the plot field
    for c in range(cols):
        body.append(text(x0 + c * cw + cw / 2, y0 - 12, "ABCDEFG"[c], 11, False, "middle", True, "s2"))
    for r in range(rows):
        body.append(text(x0 - 14, y0 + r * ch + ch / 2 + 4, str(r + 1), 11, False, "middle", True, "s2"))
    # a boundary hairline with an ochre pulse (a survey traverse)
    d = f"M{x0-6},{y0+rows*ch+14} C {x0+120},{y0+rows*ch+4} {x0+250},{y0+rows*ch+26} {x0+cols*cw+10},{y0+rows*ch+12}"
    body.append(flow(T, d, "tv", pulses=1, dur=5, arrow=False, sw=1.4))
    body.append(text(x0, y0 + rows * ch + 38, "plot = one language, one task type, one batch", 12, False, "start", True, "s2"))

    # left: title block
    body.append(text(40, 112, "Shoonya TP", 62, True, extra='letter-spacing="-1.5"'))
    body.append(text(42, 146, "CORE  /  ANNOTATION BACKEND", 14, True, "start", True, "vt", extra='letter-spacing="2.4"'))
    body.append(text(42, 182, "Self-hosted annotation and dataset platform for", 17))
    body.append(text(42, 204, "the languages of Tripura.", 17))
    body.append(native(T, "ককবরক", "bengali", 34, 42, 262))
    body.append(native(T, "𑄌𑄋𑄴𑄟𑄳𑄦", "chakma", 34, 190, 262))
    body.append(native(T, "বিষ্ণুপ্রিয়া", "bengali", 34, 300, 262))
    body.append(text(42, 284, "Kokborok", 12, False, "start", True, "s2"))
    body.append(text(190, 284, "Chakma", 12, False, "start", True, "s2"))
    body.append(text(300, 284, "Bishnupriya", 12, False, "start", True, "s2"))
    body.append(text(42, 322, "Django 3.2  /  DRF  /  Celery  /  PostgreSQL  /  Redis", 13, False, "start", True, "s2"))
    body.append(text(42, 342, "A fork of AI4Bharat Shoonya-Backend  /  MIT", 13, False, "start", True, "s2"))
    return frame(T, w, h, "00", "Cover", "".join(body), chrome=False,
                 title="Shoonya TP Core",
                 desc="Banner: a survey sheet of land plots that fill in as languages of Tripura are annotated, with the names Kokborok, Chakma and Bishnupriya in their own scripts.")


# ------------------------------------------------------------------------------- lifecycle + roles
def lifecycle(T):
    w, h = 960, 660
    b = []
    b.append(text(40, 84, "A  DATA LIFECYCLE", 13, True, "start", True, "s2", 'letter-spacing="2"'))
    stages = [
        ("01", "Dataset", "import", "file upload"),
        ("02", "Project", "creation", "registry type"),
        ("03", "Task", "allocation", "stage locks"),
        ("04", "Annotate", "", "Label Studio"),
        ("05", "Review", "", "optional stage"),
        ("06", "Super-check", "", "optional stage"),
        ("07", "Export", "", "csv tsv json"),
    ]
    pw, gap, y, ph = 108, 20, 104, 124
    xs = [40 + i * (pw + gap) for i in range(7)]
    # connectors first (below plates)
    for i in range(6):
        d = f"M{xs[i]+pw},{y+ph/2} H{xs[i+1]-3}"
        b.append(flow(T, d, f"lc{i}", pulses=1, dur=2.4, begin=i * 0.55, sw=2))
    for i, (num, t1, t2, sub) in enumerate(stages):
        x = xs[i]
        optional = i in (4, 5)
        b.append(rect(x, y, pw, ph, T["panel"], T["line"], 1.6, 4, 'stroke-dasharray="6 4"' if optional else ""))
        b.append(rect(x, y, pw, 26, T["head"], None, 0, 4))
        b.append(rect(x, y + 18, pw, 8, T["head"], None, 0, 0))
        b.append(text(x + 10, y + 18, num, 13, True, "start", True, fill=T["head_ink"]))
        ty = y + 56
        b.append(text(x + pw / 2, ty, t1, 14 if len(t1) > 9 else 16, True, "middle"))
        if t2:
            b.append(text(x + pw / 2, ty + 20, t2, 16, True, "middle"))
        b.append(text(x + pw / 2, y + ph - 14, sub, 11, False, "middle", True, "s2"))
    b.append(lit(T, xs[3], y, pw, ph, 0, 1, 6.0, "litRoll", sw=3))
    # loop back: review -> annotate
    lx1, lx0 = xs[4] + pw / 2, xs[3] + pw / 2
    d = f"M{lx1},{y+ph+2} V{y+ph+34} H{lx0} V{y+ph+4}"
    b.append(flow(T, d, "loop", pulses=1, dur=4.0, verm=True, dashed=True, marching=False))
    b.append(text((lx0 + lx1) / 2, y + ph + 54, "to_be_revised: sent back", 12.5, False, "middle", True, "vt"))
    b.append(text(916, y + ph + 30, "stages are a per-project setting:", 12, False, "end", True, "s2"))
    b.append(text(916, y + ph + 46, "annotation only, review, supercheck", 12, False, "end", True, "s2"))
    # roles
    b.append(text(40, 326, "B  ROLE LADDER  (users.User.role)", 13, True, "start", True, "s2", 'letter-spacing="2"'))
    roles = [
        ("1", ["Annotator"], "works assigned"),
        ("2", ["Reviewer"], "reviews work"),
        ("3", ["Super", "Checker"], "final check"),
        ("4", ["Workspace", "Manager"], "own workspaces"),
        ("5", ["Organization", "Owner"], "one organisation"),
        ("6", ["Admin"], "org-wide role"),
    ]
    sw_, sg = 140, 8
    base = 590
    for i, (n, name, what) in enumerate(roles):
        x = 40 + i * (sw_ + sg)
        hh = 104 + i * 24
        yy = base - hh
        b.append(rect(x, yy, sw_, hh, T["panel"] if i < 3 else T["panel2"], T["line"], 1.6, 3))
        b.append(rect(x, yy, sw_, 8, T["head"], None, 0, 3))
        b.append(text(x + 10, yy + 36, n, 24, True, "start", True, "vt"))
        for k, ln in enumerate(name):
            b.append(text(x + 10, yy + 58 + k * 17, ln, 14, True))
        b.append(text(x + 10, yy + 58 + len(name) * 17 + 4, what, 11, False, "start", True, "s2"))
        b.append(lit(T, x, yy, sw_, hh, i, 6, 10.0, "litStay", sw=3))
    # superuser plate
    b.append(rect(40, 342, 300, 66, "none", T["verm"], 1.6, 4, 'stroke-dasharray="6 4"'))
    b.append(text(56, 366, "superuser (outside the ladder)", 14.5, True, "start", fill=T["vtext"]))
    b.append(text(56, 388, "platform operator; Django flag,", 11.5, False, "start", True, "s2"))
    b.append(text(56, 403, "never derived from a role", 11.5, False, "start", True, "s2"))
    b.append(text(40, 632, "A role is never global: an organisation owner or Admin acts inside their own organisation only (scope.py).", 12.5, False, "start", True, "s2"))
    return frame(T, w, h, "02", "Data lifecycle and roles", "".join(b),
                 title="Data lifecycle and role ladder",
                 desc="Seven stages from dataset import to export, with optional review and super-check stages, and the six user roles from annotator to admin.")


# ------------------------------------------------------------------------------------ languages map
LANGS = [
    # name, sub, col, row, colspan, native
    ("Kokborok", "anchor language", 0, 0, 2, ("ককবরক", "bengali", 30)),
    ("Chakma", "", 2, 0, 1, ("𑄌𑄋𑄴𑄟𑄳𑄦", "chakma", 24)),
    ("Bishnupriya", "", 3, 0, 1, ("বিষ্ণুপ্রিয়া", "bengali", 20)),
    ("Mog", "Marma", 0, 1, 1, None), ("Mizo", "", 1, 1, 1, None), ("Garo", "", 2, 1, 1, None), ("Halam", "", 3, 1, 1, None),
    ("Reang", "", 0, 2, 1, None), ("Jamatia", "", 1, 2, 1, None), ("Noatia", "", 2, 2, 1, None), ("Darlong", "", 3, 2, 1, None),
    ("Kuki", "", 0, 3, 1, None), ("Orang", "", 1, 3, 1, None), ("Uchai", "", 2, 3, 1, None),
]
DIALECTS = [
    ("Khas Bangla", "Agartala", "খাস বাংলা"), ("Sylheti", "", "সিলেটি"), ("Noakhali", "", "নোয়াখালী"),
    ("Chittagonian", "", "চট্টগ্রামী"), ("Cumilla", "", "কুমিল্লা"), ("Mymensingh", "", "ময়মনসিংহ"), ("Dhakaiya", "", "ঢাকাইয়া"),
]


def languages(T):
    w, h = 960, 660
    rnd = random.Random(11)
    b = []
    b.append(text(40, 84, "A  LANGUAGES OF TRIPURA", 13, True, "start", True, "s2", 'letter-spacing="2"'))
    x0, y0, cw, ch = 40, 104, 130, 108
    # shared jittered vertices for a surveyed look
    V = [[(x0 + c * cw + (rnd.uniform(-5, 5) if 0 < c < 4 else 0), y0 + r * ch + (rnd.uniform(-5, 5) if 0 < r < 4 else 0)) for c in range(5)] for r in range(5)]
    for name, sub, c, r, span, nat in LANGS:
        p = [V[r][c], V[r][c + span], V[r + 1][c + span], V[r + 1][c]]
        pts = " ".join(f"{a:.1f},{b_:.1f}" for a, b_ in p)
        fill = T["ochre"] if name == "Kokborok" else T["panel"]
        fo = 0.9 if name == "Kokborok" else (1 if T["name"] == "light" else 0.9)
        b.append(f'<polygon points="{pts}" fill="{fill}" fill-opacity="{fo}" stroke="{T["line"]}" stroke-width="1.5"/>')
        cx = (p[0][0] + p[1][0]) / 2
        top = p[0][1]
        ref = "ABCD"[c] + str(r + 1)
        dark_on_ochre = name == "Kokborok"
        b.append(text(p[0][0] + 8, top + 18, ref, 11, False, "start", True, "" if dark_on_ochre else "s2", extra='style="fill:#0B1F1A"' if dark_on_ochre else ""))
        col = "#0B1F1A" if dark_on_ochre else None
        if nat:
            s, kind, size = nat
            b.append(native(T, s, kind, size, cx, top + 56, "middle", fill=col))
            b.append(text(cx, top + 82, name, 13.5, True, "middle", fill=col))
        else:
            b.append(text(cx, top + 58, name, 15, True, "middle"))
            if sub:
                b.append(text(cx, top + 78, sub, 12, False, "middle", True, "s2"))
        if name == "Kokborok":
            b.append(text(cx, top + 100, "anchor language", 11.5, False, "middle", True, fill="#0B1F1A"))
    # "and more" plate
    p = [V[3][3], V[3][4], V[4][4], V[4][3]]
    pts = " ".join(f"{a:.1f},{b_:.1f}" for a, b_ in p)
    b.append(f'<polygon points="{pts}" fill="none" stroke="{T["line"]}" stroke-width="1.5" stroke-dasharray="6 4"/>')
    b.append(text((p[0][0] + p[1][0]) / 2, p[0][1] + 52, "and more", 14, True, "middle"))
    b.append(text((p[0][0] + p[1][0]) / 2, p[0][1] + 72, "Bengali, Hindi,", 11.5, False, "middle", True, "s2"))
    b.append(text((p[0][0] + p[1][0]) / 2, p[0][1] + 88, "Manipuri, ...", 11.5, False, "middle", True, "s2"))
    # right panel
    rx = 590
    b.append(text(rx, 84, "B  BENGALI AND ITS DIALECTS", 13, True, "start", True, "s2", 'letter-spacing="2"'))
    b.append(rect(rx, 104, 330, 432, T["panel"], T["line"], 1.8, 4))
    b.append(native(T, "বাংলা", "bengali", 30, rx + 16, 148))
    b.append(text(rx + 16, 168, "Bengali: in the language list today", 12, False, "start", True, "s2"))
    t, wd = pill(T, rx + 16, 184, "BEING ADDED  /  open pull request", 12, True, fill="none", stroke=T["verm"], color=T["vtext"], dashed=True, h=26)
    b.append(t)
    sx, sy, sw_, sh = rx + 16, 224, 142, 58
    for i, (nm, sub, nat) in enumerate(DIALECTS):
        c, r = i % 2, i // 2
        x = sx + c * (sw_ + 14)
        y = sy + r * (sh + 10)
        b.append(f'<rect x="{x}" y="{y}" width="{sw_}" height="{sh}" rx="3" fill="{T["panel2"]}" fill-opacity=".6" stroke="{T["verm"]}" stroke-width="1.6" stroke-dasharray="6 4"/>')
        b.append(text(x + 10, y + 22, nm, 14, True))
        b.append(native(T, nat, "bengali", 17, x + 10, y + 46))

    b.append(text(sx + sw_ + 24, sy + 3 * (sh + 10) + 22, "Khas Bangla is the", 11.5, False, "start", True, "s2"))
    b.append(text(sx + sw_ + 24, sy + 3 * (sh + 10) + 38, "Agartala dialect.", 11.5, False, "start", True, "s2"))
    b.append(text(rx + 16, 510, "Seven varieties spoken in Tripura, added as", 11.5, False, "start", True, "s2"))
    b.append(text(rx + 16, 526, "language choices by one open pull request.", 11.5, False, "start", True, "s2"))
    # key
    ky = 584
    b.append(rect(40, ky - 14, 18, 18, T["ochre"], T["line"], 1.4, 2))
    b.append(text(66, ky, "anchor language", 12.5, False, "start", True))
    b.append(rect(236, ky - 14, 18, 18, T["panel"], T["line"], 1.4, 2))
    b.append(text(262, ky, "in LANG_CHOICES (master)", 12.5, False, "start", True))
    b.append(rect(500, ky - 14, 18, 18, "none", T["verm"], 1.6, 2, 'stroke-dasharray="4 3"'))
    b.append(text(526, ky, "being added, not on master yet", 12.5, False, "start", True))
    b.append(text(40, 628, "The MT and speech services Shoonya integrates do not support these languages: annotation is manual by design.", 12, False, "start", True, "s2"))
    return frame(T, w, h, "03", "Languages", "".join(b),
                 title="Languages on the survey sheet",
                 desc="Map of plots: Kokborok as the anchor language, thirteen other Tripura languages, and the seven Bengali dialects of Tripura marked as being added by an open pull request.")


# --------------------------------------------------------------------------------- architecture
def architecture(T):
    w, h = 960, 640
    b = []
    # static frontend build
    b.append(box(T, 236, 72, 158, 60, "Static SPA build", ["frontend repo"], "water", 14.5, 12))
    b.append(flow(T, "M315,134 V214", "sp", pulses=0, arrow=True, marching=False, dashed=True))
    b.append(text(324, 176, "app host", 11.5, False, "start", True, "s2"))
    b.append(box(T, 40, 226, 140, 100, "Browser", ["React SPA", "Label Studio UI"], "panel", 17))
    b.append(box(T, 236, 214, 158, 124, "Caddy 2", ["TLS (auto)", "headers + CSP", "edge guards"], "forest", 18))
    b.append(box(T, 450, 214, 170, 124, "web", ["gunicorn gthread", "3 workers x 4", "Django 3.2 + DRF"], "panel", 18))
    b.append(box(T, 726, 168, 184, 74, "PostgreSQL 11", ["named volume"], "panel", 16))
    b.append(box(T, 726, 262, 184, 74, "Redis 7", ["broker, rate limits"], "panel", 16))
    # request path
    b.append(flow(T, "M182,270 H234", "r1", pulses=1, dur=2.6, begin=0.0))
    b.append(flow(T, "M396,270 H448", "r2", pulses=1, dur=2.6, begin=0.4))
    b.append(text(207, 246, "443", 11.5, False, "middle", True, "s2"))
    b.append(text(422, 246, "api", 11.5, False, "middle", True, "s2"))
    b.append(flow(T, "M622,246 H674 V205 H724", "r3", pulses=1, dur=2.8, begin=0.9))
    b.append(flow(T, "M622,300 H724", "r4", pulses=1, dur=2.4, begin=1.3))
    # celery group
    b.append(f'<rect x="450" y="396" width="460" height="130" rx="6" fill="none" stroke="{T["line"]}" stroke-width="1.5" stroke-dasharray="7 5"/>')
    b.append(text(462, 416, "CELERY  (same image as web)", 11.5, True, "start", True, "s2", 'letter-spacing="1.5"'))
    for i, (t1, s1, s2_) in enumerate([("celery", "queue:", "default"), ("celery-low", "queue:", "functions"), ("celery-beat", "schedule in", "Postgres")]):
        b.append(box(T, 462 + i * 146, 428, 134, 84, t1, [s1, s2_], "panel", 15, 12))
    b.append(flow(T, "M818,338 V394", "r5", pulses=1, dur=2.2, begin=0.2))
    b.append(text(830, 372, "tasks", 11.5, False, "start", True, "s2"))
    b.append(flow(T, "M912,470 H934 V205 H912", "r6", pulses=1, dur=3.4, begin=1.0))
    # email
    b.append(box(T, 450, 560, 210, 52, "SMTP server", ["optional; else logged"], "panel", 14, 11.5, dashed=True))
    b.append(flow(T, "M555,528 V558", "r7", pulses=0, dashed=True, marching=False))
    # backups
    b.append(box(T, 636, 76, 196, 62, "Nightly backup", ["dump > age > bucket"], "panel", 14, 11.5, dashed=True))
    b.append(flow(T, "M818,166 V150 H800 V140", "r8", pulses=1, dur=2.6, begin=0.5, dashed=True, marching=False))
    b.append(box(T, 856, 76, 84, 62, "Bucket", ["off-box"], "water", 13.5, 11.5, dashed=True))
    b.append(flow(T, "M834,107 H854", "r9", pulses=0, dashed=True, marching=False))
    # notes
    b.append(rect(40, 380, 372, 232, T["panel"], T["line"], 1.4, 4))
    b.append(text(56, 406, "READING THE SHEET", 12, True, "start", True, "s2", 'letter-spacing="1.5"'))
    notes = [
        "Ochre dots: requests and jobs in flight.",
        "Dashed: optional or off-box.",
        "Only Caddy publishes ports (80, 443).",
        "Long-running Django containers: non-root,",
        "  cap_drop ALL, no-new-privileges.",
        "One-shot migrate runs as root to prepare",
        "  the static volume, then exits.",
        "Label Studio runs in the browser; the API",
        "  serves each project's label config.",
    ]
    for i, n in enumerate(notes):
        b.append(text(56, 430 + i * 20, n, 12.5, False, "start", True))
    return frame(T, w, h, "04", "System architecture", "".join(b),
                 title="System architecture",
                 desc="Browser to Caddy to gunicorn running Django and DRF, with PostgreSQL, Redis, three Celery services, optional SMTP and encrypted off-box backups. Ochre dots travel along the flow lines.")


# --------------------------------------------------------------------------- request lifecycle
def request_lifecycle(T):
    w, h = 960, 660
    b = []
    steps = [
        ("01", "Edge", "Caddy: TLS, request size cap, admin and docs hidden", None, "404 / 403"),
        ("02", "Authenticate", "PasswordBoundJWTAuthentication: token bound to the password", "users/authentication.py", "401"),
        ("03", "Permission", "default-deny IsAuthenticated; public actions are listed", "shoonya_backend/access.py", "401 / 403"),
        ("04", "Throttle", "per account (600/min) or per route; Redis counters", "shoonya_backend/throttling.py", "429 + Retry-After"),
        ("05", "Scope", "id must be [0-9]+ and inside scoped_objects(), else 404", "shoonya_backend/scope.py", "404"),
        ("06", "Role and object checks", "who may do this action to this object, in this organisation", "scope.require_*, decorators", "403"),
        ("07", "Serializer", "identity and relations read-only; people must be in the org", "*/serializers.py", "400"),
        ("08", "Response", "JSON only, page size <= 200, CSV cells escaped", "pagination.py, csv_safe.py", "200"),
    ]
    top, ph, gap = 74, 56, 8
    rail_x = 56
    b.append(f'<path id="rail" d="M{rail_x},{top-6} V{top+8*(ph+gap)-gap+6}" stroke="{T["line"]}" stroke-width="2" stroke-opacity=".6" marker-end="url(#ah)"/>')
    b.append(f'<path d="M{rail_x},{top-6} V{top+8*(ph+gap)-gap+6}" class="flow"/>')
    b.append(f'<g class="pulse"><circle r="10" fill="{T["ochre"]}" opacity=".3"><animateMotion dur="9s" repeatCount="indefinite" path="M{rail_x},{top-6} V{top+8*(ph+gap)-gap+6}"/></circle><circle r="5" fill="{T["ochre"]}" stroke="{T["ink"] if T["name"]=="light" else "#0A3629"}"><animateMotion dur="9s" repeatCount="indefinite" path="M{rail_x},{top-6} V{top+8*(ph+gap)-gap+6}"/></circle></g>')
    for i, (n, name, what, code, fail) in enumerate(steps):
        y = top + i * (ph + gap)
        x = 88
        wd = 640
        b.append(rect(x, y, wd, ph, T["panel"], T["line"], 1.6, 3))
        b.append(rect(x, y, 6, ph, T["head"], None, 0, 0))
        b.append(text(x + 20, y + 22, n, 13, True, "start", True, "vt"))
        b.append(text(x + 48, y + 22, name, 16, True))
        b.append(text(x + 20, y + 44, what, 12, False, "start", True, "s2"))
        b.append(lit(T, x, y, wd, ph, i, 8, 12.0, "litRoll", rx=3, step=1.1, sw=3))
        # refusal chip
        ok = fail == "200"
        cx = 752
        b.append(f'<path d="M{x+wd},{y+ph/2} H{cx-6}" stroke="{T["line"]}" stroke-width="1.2" stroke-dasharray="3 3" stroke-opacity=".7"/>')
        chip = rect(cx, y + 10, 172, ph - 20, T["panel2"] if ok else "none", T["line"] if ok else T["verm"], 1.5, 3)
        b.append(chip)
        b.append(text(cx + 86, y + ph / 2 + 5, fail, 14, True, "middle", True, "" if ok else "vt"))
        # tiny code reference to the right of nothing: show under title only for wide space
    b.append(text(752, 62, "ANSWER IF IT FAILS HERE", 11, True, "start", True, "s2", 'letter-spacing="1.2"'))
    b.append(text(88, 62, "ORDER OF CHECKS FOR EVERY REQUEST", 11, True, "start", True, "s2", 'letter-spacing="1.2"'))
    b.append(text(40, 630, "Out-of-scope ids answer 404, not 403, so ids of other organisations are never confirmed to exist.", 12.5, False, "start", True, "s2"))
    return frame(T, w, h, "05", "Request lifecycle", "".join(b),
                 title="Request lifecycle",
                 desc="Every API request passes eight checks in order: edge, authentication, permission, throttle, scope, role and object checks, serializer, response. Each refusal has its own status code.")


# --------------------------------------------------------------------------------- security layers
SECURITY_LAYERS = [
        ("1", "Edge", ["TLS + HSTS", "security headers", "CSP (base directives enforced)", "admin, /swagger, /redoc hidden", "100 MB body cap"]),
        ("2", "Network", ["only Caddy publishes ports", "internal compose network", "app containers non-root, cap_drop ALL", "memory and pids limits"]),
        ("3", "Identity", ["JWT bound to password fingerprint", "token ends on password change", "reset token: bound, single use, 2 h", "no hints on login or reset", "approval flag"]),
        ("4", "Throttling", ["per-IP login, reset, sign-up", "per-account global limit", "e-mail change and invite limits", "60 s SQL timeout on web"]),
        ("5", "Authorisation", ["default-deny IsAuthenticated", "ScopedViewSetMixin", "organisation tenancy", "role ceiling: no assigning above own"]),
        ("6", "Input", ["ids normalised to [0-9]+", "read-only identity fields", "search keys whitelisted", "bounded bulk id lists", "label config sanitised"]),
        ("7", "Output", ["CSV formula guard", "slim member records", "JSON only in production"]),
        ("8", "Recovery", ["nightly dump, 14-day local copy", "age-encrypted off-box copy", "size + MD5 verified", "restore test script"]),
    ]


def security(T):
    w, h = 960, 700
    layers = SECURITY_LAYERS
    b = []
    top = 70
    bh = 66
    gap = 5
    for i, (n, name, chips) in enumerate(layers):
        y = top + i * (bh + gap)
        inset = 0
        b.append(rect(40, y, 880, bh, T["panel"] if i % 2 == 0 else T["panel2"], T["line"], 1.5, 3))
        b.append(rect(40, y, 168, bh, T["head"], None, 0, 3))
        b.append(rect(190, y, 18, bh, T["head"], None, 0, 0))
        b.append(text(56, y + 28, n, 22, True, "start", True, fill=T["ochre"] if T["name"] == "light" else "#B23A16"))
        b.append(text(84, y + 28, name, 16, True, fill=T["head_ink"]))
        # chips flow layout
        cx, cy = 222, y + 8
        for c in chips:
            t, wd = pill(T, cx, cy, c, 11.5, True, fill=T["bg"] if T["name"] == "light" else T["deep"], h=22, padx=8)
            if cx + wd > 908:
                cx = 222
                cy += 26
                t, wd = pill(T, cx, cy, c, 11.5, True, fill=T["bg"] if T["name"] == "light" else T["deep"], h=22, padx=8)
            b.append(t)
            cx += wd + 8
        b.append(lit(T, 40, y, 880, bh, i, len(layers), 12.0, "litStay", rx=3, step=0.9))
    b.append(text(40, 668, "Layers are independent: a miss in one is meant to be caught by the next.", 12.5, False, "start", True, "s2"))
    return frame(T, w, h, "06", "Security model", "".join(b),
                 title="Security model: eight layers",
                 desc="Eight layers from the edge to recovery: edge, network, identity, throttling, authorisation, input handling, output handling and backups. They light up in order.")


# ------------------------------------------------------------------------------------- data model
def table(T, x, y, w, title, fields, tone="panel"):
    n = len(fields)
    hh = 30 + n * 19 + 10
    out = [rect(x, y, w, hh, T["panel"], T["line"], 1.6, 3), rect(x, y, w, 28, T["head"], None, 0, 3), rect(x, y + 20, w, 8, T["head"], None, 0, 0)]
    out.append(text(x + 10, y + 19, title, 14.5, True, fill=T["head_ink"]))
    for i, f in enumerate(fields):
        out.append(text(x + 10, y + 48 + i * 19, f, 11.5, False, "start", True, "s2" if False else ""))
    return "".join(out), hh


def data_model(T):
    w, h = 960, 690
    b = []
    cw = 232
    X = [40, 364, 688]
    ents = {
        "org": (X[0], 84, "Organization", ["title", "created_by  -> User"]),
        "ws": (X[1], 84, "Workspace", ["organization  -> Org", "members, managers -> User", "frozen_users -> User"]),
        "proj": (X[2], 84, "Project", ["project_type  (registry)", "project_stage  1 | 2 | 3", "workspace, organization", "annotators, reviewers,", "  superchecker  -> User", "datasets  -> Instance"]),
        "user": (X[0], 260, "User", ["email  (unique)", "role  1 .. 6", "organization  -> Org", "is_approved"]),
        "inst": (X[1], 280, "DatasetInstance", ["dataset_type", "organisation  -> Org", "users  -> User", "public_to_managers"]),
        "task": (X[2], 294, "Task", ["project  -> Project", "input_data  -> item", "task_status", "review_user,", "  super_check_user"]),
        "pred": (X[0], 470, "Prediction", ["task  -> Task", "machine suggestion"]),
        "items": (X[1], 470, "Dataset items", ["SentenceText  TranslationPair", "QuestionAnswer  Summarization", "TextAudit  OCRDocument", "BlockText  Conversation", "SpeechConversation"]),
        "ann": (X[2], 490, "Annotation", ["task  -> Task", "completed_by  -> User", "annotation_status", "annotation_type  1|2|3", "parent_annotation"]),
    }
    pos = {}
    for k, (x, y, t, f) in ents.items():
        wd = cw if k != "items" else cw
        s, hh = table(T, x, y, wd, t, f)
        b.append(s)
        pos[k] = (x, y, wd, hh)

    def mid(k, side):
        x, y, wd, hh = pos[k]
        return {"l": (x, y + hh / 2), "r": (x + wd, y + hh / 2), "t": (x + wd / 2, y), "b": (x + wd / 2, y + hh)}[side]

    def link(k1, s1, k2, s2, pid, l1="1", l2="N", pulses=0, dash=False, via=None):
        (x1, y1), (x2, y2) = mid(k1, s1), mid(k2, s2)
        if via is None:
            if s1 in "lr" and s2 in "lr":
                mx = (x1 + x2) / 2
                d = f"M{x1},{y1} H{mx} V{y2} H{x2}"
            else:
                my = (y1 + y2) / 2
                d = f"M{x1},{y1} V{my} H{x2} V{y2}"
        else:
            d = via
        b.append(flow(T, d, pid, pulses=pulses, dur=3.4, arrow=False, marching=False, dashed=dash, sw=1.6))
        return (x1, y1), (x2, y2)

    b.append(flow(T, "M272,112 H364", "m1", pulses=0, arrow=False, marching=False, sw=1.6))
    b.append(text(278, 106, "1", 12, True, "middle", True))
    b.append(text(356, 106, "N", 12, True, "middle", True))
    b.append(flow(T, "M596,112 H688", "m2", pulses=0, arrow=False, marching=False, sw=1.6))
    b.append(text(602, 106, "1", 12, True, "middle", True))
    b.append(text(680, 106, "N", 12, True, "middle", True))
    link("proj", "b", "task", "t", "m3", pulses=1)
    b.append(text(822, 266, "1", 12, True, "middle", True))
    b.append(text(822, 288, "N", 12, True, "middle", True))
    link("task", "b", "ann", "t", "m4", pulses=1)
    b.append(text(822, 462, "1", 12, True, "middle", True))
    b.append(text(822, 484, "N", 12, True, "middle", True))
    # project <-> dataset instances (N:M)
    b.append(flow(T, "M688,200 H600 V236 H480 V280", "m5", pulses=0, arrow=False, marching=False, sw=1.6))
    b.append(text(584, 196, "N:M", 11.5, True, "end", True))
    link("inst", "b", "items", "t", "m6")
    b.append(text(494, 416, "1", 12, True, "middle", True))
    b.append(text(494, 464, "N", 12, True, "middle", True))
    # task.input_data -> item
    b.append(flow(T, "M688,372 H632 V537 H598", "m7", pulses=0, arrow=False, marching=False, sw=1.6, dashed=True))
    b.append(text(626, 452, "input_data", 11, False, "end", True, "s2"))
    link("user", "t", "org", "b", "m8")
    b.append(text(150, 250, "N", 12, True, "middle", True))
    b.append(text(150, 226, "1", 12, True, "middle", True))
    b.append(text(40, 656, "Every project, dataset instance and workspace belongs to one organisation; people are checked against it on every write.", 12, False, "start", True, "s2"))
    b.append(text(64, 392, "Roles on a project:", 12.5, True, "start", True))
    b.append(text(64, 412, "annotators, reviewers and", 12, False, "start", True, "s2"))
    b.append(text(64, 428, "superchecker are separate", 12, False, "start", True, "s2"))
    b.append(text(64, 444, "member lists on Project.", 12, False, "start", True, "s2"))
    return frame(T, w, h, "07", "Data model", "".join(b),
                 title="Data model",
                 desc="Entities and relations: organisation, workspace, project, dataset instance and items, task, annotation, prediction and user.")


# --------------------------------------------------------------------------------------- deployment
def deployment(T):
    w, h = 960, 660
    b = []
    b.append(text(40, 82, "INTERNET", 12, True, "start", True, "s2", 'letter-spacing="2"'))
    b.append(box(T, 40, 94, 160, 56, "Users", ["https://app.<host>", ], "panel", 15, 11.5))
    b.append(box(T, 236, 94, 190, 56, "Cloud firewall", ["TCP 22, 80, 443 + ICMP"], "panel", 14.5, 11.5))
    b.append(flow(T, "M202,122 H234", "d1", pulses=1, dur=2.0))
    # VM
    b.append(f'<rect x="40" y="176" width="620" height="444" rx="8" fill="{T["panel2"]}" fill-opacity=".55" stroke="{T["line"]}" stroke-width="2"/>')
    b.append(text(644, 200, "ONE VM  /  Ubuntu LTS", 12.5, True, "end", True, "s2", 'letter-spacing="1.2"'))
    b.append(box(T, 56, 216, 188, 52, "ufw", ["default deny; 22, 80, 443"], "panel", 14, 11.5))
    b.append(flow(T, "M330,152 V188 H150 V214", "d2", pulses=1, dur=3.0, begin=0.3))
    b.append(f'<rect x="56" y="288" width="588" height="204" rx="6" fill="none" stroke="{T["line"]}" stroke-width="1.6" stroke-dasharray="7 5"/>')
    b.append(text(636, 308, "DOCKER COMPOSE  (internal network)", 11.5, True, "end", True, "s2", 'letter-spacing="1.2"'))
    b.append(box(T, 70, 322, 110, 62, "caddy", [":80  :443"], "forest", 15, 12))
    b.append(box(T, 200, 322, 110, 62, "web", ["gunicorn"], "panel", 15, 12))
    b.append(box(T, 330, 322, 104, 62, "db", ["Postgres 11"], "panel", 15, 12))
    b.append(box(T, 454, 322, 104, 62, "redis", ["Redis 7"], "panel", 15, 12))
    b.append(box(T, 578, 322, 56, 62, "mig", ["once"], "panel", 13, 11))
    b.append(box(T, 70, 404, 156, 62, "celery", ["queue default"], "panel", 14.5, 11.5))
    b.append(box(T, 240, 404, 168, 62, "celery-low", ["queue functions"], "panel", 14.5, 11.5))
    b.append(box(T, 422, 404, 156, 62, "celery-beat", ["scheduler"], "panel", 14.5, 11.5))
    b.append(flow(T, "M182,353 H198", "d3", pulses=0, marching=False, sw=1.4))
    b.append(flow(T, "M312,353 H328", "d4", pulses=0, marching=False, sw=1.4))
    b.append(flow(T, "M150,268 V320", "d5", pulses=1, dur=2.0, begin=1.0))
    # host services
    b.append(text(56, 520, "HOST (systemd)", 11.5, True, "start", True, "s2", 'letter-spacing="1.2"'))
    host = ["sshd: key only, no root", "fail2ban", "unattended-upgrades", "2 GB swap"]
    cx = 56
    cy = 530
    for t_ in host:
        s, wd = pill(T, cx, cy, t_, 11.5, True, h=24, padx=9)
        b.append(s)
        cx += wd + 8
        if cx > 520:
            cx = 56
            cy += 30
    s, wd = pill(T, 56, 596 - 6, "shoonya-backup.timer: 02:30 UTC", 11.5, True, fill=T["ochre"], stroke=T["line"], color="#0B1F1A", h=24, padx=9)
    b.append(s)
    s, wd2 = pill(T, 56 + wd + 8, 596 - 6, "freshness check: 4x daily", 11.5, True, h=24, padx=9)
    b.append(s)
    # off-box
    b.append(text(700, 200, "OFF-BOX", 12, True, "start", True, "s2", 'letter-spacing="2"'))
    b.append(box(T, 700, 216, 220, 78, "Private bucket", ["age-encrypted dumps", "no public access"], "water", 15, 11.5, dashed=True))
    b.append(box(T, 700, 380, 220, 78, "Owner-held key", ["age private key, kept", "offline, never on server"], "panel", 15, 11.5, dashed=True))
    b.append(box(T, 700, 500, 220, 92, "Admin work", ["SSH tunnel to web", "Django admin is not", "served on public hosts"], "panel", 14.5, 11.5, dashed=True))
    b.append(flow(T, "M520,602 H664 V256 H698", "d6", pulses=1, dur=5.0, begin=0.2, dashed=True, marching=False))
    b.append(text(826, 350, "owner key only", 11.5, False, "start", True, "s2"))
    b.append(text(532, 594, "nightly upload", 11.5, False, "start", True, "s2"))
    b.append(flow(T, "M810,296 V378", "d7", pulses=0, dashed=True, marching=False))
    return frame(T, w, h, "08", "Single-server deployment", "".join(b),
                 title="Single-server deployment",
                 desc="One virtual machine behind a cloud firewall and ufw, running the compose stack with Caddy as the only published service, nightly encrypted backups to a private bucket, and the age private key held off the server.")


# ----------------------------------------------------------------------------------- tests map
TEST_GROUPS = [
    ("Anonymous access", "every URL, no login", ["test_authorization"]),
    ("Foreign ids in the URL", "other organisation, odd id forms", ["test_wave3_route_sweep", "test_wave3_scope", "test_wave4_id_kinds"]),
    ("Foreign ids in bodies", "request bodies and query strings", ["test_wave4_body_sweep", "test_wave3_mass_assignment", "test_wave4_lookups"]),
    ("Roles and tenancy", "no escalation, no peeking", ["test_wave2_tenancy", "test_wave2_privileges", "test_wave2_platform", "test_wave5_member_privacy"]),
    ("Accounts and tokens", "login, reset, e-mail change", ["test_login_and_throttling", "test_password_reset", "test_wave4_email_change", "test_wave4_minor"]),
    ("Rate limits and bounds", "also behind the proxy", ["test_wave3_proxy", "test_wave5_availability"]),
    ("Finished work stays safe", "unassign, delete, members", ["test_wave4_unassign", "test_wave5_downstream", "test_wave5_layers", "test_wave5_members"]),
    ("Content safety", "label config, CSV cells, exports", ["test_wave5_label_config", "test_wave5_minor", "test_export"]),
    ("Legitimate flows still work", "annotate, review, super-check", ["test_wave2_flows"]),
]


def tests_map(T):
    w = 960
    b = []
    b.append(text(40, 84, "WHAT THE SUITES PIN DOWN  (backend/shoonya_backend/tests/)", 13, True, "start", True, "s2", 'letter-spacing="1.5"'))
    y = 100
    for i, (name, sub, mods) in enumerate(TEST_GROUPS):
        # lay the chips out first so the row is tall enough
        placed, cx, cy = [], 350, 0
        for m in mods:
            wd = tw(m, 11.5, True) + 18
            if cx + wd > 908:
                cx, cy = 350, cy + 30
            placed.append((m, cx, cy))
            cx += wd + 8
        bh = max(56, 16 + cy + 30)
        b.append(rect(40, y, 880, bh, T["panel"] if i % 2 == 0 else T["panel2"], T["line"], 1.5, 3))
        b.append(rect(40, y, 6, bh, T["head"], None, 0, 0))
        b.append(text(60, y + 24, name, 15, True))
        b.append(text(60, y + 43, sub, 11.5, False, "start", True, "s2"))
        for m, mx, my in placed:
            t, _ = pill(T, mx, y + 16 + my, m, 11.5, True, fill=T["bg"] if T["name"] == "light" else T["deep"], h=24, padx=9)
            b.append(t)
        b.append(lit(T, 40, y, 880, bh, i, len(TEST_GROUPS), 12.0, "litStay", rx=3, step=0.8))
        y += bh + 8
    b.append(text(40, y + 14, "Run: docker compose -f docker-compose-test.yml run --rm web python manage.py test shoonya_backend --noinput", 12, False, "start", True, "s2"))
    h = y + 62
    return frame(T, w, h, "09", "What the tests pin", "".join(b),
                 title="Test suites grouped by what they protect",
                 desc="Nine groups of test modules: anonymous access, foreign ids in URLs and in bodies, roles and tenancy, accounts and tokens, rate limits, finished work, content safety, and legitimate flows.")


# ----------------------------------------------------------------------------------- narrow variants
def wrap(sx, n):
    import textwrap
    return textwrap.wrap(sx, n, break_long_words=False)


def architecture_narrow(T):
    w = 420
    b = []
    cx, bw = 60, 300
    y = 70
    vflow = []

    def arrow(y0, y1, pid, x=210, n=1):
        b.append(flow(T, f"M{x},{y0} V{y1}", pid, pulses=n, dur=1.8, begin=0.3))

    b.append(box(T, cx, y, bw, 60, "Browser", ["React SPA, Label Studio UI"], "panel", 17, 13)); y += 60
    arrow(y + 2, y + 34, "n1"); y += 36
    b.append(box(T, cx, y, bw, 88, "Caddy 2", ["TLS, headers, CSP", "edge guards", "serves the SPA build"], "forest", 18, 13)); y += 88
    arrow(y + 2, y + 34, "n2"); y += 36
    b.append(box(T, cx, y, bw, 80, "web", ["gunicorn, 3 workers x 4", "Django 3.2 + DRF"], "panel", 18, 13)); y += 80
    b.append(flow(T, f"M150,{y+2} V{y+40}", "n3", pulses=1, dur=2.0, begin=0.5))
    b.append(flow(T, f"M270,{y+2} V{y+40}", "n4", pulses=1, dur=2.0, begin=0.9)); y += 42
    b.append(box(T, 30, y, 180, 70, "PostgreSQL 11", ["named volume"], "panel", 15, 13))
    b.append(box(T, 230, y, 160, 70, "Redis 7", ["broker, limits"], "panel", 15, 13)); y += 70
    b.append(flow(T, f"M310,{y+2} V{y+36}", "n5", pulses=1, dur=1.8, begin=0.2)); y += 38
    b.append(f'<rect x="20" y="{y}" width="380" height="132" rx="6" fill="none" stroke="{T["line"]}" stroke-width="1.5" stroke-dasharray="7 5"/>')
    b.append(text(32, y + 20, "CELERY (same image as web)", 12, True, "start", True, "s2", 'letter-spacing="1"'))
    for i, (t1, s1) in enumerate([("celery", "default"), ("celery-low", "functions"), ("celery-beat", "scheduler")]):
        b.append(box(T, 30 + i * 122, y + 34, 114, 84, t1, ["queue:" if i < 2 else "runs", s1], "panel", 13.5, 12.5))
    y += 132
    b.append(flow(T, f"M80,{y+2} V{y+34}", "n6", pulses=0, dashed=True, marching=False))
    b.append(box(T, 20, y + 36, 170, 56, "SMTP", ["optional"], "panel", 14, 12.5, dashed=True))
    b.append(box(T, 210, y + 36, 190, 56, "Nightly backup", ["dump > age > bucket"], "panel", 14, 12.5, dashed=True))
    y += 92 + 24
    for i, n in enumerate(["Only Caddy publishes ports.", "Dashed: optional or off-box.", "Label Studio runs in the browser."]):
        b.append(text(24, y + i * 20, n, 13, False, "start", True, "s2"))
    y += 60 + 20
    return frame(T, w, y, "04", "Architecture", "".join(b), narrow=True,
                 title="System architecture (narrow)",
                 desc="Browser to Caddy to web (gunicorn, Django, DRF), with PostgreSQL, Redis, two Celery workers and a scheduler, optional SMTP and a nightly encrypted backup.")


def security_narrow(T):
    w = 420
    layers = SECURITY_LAYERS
    b = []
    y = 66
    n = len(layers)
    for i, (num, name, chips) in enumerate(layers):
        lines = []
        for c in chips:
            ws = wrap(c, 42)
            lines.append(ws)
        nl = sum(len(x) for x in lines)
        hh = 34 + nl * 19 + 12
        b.append(rect(20, y, 380, hh, T["panel"] if i % 2 == 0 else T["panel2"], T["line"], 1.5, 3))
        b.append(rect(20, y, 380, 28, T["head"], None, 0, 3))
        b.append(rect(20, y + 20, 380, 8, T["head"], None, 0, 0))
        b.append(text(32, y + 20, num, 16, True, "start", True, fill=T["ochre"] if T["name"] == "light" else "#B23A16"))
        b.append(text(54, y + 20, name, 15, True, fill=T["head_ink"]))
        yy = y + 50
        for ws in lines:
            for k, ln in enumerate(ws):
                b.append(text(32, yy, ("- " if k == 0 else "  ") + ln, 12.5, False, "start", True))
                yy += 19
        b.append(lit(T, 20, y, 380, hh, i, n, 12.0, "litStay", rx=3, step=0.9))
        y += hh + 8
    return frame(T, w, y + 20, "06", "Security model", "".join(b), narrow=True,
                 title="Security model: eight layers (narrow)",
                 desc="Eight layers from the edge to recovery, each with its controls.")


def lifecycle_narrow(T):
    w = 420
    b = []
    stages = [("01", "Dataset import", "file upload into a dataset instance"), ("02", "Project creation", "type from the registry"),
              ("03", "Task allocation", "per-stage locks"), ("04", "Annotate", "Label Studio screens"),
              ("05", "Review", "optional stage"), ("06", "Super-check", "optional stage"), ("07", "Export", "csv, tsv or json")]
    y = 66
    for i, (num, t1, sub) in enumerate(stages):
        optional = i in (4, 5)
        b.append(rect(20, y, 380, 52, T["panel"], T["line"], 1.6, 4, 'stroke-dasharray="6 4"' if optional else ""))
        b.append(rect(20, y, 46, 52, T["head"], None, 0, 4))
        b.append(rect(58, y, 8, 52, T["head"], None, 0, 0))
        b.append(text(43, y + 31, num, 15, True, "middle", True, fill=T["head_ink"]))
        b.append(text(80, y + 23, t1, 16, True))
        b.append(text(80, y + 42, sub, 12.5, False, "start", True, "s2"))
        if i < 6:
            b.append(flow(T, f"M43,{y+54} V{y+66}", f"nl{i}", pulses=0, marching=True, sw=2))
        if i == 3:
            b.append(lit(T, 20, y, 380, 52, 0, 1, 6.0, "litRoll", sw=3))
        y += 66
    b.append(text(24, y + 6, "Review sends work back to the annotator", 12.5, False, "start", True, "vt"))
    b.append(text(24, y + 24, "(to_be_revised). Stages are per project.", 12.5, False, "start", True, "vt"))
    y += 56
    b.append(text(24, y, "ROLES  (users.User.role)", 12.5, True, "start", True, "s2", 'letter-spacing="1.5"'))
    y += 14
    roles = [("1", "Annotator", "works assigned tasks"), ("2", "Reviewer", "reviews annotators"), ("3", "Super Checker", "final check"),
             ("4", "Workspace Manager", "runs own workspaces"), ("5", "Organization Owner", "one organisation"), ("6", "Admin", "org-wide role")]
    for i, (n, name, what) in enumerate(roles):
        wd = 200 + i * 36
        b.append(rect(20, y, wd, 52, T["panel"] if i < 3 else T["panel2"], T["line"], 1.6, 3))
        b.append(text(32, y + 33, n, 22, True, "start", True, "vt"))
        b.append(text(58, y + 23, name, 14.5, True))
        b.append(text(58, y + 42, what, 12, False, "start", True, "s2"))
        b.append(lit(T, 20, y, wd, 52, i, 6, 10.0, "litStay", sw=3))
        y += 60
    b.append(text(24, y + 8, "Superuser: platform operator,", 12.5, False, "start", True, "vt"))
    b.append(text(24, y + 26, "a Django flag outside the ladder.", 12.5, False, "start", True, "vt"))
    y += 52
    return frame(T, w, y, "02", "Lifecycle and roles", "".join(b), narrow=True,
                 title="Data lifecycle and role ladder (narrow)",
                 desc="Seven stages from dataset import to export, and the six user roles from annotator to admin.")


def request_narrow(T):
    w = 420
    b = []
    steps = [
        ("01", "Edge", "Caddy: TLS, size cap, hidden admin and docs", "404 / 403"),
        ("02", "Authenticate", "JWT bound to the password", "401"),
        ("03", "Permission", "default-deny IsAuthenticated", "401 / 403"),
        ("04", "Throttle", "per account or per route, in Redis", "429"),
        ("05", "Scope", "id is [0-9]+ and inside the caller's scope", "404"),
        ("06", "Role and object", "who may do this to this object", "403"),
        ("07", "Serializer", "identity fields read-only", "400"),
        ("08", "Response", "JSON, pages up to 200, safe CSV", "200"),
    ]
    y = 66
    for i, (num, name, what, code) in enumerate(steps):
        ok = code == "200"
        b.append(rect(20, y, 380, 62, T["panel"], T["line"], 1.6, 3))
        b.append(rect(20, y, 6, 62, T["head"], None, 0, 0))
        b.append(text(38, y + 24, num, 13, True, "start", True, "vt"))
        b.append(text(66, y + 24, name, 16, True))
        b.append(rect(310, y + 8, 82, 24, T["panel2"] if ok else "none", T["line"] if ok else T["verm"], 1.4, 3))
        b.append(text(351, y + 25, code, 12.5, True, "middle", True, "" if ok else "vt"))
        b.append(text(38, y + 48, what, 12.5, False, "start", True, "s2"))
        b.append(lit(T, 20, y, 380, 62, i, 8, 12.0, "litRoll", rx=3, step=1.1, sw=3))
        y += 70
    b.append(text(24, y + 8, "Out-of-scope ids answer 404, not 403.", 12.5, False, "start", True, "s2"))
    return frame(T, w, y + 40, "05", "Request lifecycle", "".join(b), narrow=True,
                 title="Request lifecycle (narrow)",
                 desc="Eight checks in order, each with the status code returned if it fails.")


def main():
    wide = [
        ("hero", hero), ("data-lifecycle", lifecycle), ("languages", languages),
        ("architecture", architecture), ("request-lifecycle", request_lifecycle),
        ("security-layers", security), ("data-model", data_model), ("deployment", deployment),
        ("tests-map", tests_map),
        ("architecture-narrow", architecture_narrow), ("security-layers-narrow", security_narrow),
        ("data-lifecycle-narrow", lifecycle_narrow), ("request-lifecycle-narrow", request_narrow),
    ]
    for name, fn in wide:
        for theme, T in THEMES.items():
            write(name, theme, fn(T))


if __name__ == "__main__":
    main()
