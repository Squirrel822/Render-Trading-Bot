"""A tiny inline SVG for the dashboard's "Show Image" button.

Draws the closing prices the AI looked at as a line, the consolidation box the indicator found as a
shaded rectangle, and the stop / target as dashed lines. No image files and no libraries needed.
"""


def _fmt(v):
    return f"{v:,.4f}" if abs(v) < 1 else f"{v:,.2f}"


def svg(closes, hi=None, lo=None, length=0, sl=None, tp=None):
    n = len(closes)
    if n < 2:
        return ""
    W, H, L, R, T, B = 560, 210, 58, 12, 12, 26
    cmin, cmax = min(closes), max(closes)
    rng = (cmax - cmin) or 1.0

    def near(v):                     # ignore a stop/target so far away it would flatten the line
        return v is not None and cmin - rng <= v <= cmax + rng
    sl = sl if near(sl) else None
    tp = tp if near(tp) else None
    try:
        span = int(float(length or 0))
    except (TypeError, ValueError):
        span = 0
    box = hi is not None and lo is not None and span > 0

    vals = list(closes) + [v for v in (sl, tp) if v is not None] + ([hi, lo] if box else [])
    ymin, ymax = min(vals), max(vals)
    pad = (ymax - ymin) * 0.06 or 1.0
    ymin, ymax = ymin - pad, ymax + pad

    def X(i):
        return L + (W - L - R) * i / (n - 1)

    def Y(v):
        return T + (H - T - B) * (ymax - v) / (ymax - ymin)

    txt = 'style="fill:var(--mute);font-size:11px"'
    o = [f'<svg viewBox="0 0 {W} {H}" style="width:100%;max-width:{W}px;height:auto" role="img" '
         f'aria-label="Price line with the consolidation box">']
    for v in (ymin + pad, (ymin + ymax) / 2, ymax - pad):
        o.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" style="stroke:var(--line)"/>'
                 f'<text x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" {txt}>{_fmt(v)}</text>')
    if box:
        x0, x1 = X(max(n - 1 - span, 0)), X(n - 1)
        y0, y1 = Y(max(hi, lo)), Y(min(hi, lo))
        o.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{max(x1 - x0, 2):.1f}" height="{max(y1 - y0, 2):.1f}" rx="3" '
                 f'style="fill:var(--amber);fill-opacity:.2;stroke:var(--amber);stroke-dasharray:4 3"/>'
                 f'<text x="{x0 + 4:.1f}" y="{y0 + 12:.1f}" style="fill:var(--amber);font-size:10px">consolidation</text>')
    for v, cls, name in ((tp, "gain", "target"), (sl, "loss", "stop")):
        if v is not None:
            o.append(f'<line x1="{X(n * 0.55):.1f}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" '
                     f'style="stroke:var(--{cls});stroke-dasharray:5 4"/>'
                     f'<text x="{W - R}" y="{Y(v) - 4:.1f}" text-anchor="end" style="fill:var(--{cls});font-size:10px">{name}</text>')
    pts = " ".join(f"{X(i):.1f},{Y(c):.1f}" for i, c in enumerate(closes))
    o.append(f'<polyline fill="none" points="{pts}" style="stroke:var(--text);stroke-width:1.6"/>'
             f'<circle cx="{X(n - 1):.1f}" cy="{Y(closes[-1]):.1f}" r="4" style="fill:var(--amber)"/>')
    o.append(f'<text x="{L}" y="{H - 8}" {txt}>{n} bars ago</text>'
             f'<text x="{W - R}" y="{H - 8}" text-anchor="end" {txt}>signal bar</text>')
    o.append("</svg>")
    note = "Line = closing prices the AI saw." + (" Shaded box = the consolidation the indicator found." if box
                                                   else " The indicator found no consolidation box.")
    return "".join(o) + f'<div class="aiinfo" style="margin:4px 0 0">{note}</div>'
