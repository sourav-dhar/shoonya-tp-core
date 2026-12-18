"""Turn native-script text into SVG path data (shaped with HarfBuzz, outlined with fontTools).

Why: an SVG shown through <img> on GitHub cannot load web fonts, and most viewers have no Chakma font at all.
Outlining the few native-script names in the artwork makes them render identically everywhere.
Fonts (SIL Open Font License 1.1, outlines may be embedded): Anek Bangla (Bengali) and Noto Sans Chakma, taken from the
@fontsource packages (npm install @fontsource-variable/anek-bangla @fontsource/noto-sans-chakma); call configure(path to node_modules).
Needs: pip install fonttools uharfbuzz brotli
"""
import io
import os

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

FONT_DIR = os.environ.get("FONT_DIR")
FONTS = {}


def configure(font_dir=None):
    """Point at a node_modules directory that holds the two @fontsource packages (also: FONT_DIR environment variable)."""
    global FONT_DIR
    FONT_DIR = font_dir or FONT_DIR
    if not FONT_DIR:
        raise SystemExit("Pass --font-dir (or set FONT_DIR) to a node_modules directory containing "
                         "@fontsource-variable/anek-bangla and @fontsource/noto-sans-chakma.")
    FONTS["bengali"] = FONT_DIR + "/@fontsource-variable/anek-bangla/files/anek-bangla-bengali-wght-normal.woff2"
    FONTS["chakma"] = FONT_DIR + "/@fontsource/noto-sans-chakma/files/noto-sans-chakma-chakma-400-normal.woff"


_cache = {}


def _load(kind, weight):
    key = (kind, weight)
    if key in _cache:
        return _cache[key]
    font = TTFont(FONTS[kind])
    if "fvar" in font:
        font = instancer.instantiateVariableFont(font, {"wght": weight})
    buf = io.BytesIO()
    font.flavor = None
    font.save(buf)
    data = buf.getvalue()
    font = TTFont(io.BytesIO(data))
    hbfont = hb.Font(hb.Face(hb.Blob(data)))
    _cache[key] = (font, hbfont, font["head"].unitsPerEm)
    return _cache[key]


def text_path(text, kind, size, x=0.0, y=0.0, weight=700, anchor="start"):
    """Return (path_d, advance_width_px) for `text` at baseline (x, y)."""
    font, hbfont, upem = _load(kind, weight)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(hbfont, buf, {"kern": True, "liga": True})
    glyph_set = font.getGlyphSet()
    order = font.getGlyphOrder()
    scale = size / upem
    total = sum(p.x_advance for p in buf.glyph_positions) * scale
    if anchor == "middle":
        x -= total / 2
    elif anchor == "end":
        x -= total
    pen = SVGPathPen(glyph_set, ntos=lambda v: ("%.2f" % v).rstrip("0").rstrip("."))
    cx = 0.0
    for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
        name = order[info.codepoint]
        gx = x + (cx + pos.x_offset) * scale
        gy = y - pos.y_offset * scale
        glyph_set[name].draw(TransformPen(pen, (scale, 0, 0, -scale, gx, gy)))
        cx += pos.x_advance
    return pen.getCommands(), total


if __name__ == "__main__":
    configure()
    for t, k in (("ককবরক", "bengali"), ("𑄌𑄋𑄴𑄟𑄳𑄦", "chakma"), ("বিষ্ণুপ্রিয়া", "bengali")):
        d, w = text_path(t, k, 40)
        print(t, round(w, 1), len(d))
