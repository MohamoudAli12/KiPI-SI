"""The schematic's symbols, drawn as circuit SI tools draw them: a driver and a receiver
as buffer boxes, a transmission line as a strip over its reference plane(s), a coupled
line as two strips, a via as a barrel, R, C and L as their usual symbols (upright over
a ground when they go from the line to GND). Each part's
text (kind, name, parameters) sits beside it as a block of ``Name=value`` lines.

Everything is in the part's own frame (signal left to right) in grid units, and turned
with the part. :func:`shapes` gives the strokes and fills; :func:`label_lines` the text.
"""

from __future__ import annotations

import re
from typing import List, Tuple

from qtpy.QtCore import QPointF, QRectF
from qtpy.QtGui import QPainterPath, QTransform

from kipi_si.schematic import model as M

# Roles a shape is painted with (see the canvas's palette).
LINE, BODY, TX, RX, COPPER, PLANE, GLYPH = ("line", "body", "tx", "rx", "copper", "plane",
                                           "glyph")

Shape = Tuple[QPainterPath, str]


def _path_lines(*segs) -> QPainterPath:
    p = QPainterPath()
    for seg in segs:
        p.moveTo(*seg[0])
        for pt in seg[1:]:
            p.lineTo(*pt)
    return p


def _rect(x, y, w, h) -> QPainterPath:
    p = QPainterPath()
    p.addRect(QRectF(x, y, w, h))
    return p


def _series_symbol(kind: str) -> QPainterPath:
    """A two-pin part's symbol along x, between leads at ±2 (body within ±1)."""
    p = QPainterPath()
    p.moveTo(-2.0, 0)
    if kind == "r":                         # zig-zag resistor
        p.lineTo(-1.0, 0)
        xs = [-0.83, -0.5, -0.17, 0.17, 0.5, 0.83]
        for i, x in enumerate(xs):
            p.lineTo(x, -0.45 if i % 2 == 0 else 0.45)
        p.lineTo(1.0, 0)
        p.lineTo(2.0, 0)
    elif kind == "c":                       # two plates
        p.lineTo(-0.2, 0)
        p.moveTo(-0.2, -0.8)
        p.lineTo(-0.2, 0.8)
        p.moveTo(0.2, -0.8)
        p.lineTo(0.2, 0.8)
        p.moveTo(0.2, 0)
        p.lineTo(2.0, 0)
    else:                                   # inductor: four humps
        p.lineTo(-1.2, 0)
        for i in range(4):
            x0 = -1.2 + i * 0.6
            p.arcTo(QRectF(x0, -0.3, 0.6, 0.6), 180, -180)
        p.lineTo(2.0, 0)
    return p


def body_shapes(part: M.Part, outer: bool) -> List[Shape]:
    """The part's strokes and fills, unturned. ``outer``: a line on an outer copper (a
    microstrip: one reference plane, below), else a stripline (planes both sides)."""
    k = part.kind
    out: List[Shape] = []
    if k in ("tx", "rx"):
        diff = int(part.p("pins")) == 2
        h = 2.0 if diff else 1.5
        sign = 1 if k == "tx" else -1
        bx0, bx1 = (-2.6, 1.6) if k == "tx" else (-1.6, 2.6)
        out.append((_rect(bx0, -h, bx1 - bx0, 2 * h), TX if k == "tx" else RX))
        pins = M.local_pins(k, {"pins": 2 if diff else 1})
        edge = bx1 if k == "tx" else bx0
        out.append((_path_lines(*[[(edge, y), (x, y)] for x, y in pins]), LINE))
        # A buffer triangle pointing the way the signal goes.
        tri = QPainterPath()
        if k == "tx":
            tri.moveTo(-0.4, -1.0)
            tri.lineTo(1.0, 0)
            tri.lineTo(-0.4, 1.0)
        else:
            tri.moveTo(-0.6, -1.0)
            tri.lineTo(0.8, 0)
            tri.lineTo(-0.6, 1.0)
        tri.closeSubpath()
        out.append((tri, BODY))
        if k == "tx":                       # a pulse going in
            out.append((_path_lines([(-2.2, 0.5), (-1.9, 0.5), (-1.9, -0.5), (-1.2, -0.5),
                                     (-1.2, 0.5), (-0.9, 0.5)]), GLYPH))
        else:                               # an eye coming out
            eye = QPainterPath()
            eye.moveTo(1.0, 0)
            eye.cubicTo(1.35, -0.7, 2.0, -0.7, 2.35, 0)
            eye.cubicTo(2.0, 0.7, 1.35, 0.7, 1.0, 0)
            eye.moveTo(1.0, 0)
            eye.cubicTo(1.45, -0.15, 1.9, 0.15, 2.35, 0)
            out.append((eye, GLYPH))
        if diff:                            # a bubble on the inverted output
            ring = QPainterPath()
            ring.addEllipse(QPointF(sign * 1.82, 1.0), 0.2, 0.2)
            out.append((ring, BODY))
    elif k == "tline":
        out.append((_path_lines([(-3, 0), (-2, 0)], [(2, 0), (3, 0)]), LINE))
        out.append((_rect(-2, -0.35, 4, 0.7), COPPER))
        planes = [[(-2.2, 0.95), (2.2, 0.95)]]
        if not outer:
            planes.append([(-2.2, -0.95), (2.2, -0.95)])
        out.append((_path_lines(*planes), PLANE))
    elif k == "cline":
        out.append((_path_lines([(-3, -1), (-2, -1)], [(-3, 1), (-2, 1)],
                                [(2, -1), (3, -1)], [(2, 1), (3, 1)]), LINE))
        out.append((_rect(-2, -1.3, 4, 0.6), COPPER))
        out.append((_rect(-2, 0.7, 4, 0.6), COPPER))
        out.append((_path_lines(*[[(x, -0.55), (x, 0.55)] for x in (-1.2, -0.4, 0.4, 1.2)]),
                    GLYPH))
        planes = [[(-2.2, 1.75), (2.2, 1.75)]]
        if not outer:
            planes.append([(-2.2, -1.75), (2.2, -1.75)])
        out.append((_path_lines(*planes), PLANE))
    elif k == "via":
        out.append((_path_lines([(-2, 0), (-0.55, 0)], [(0.55, 0), (2, 0)]), LINE))
        barrel = QPainterPath()
        barrel.moveTo(-0.55, -0.6)
        barrel.lineTo(-0.55, 0.6)
        barrel.arcTo(QRectF(-0.55, 0.42, 1.1, 0.36), 180, 180)
        barrel.lineTo(0.55, -0.6)
        barrel.arcTo(QRectF(-0.55, -0.78, 1.1, 0.36), 0, 180)
        barrel.closeSubpath()
        out.append((barrel, COPPER))
        cap = QPainterPath()
        cap.addEllipse(QRectF(-0.55, -0.78, 1.1, 0.36))
        out.append((cap, BODY))
        # Its two pads, on the layers it joins.
        out.append((_path_lines([(-0.85, -0.6), (0.85, -0.6)], [(-0.85, 0.6), (0.85, 0.6)]),
                    LINE))
    elif k in M.SERIES:
        out.append((_series_symbol(k), LINE))
    elif k in M.SHUNT:
        # The series symbol stood up, from the pin at the top (0, -2) down to (0, 2), and
        # a ground under it.
        out.append((QTransform().rotate(90).map(_series_symbol(M.element(k))), LINE))
        out.append((_path_lines([(-0.9, 2.0), (0.9, 2.0)], [(-0.55, 2.4), (0.55, 2.4)],
                                [(-0.2, 2.8), (0.2, 2.8)]), LINE))
    return out


def shapes(part: M.Part, outer: bool) -> List[Shape]:
    """The part's strokes and fills, turned as it is placed."""
    t = QTransform().rotate(part.rot % 360)
    return [(t.map(p), role) for p, role in body_shapes(part, outer)]


def pin_texts(part: M.Part) -> List[Tuple[float, float, str]]:
    """Pin names drawn inside a driver's or receiver's box: (x, y, text), turned."""
    if part.kind not in ("tx", "rx") or int(part.p("pins")) != 2:
        return []
    x = 0.95 if part.kind == "tx" else -1.1
    out = []
    for (lx, ly), name in zip(((x, -1.0), (x, 1.0)), ("P", "N")):
        dx, dy = M.rotate(lx, ly, part.rot)
        out.append((dx, dy, name))
    return out


# ------------------------------------------------------------------------ text

UNITS = {"r": "Ω", "c": "F", "l": "H"}


def _value(v: str, unit: str) -> str:
    m = re.fullmatch(r"\s*([0-9.]+)\s*([pnuµmkKMG]?)\s*", str(v))
    if not m:
        return f"{v} {unit}" if unit not in str(v) else str(v)
    num, pre = m.groups()
    pre = "µ" if pre == "u" else pre
    return f"{num} {pre}{unit}"


def title(part: M.Part, sch: M.Schematic) -> str:
    k = part.kind
    if k in ("tx", "rx"):
        return ("Tx_" if k == "tx" else "Rx_") + \
            ("Diff" if int(part.p("pins")) == 2 else "SingleEnded")
    if k == "tline":
        return "MLIN" if sch.is_outer(part.p("layer")) else "SLIN"
    if k == "cline":
        return "MCLIN" if sch.is_outer(part.p("layer")) else "SCLIN"
    if k in M.SHUNT:
        return f"{M.element(k).upper()} to GND"
    return {"via": "VIA", "r": "R", "c": "C", "l": "L"}.get(k, k.upper())


def label_lines(part: M.Part, sch: M.Schematic) -> List[Tuple[str, str]]:
    """The part's text, one (text, style) a line: style "title", "ref" or "param"."""
    k = part.kind
    p = part.p
    lines = [(title(part, sch), "title"), (part.ref, "ref")]
    if k == "tx":
        edge = p("edge_ps")
        lines += [(f"Vcc={p('vcc_v'):g} V", "param"), (f"Rout={p('r_out_ohm'):g} Ω", "param"),
                  (f"Tr={edge:g} ps" if edge > 0 else "Tr=interface", "param"),
                  (f"Cpad={p('c_pf'):g} pF", "param")]
    elif k == "rx":
        rt = p("r_term_ohm") or 0
        term = "open" if p("open") else f"{rt:g} Ω" if rt > 0 else "interface"
        lines += [(f"Rterm={term}", "param"),
                  (f"Cpad={p('c_pf'):g} pF", "param")]
    elif k == "tline":
        lines += [(f"Layer={p('layer')}", "param"), (f"W={p('w_mm'):g} mm", "param"),
                  (f"L={p('l_mm'):g} mm", "param")]
    elif k == "cline":
        lines += [(f"Layer={p('layer')}", "param"), (f"W={p('w_mm'):g} mm", "param"),
                  (f"S={p('s_mm'):g} mm", "param"), (f"L={p('l_mm'):g} mm", "param")]
    elif k == "via":
        lines += [(f"{p('from_layer')} → {p('to_layer')}", "param"),
                  (f"Drill={p('drill_mm'):g} Pad={p('pad_mm'):g} mm", "param")]
    elif k in M.SERIES + M.SHUNT:
        e = M.element(k)
        lines += [(f"{e.upper()}={_value(p('value'), UNITS[e])}", "param")]
    return lines


def body_bounds(part: M.Part) -> QRectF:
    """The turned symbol's box, pins included."""
    r = QRectF()
    for path, _ in shapes(part, True):
        r = r.united(path.boundingRect())
    for x, y in M.pin_points(part):
        r = r.united(QRectF(x - part.x - 0.2, y - part.y - 0.2, 0.4, 0.4))
    return r


def upright(part: M.Part) -> bool:
    """Whether the symbol stands up the sheet: a part turned a quarter, or a part to GND
    (drawn upright) that is not."""
    return (part.rot % 180 != 0) != (part.kind in M.SHUNT)


def label_candidates(part: M.Part, w: float = 0.0, h: float = 0.0) -> List[Tuple[float, float]]:
    """Where a part's text (``w`` × ``h``) may start, from its centre, best first: under a
    level part, then over it, then beside it; beside an upright one (right, then left),
    then under or over it. After those four, the same sides with the text slid along
    them, nearest first, while it still faces the symbol: room for it when a neighbour's
    text takes the plain spot."""
    b = body_bounds(part)

    def r(v):
        return round(v * 2) / 2
    below = (r(b.left()), r(b.bottom() + 0.4))
    above = (r(b.left()), r(b.top() - 0.4 - h))
    right = (r(b.right() + 0.6), r(b.top()))
    left = (r(b.left() - 0.6 - w), r(b.top()))
    sides = [right, left, below, above] if upright(part) else [below, above, right, left]
    slid = []
    for i, (x, y) in enumerate(sides):
        level = (x, y) in (below, above)
        lo, hi = ((r(b.left() - w) + 0.5, r(b.right()) - 0.5) if level
                  else (r(b.top() - h) + 0.5, r(b.bottom()) - 0.5))
        at = x if level else y
        n = 1
        while at - 0.5 * n >= lo or at + 0.5 * n <= hi:
            for d in (0.5 * n, -0.5 * n):
                if lo <= at + d <= hi:
                    slid.append((n, i, (x + d, y) if level else (x, y + d)))
            n += 1
    slid.sort(key=lambda t: (t[0], t[1]))
    return sides + [spot for _, _, spot in slid]


def default_label_pos(part: M.Part) -> Tuple[float, float]:
    """Where a part's text starts, from its centre, with nothing in the way: under a level
    part, beside an upright one."""
    return label_candidates(part)[0]
