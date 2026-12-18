"""Small SVG toolkit shared by build_assets.py: palette, text helpers, boxes, animated flow lines.

Everything is plain SVG + CSS animation + SMIL, so it works inside an <img> on GitHub (no JavaScript, no web fonts,
no external references). Animation is switched off under prefers-reduced-motion.
"""
from xml.sax.saxutils import escape

SANS = 'ui-sans-serif, system-ui, "Segoe UI", Helvetica, Arial, sans-serif'
MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace'

# Palette: frontend-repo DESIGN.md ("Language Atlas") is the source of truth.
BRAND = dict(
    forest="#0F4C3A", deep="#0A3629", contour="#2FA37A", ochre="#E6A532",
    vermilion="#E4572E", water="#BFE3E0", paper="#E9F4F2", ink="#0B1F1A",
)

THEMES = {
    "light": dict(
        name="light", bg="#E9F4F2", panel="#FFFFFF", panel2="#D7ECE8", ink="#0B1F1A", ink2="#3B574F",
        line="#0F4C3A", grid="#0F4C3A", grid_op=0.07, head="#0F4C3A", head_ink="#E9F4F2",
        ochre="#E6A532", verm="#E4572E", vtext="#B23A16", water="#BFE3E0", contour="#2FA37A",
        hl="#0B1F1A", deep="#0A3629",
    ),
    "dark": dict(
        name="dark", bg="#0A3629", panel="#0F4C3A", panel2="#0C4031", ink="#E9F4F2", ink2="#A9CFC6",
        line="#BFE3E0", grid="#BFE3E0", grid_op=0.06, head="#E9F4F2", head_ink="#0A3629",
        ochre="#E6A532", verm="#E4572E", vtext="#FF9C7A", water="#BFE3E0", contour="#2FA37A",
        hl="#E9F4F2", deep="#0A3629",
    ),
}


def esc(s):
    return escape(str(s))


def tw(s, size, mono=False, bold=False):
    """Rough text width in px (good enough to size pills and check fit)."""
    k = 0.62 if mono else (0.58 if bold else 0.54)
    return len(s) * size * k


def css(T):
    return f"""
text{{font-family:{SANS};fill:{T['ink']}}}
.m{{font-family:{MONO}}}
.b{{font-weight:700}}
.s2{{fill:{T['ink2']}}}
.vt{{fill:{T['vtext']}}}
@keyframes march{{to{{stroke-dashoffset:-20}}}}
@keyframes litStay{{0%{{opacity:0}}5%{{opacity:1}}84%{{opacity:1}}95%{{opacity:0}}100%{{opacity:0}}}}
@keyframes litRoll{{0%{{opacity:0}}4%{{opacity:1}}16%{{opacity:1}}26%{{opacity:0}}100%{{opacity:0}}}}
@keyframes breathe{{0%,100%{{opacity:.25}}50%{{opacity:.85}}}}
@keyframes fillin{{0%{{opacity:0}}6%{{opacity:1}}86%{{opacity:1}}95%{{opacity:0}}100%{{opacity:0}}}}
@keyframes sweep{{0%{{transform:translateX(0)}}100%{{transform:translateX(var(--sw,100px))}}}}
.flow{{fill:none;stroke:{T['ochre']};stroke-width:3.2;stroke-linecap:round;stroke-dasharray:1 19;animation:march 1.1s linear infinite}}
.hl{{opacity:0}}
@media (prefers-reduced-motion:reduce){{
  .flow,.hl,.fx,.breathe{{animation:none!important}}
  .pulse{{display:none}}
}}
"""


def frame(T, w, h, sheet, name, body, extra_css="", title="", desc="", defs="", chrome=True, narrow=False):
    """Survey-sheet frame: paper, hairline grid, border, title block, grid references along the edges."""
    cols = "ABCDEFGHIJKL"
    refs = []
    n = 12
    step = (w - 80) / n
    for i in range(n):
        x = 40 + step * (i + 0.5)
        refs.append(f'<text x="{x:.1f}" y="{h-14}" font-size="10" text-anchor="middle" class="m s2" opacity=".55">{cols[i]}</text>')
    rows = int((h - 100) // 60)
    for j in range(rows):
        y = 84 + j * 60
        refs.append(f'<text x="24" y="{y+3}" font-size="10" text-anchor="middle" class="m s2" opacity=".55">{j+1}</text>')
    if narrow:
        head = (f'<text x="20" y="38" font-size="12" class="m b s2" letter-spacing="1.2">SHEET {esc(sheet)} / {esc(name.upper())}</text>'
                f'<path d="M20 48H{w-20}" stroke="{T["line"]}" stroke-opacity=".4"/>')
        refs = []
    else:
        head = None
    head = head or (f'<text x="32" y="40" font-size="12" class="m b s2" letter-spacing="2">SHOONYA TP CORE / BACKEND</text>'
            f'<text x="{w-32}" y="40" font-size="12" text-anchor="end" class="m b s2" letter-spacing="1.5">SHEET {esc(sheet)} / {esc(name.upper())}</text>'
            f'<path d="M32 50H{w-32}" stroke="{T["line"]}" stroke-opacity=".4"/>')
    return f"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-labelledby="ttl dsc">
<title id="ttl">{esc(title)}</title>
<desc id="dsc">{esc(desc)}</desc>
<style>{css(T)}{extra_css}</style>
<defs>
<pattern id="g" width="24" height="24" patternUnits="userSpaceOnUse"><path d="M24 0H0V24" fill="none" stroke="{T['grid']}" stroke-opacity="{T['grid_op']}" stroke-width="1"/></pattern>
<marker id="ah" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{T['line']}"/></marker>
<marker id="ahv" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="{T['verm']}"/></marker>
{defs}
</defs>
<rect width="{w}" height="{h}" fill="{T['bg']}"/>
<rect width="{w}" height="{h}" fill="url(#g)"/>
<rect x="12" y="12" width="{w-24}" height="{h-24}" fill="none" stroke="{T['line']}" stroke-opacity=".45" stroke-width="1"/>
{head if chrome else ""}
{''.join(refs) if chrome else ""}
{body}
</svg>
"""


def rect(x, y, w, h, fill="none", stroke=None, sw=1.5, rx=4, extra=""):
    s = f' stroke="{stroke}" stroke-width="{sw}"' if stroke else ""
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}"{s} {extra}/>'


def text(x, y, s, size=14, bold=False, anchor="start", mono=False, cls="", extra="", fill=None):
    c = ("m " if mono else "") + ("b " if bold else "") + cls
    f = f' style="fill:{fill}"' if fill else ""
    return f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}" class="{c.strip()}"{f} {extra}>{esc(s)}</text>'


def box(T, x, y, w, h, title, subs=(), tone="panel", tsize=16, ssize=12.5, dashed=False, stroke=None, lead=None):
    """Plate with a bold title and mono sub-lines (centered)."""
    fill = {"panel": T["panel"], "forest": T["head"], "water": T["panel2"], "ochre": T["ochre"]}[tone]
    tcol = {"panel": None, "forest": T["head_ink"], "water": None, "ochre": "#0B1F1A"}[tone]
    st = stroke or T["line"]
    da = ' stroke-dasharray="6 4"' if dashed else ""
    out = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4" fill="{fill}" stroke="{st}" stroke-width="1.6"{da}/>']
    n = len(subs)
    block = tsize + (n * (ssize + 5) if n else 0)
    ty = y + (h - block) / 2 + tsize * 0.85
    out.append(text(x + w / 2, ty, title, tsize, True, "middle", fill=tcol))
    for i, s in enumerate(subs):
        col = tcol if tone in ("forest", "ochre") else None
        cls = "m" if col else "m s2"
        f = f' style="fill:{col}"' if col else ""
        out.append(f'<text x="{x + w / 2}" y="{ty + 4 + (i + 1) * (ssize + 5):.1f}" font-size="{ssize}" '
                   f'text-anchor="middle" class="{cls}"{f}>{esc(s)}</text>')
    return "".join(out)


def pill(T, x, y, s, size=12.5, mono=True, fill=None, stroke=None, color=None, h=24, padx=10, dashed=False):
    wd = tw(s, size, mono) + padx * 2
    f = fill or T["panel"]
    st = stroke or T["line"]
    da = ' stroke-dasharray="4 3"' if dashed else ""
    c = f' style="fill:{color}"' if color else ""
    cls = "m" if mono else ""
    return (f'<rect x="{x:.1f}" y="{y}" width="{wd:.1f}" height="{h}" rx="{h/2}" fill="{f}" stroke="{st}" stroke-width="1.2"{da}/>'
            f'<text x="{x+wd/2:.1f}" y="{y+h/2+size*0.36:.1f}" font-size="{size}" text-anchor="middle" class="{cls}"{c}>{esc(s)}</text>'), wd


def flow(T, d, pid, pulses=1, dur=3.2, begin=0.0, color=None, dashed=False, arrow=True, verm=False, marching=True, sw=1.8):
    """Hairline connector with an ochre marching-dot overlay and optional travelling pulses."""
    col = T["verm"] if verm else T["line"]
    mk = "ahv" if verm else "ah"
    da = ' stroke-dasharray="7 5"' if dashed else ""
    ma = f' marker-end="url(#{mk})"' if arrow else ""
    out = [f'<path id="{pid}" d="{d}" fill="none" stroke="{col}" stroke-width="{sw}" stroke-opacity=".8"{da}{ma}/>']
    if marching:
        out.append(f'<path d="{d}" class="flow"/>')
    for i in range(pulses):
        b = begin + i * dur / pulses
        out.append(
            f'<g class="pulse"><circle r="9" fill="{T["ochre"]}" opacity=".28"><animateMotion dur="{dur}s" begin="{b:.2f}s" repeatCount="indefinite"><mpath href="#{pid}" xlink:href="#{pid}"/></animateMotion></circle>'
            f'<circle r="4.6" fill="{T["ochre"]}" stroke="{T["ink"] if T["name"]=="light" else "#0A3629"}" stroke-width="1"><animateMotion dur="{dur}s" begin="{b:.2f}s" repeatCount="indefinite"><mpath href="#{pid}" xlink:href="#{pid}"/></animateMotion></circle></g>'
        )
    return "".join(out)


def lit(T, x, y, w, h, i, n, dur=10.0, kind="litStay", rx=4, step=None, sw=3.2):
    """Ochre highlight overlay that lights in sequence (CSS animation, delayed by index)."""
    step = step if step is not None else dur * 0.8 / max(n, 1)
    return (f'<rect class="hl fx" x="{x-2}" y="{y-2}" width="{w+4}" height="{h+4}" rx="{rx+2}" fill="none" '
            f'stroke="{T["ochre"]}" stroke-width="{sw}" style="animation:{kind} {dur}s linear {i*step:.2f}s infinite"/>')
