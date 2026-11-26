"""The schematic's layout as copper you can edit: the tracks, vias, pads and parts the
builder laid out (:func:`kipi_si.schematic.build.build`), changed by hand and solved as
changed.

The schematic stays the source of the channels: their interfaces, drivers, receivers and
part values. The copper is the source of the geometry once it has been edited. It
remembers the generated copper it started from (:attr:`Copper.base`), so a later
schematic edit that would lay out different copper is noticed, and the user picks
between rebuilding from the schematic and keeping the edits.

The ground planes, their antipads and the board outline are not edited: they are made
again around the copper each time it is solved (:func:`apply`).

Everything here is plain data and functions, no Qt, so it can be tested and scripted.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from kipi_si.core.model.board import Footprint, Pad, Poly, Track, Via

Point = Tuple[float, float]

TOL_MM = 1e-4             # copper ends this near are one point
FORMAT_VERSION = 1


@dataclass
class Copper:
    """The editable copper of a laid-out schematic."""
    tracks: List[Track] = field(default_factory=list)
    vias: List[Via] = field(default_factory=list)
    pads: List[Pad] = field(default_factory=list)
    footprints: List[Footprint] = field(default_factory=list)
    base: str = ""            # fingerprint() of the generated copper this started from
    edited: bool = False      # changed by hand since it was generated

    def copy(self) -> "Copper":
        return copy.deepcopy(self)


# ------------------------------------------------------------------ from a build

def from_snapshot(snap) -> Copper:
    """The copper of a built board, as laid out (not edited)."""
    c = Copper(copy.deepcopy(snap.tracks), copy.deepcopy(snap.vias),
               copy.deepcopy(snap.pads), copy.deepcopy(snap.footprints))
    c.base = fingerprint(c)
    return c


def fingerprint(c: Copper) -> str:
    """A hash of the copper's geometry and nets (not the part values): two layouts with
    the same fingerprint are the same copper."""
    def r(x):
        return round(float(x), 5)
    rows = sorted((t.net, t.layer, r(t.width_mm), r(t.start[0]), r(t.start[1]),
                   r(t.end[0]), r(t.end[1])) for t in c.tracks)
    rows += sorted(("via", v.net, r(v.position[0]), r(v.position[1]), r(v.drill_mm),
                    r(v.diameter_mm), tuple(v.layers)) for v in c.vias)
    rows += sorted(("pad", p.id, p.net, r(p.position[0]), r(p.position[1]),
                    tuple(sorted(p.shapes))) for p in c.pads)
    return hashlib.sha1(repr(rows).encode()).hexdigest()[:16]


def layers_used(c: Copper) -> set:
    return ({t.layer for t in c.tracks} | {lid for v in c.vias for lid in v.layers}
            | {lid for p in c.pads for lid in p.shapes})


# ------------------------------------------------------------------ saving

def to_dict(c: Copper) -> dict:
    def pad(p: Pad) -> dict:
        d = dataclasses.asdict(p)
        d["shapes"] = {str(k): [dataclasses.asdict(poly) for poly in v]
                       for k, v in p.shapes.items()}
        return d

    def via(v: Via) -> dict:
        d = dataclasses.asdict(v)
        d["pad_mm"] = {str(k): x for k, x in v.pad_mm.items()}
        return d
    return {"version": FORMAT_VERSION, "base": c.base, "edited": c.edited,
            "tracks": [dataclasses.asdict(t) for t in c.tracks],
            "vias": [via(v) for v in c.vias],
            "pads": [pad(p) for p in c.pads],
            "footprints": [dataclasses.asdict(f) for f in c.footprints]}


def from_dict(d: dict) -> Copper:
    def make(kind, x):
        known = {f.name for f in dataclasses.fields(kind)}
        return kind(**{k: v for k, v in x.items() if k in known})

    def pt(x):
        return (float(x[0]), float(x[1]))

    tracks = []
    for x in d.get("tracks", []):
        t = make(Track, x)
        t.start, t.end = pt(t.start), pt(t.end)
        t.mid = pt(t.mid) if t.mid else None
        tracks.append(t)
    vias = []
    for x in d.get("vias", []):
        v = make(Via, x)
        v.position = pt(v.position)
        v.layers = [int(k) for k in v.layers]
        v.pad_mm = {int(k): float(s) for k, s in (v.pad_mm or {}).items()}
        vias.append(v)
    pads = []
    for x in d.get("pads", []):
        p = make(Pad, x)
        p.position = pt(p.position)
        p.drill_mm = tuple(p.drill_mm)
        p.shapes = {int(k): [Poly([pt(q) for q in poly["outline"]],
                                  [[pt(q) for q in h] for h in poly.get("holes", [])])
                             for poly in v] for k, v in (x.get("shapes") or {}).items()}
        pads.append(p)
    fps = []
    for x in d.get("footprints", []):
        f = make(Footprint, x)
        f.position = pt(f.position)
        fps.append(f)
    return Copper(tracks, vias, pads, fps, str(d.get("base", "")), bool(d.get("edited")))


def dumps(c: Copper) -> str:
    return json.dumps(to_dict(c))


# ------------------------------------------------------------------ geometry

def _same(a: Point, b: Point, tol: float = TOL_MM) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def track_length(t: Track) -> float:
    return math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])


def _project(p: Point, a: Point, b: Point) -> Tuple[float, Point, float]:
    """(fraction along a→b, the nearest point on it, distance) of ``p``."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    u = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    q = (a[0] + u * dx, a[1] + u * dy)
    return u, q, math.hypot(p[0] - q[0], p[1] - q[1])


def pad_half(p: Pad, layer: Optional[int] = None) -> float:
    """Half a pad's larger side on ``layer`` (any of its layers if None)."""
    for lid, polys in p.shapes.items():
        if layer is not None and lid != layer:
            continue
        for poly in polys:
            xs = [q[0] for q in poly.outline]
            ys = [q[1] for q in poly.outline]
            return max(max(xs) - min(xs), max(ys) - min(ys)) / 2
    return 0.0


def _in_pad(p: Pad, q: Point, layer: int) -> bool:
    for poly in p.shapes.get(layer, []):
        xs = [v[0] for v in poly.outline]
        ys = [v[1] for v in poly.outline]
        if min(xs) - TOL_MM <= q[0] <= max(xs) + TOL_MM and \
                min(ys) - TOL_MM <= q[1] <= max(ys) + TOL_MM:
            return True
    return False


# ------------------------------------------------------------------ editing
# Each returns nothing and changes ``c`` in place; the caller keeps the copy for Undo.

def _ends_at(c: Copper, at: Point, layers: Optional[Sequence[int]] = None):
    """(track, "start"/"end") for every track end at ``at`` (on ``layers``, or any)."""
    out = []
    for t in c.tracks:
        if layers is not None and t.layer not in layers:
            continue
        if _same(t.start, at):
            out.append((t, "start"))
        if _same(t.end, at):
            out.append((t, "end"))
    return out


def move_corner(c: Copper, at: Point, to: Point, layer: int) -> int:
    """Move every track end at ``at`` on ``layer`` (a corner, or a free end) to ``to``;
    a via there moves too, with its ends on every layer. Returns how many ends moved."""
    via = next((v for v in c.vias if _same(v.position, at)), None)
    if via is not None:
        return move_via(c, via, to)
    ends = _ends_at(c, at, [layer])
    for t, which in ends:
        setattr(t, which, (float(to[0]), float(to[1])))
    _drop_empty(c)
    c.edited = c.edited or bool(ends)
    return len(ends)


def move_via(c: Copper, via: Via, to: Point) -> int:
    at = via.position
    ends = _ends_at(c, at, via.layers)
    for t, which in ends:
        setattr(t, which, (float(to[0]), float(to[1])))
    via.position = (float(to[0]), float(to[1]))
    _drop_empty(c)
    c.edited = True
    return len(ends)


def move_track(c: Copper, track: Track, dx: float, dy: float) -> float:
    """Pull a track piece out square to itself by the part of (dx, dy) across it, joined
    back to where its ends were by two new pieces: a bump, its leg 2·|offset| longer, the
    rest of the route as it was. Returns the offset (mm, signed)."""
    ax, ay = track.start
    bx, by = track.end
    length = math.hypot(bx - ax, by - ay)
    if length == 0:
        return 0.0
    nx, ny = -(by - ay) / length, (bx - ax) / length
    d = dx * nx + dy * ny
    if abs(d) < 1e-9:
        return 0.0
    a2 = (ax + d * nx, ay + d * ny)
    b2 = (bx + d * nx, by + d * ny)
    track.start, track.end = a2, b2
    k = c.tracks.index(track)
    c.tracks.insert(k, Track(track.net, track.layer, track.width_mm, (ax, ay), a2))
    c.tracks.insert(k + 2, Track(track.net, track.layer, track.width_mm, b2, (bx, by)))
    c.edited = True
    return d


def move_footprint(c: Copper, ref: str, dx: float, dy: float) -> None:
    """Move a part's pads by (dx, dy); track ends on them follow."""
    fp = next((f for f in c.footprints if f.reference == ref), None)
    for p in c.pads:
        if p.footprint != ref:
            continue
        at = p.position
        to = (at[0] + dx, at[1] + dy)
        for t, which in _ends_at(c, at, list(p.shapes)):
            setattr(t, which, to)
        p.position = to
        p.shapes = {lid: [Poly([(q[0] + dx, q[1] + dy) for q in poly.outline],
                               [[(q[0] + dx, q[1] + dy) for q in h] for h in poly.holes])
                          for poly in polys] for lid, polys in p.shapes.items()}
    if fp is not None:
        fp.position = (fp.position[0] + dx, fp.position[1] + dy)
    _drop_empty(c)
    c.edited = True


def split_track(c: Copper, track: Track, at: Point) -> Point:
    """Cut a track piece in two at the point on it nearest ``at``; returns the new corner."""
    _u, q, _d = _project(at, track.start, track.end)
    q = (float(q[0]), float(q[1]))
    if _same(q, track.start) or _same(q, track.end):
        return q
    end = track.end
    track.end = q
    c.tracks.insert(c.tracks.index(track) + 1,
                    Track(track.net, track.layer, track.width_mm, q, end))
    c.edited = True
    return q


def delete(c: Copper, tracks: Sequence[Track] = (), vias: Sequence[Via] = ()) -> None:
    ids = {id(t) for t in tracks}
    c.tracks = [t for t in c.tracks if id(t) not in ids]
    vids = {id(v) for v in vias}
    c.vias = [v for v in c.vias if id(v) not in vids]
    c.edited = True


def add_track(c: Copper, net: str, layer: int, width_mm: float,
              points: Sequence[Point]) -> List[Track]:
    """Route ``points`` as track pieces on ``layer``."""
    new = [Track(net, layer, float(width_mm), (float(a[0]), float(a[1])),
                 (float(b[0]), float(b[1])))
           for a, b in zip(points, points[1:]) if not _same(a, b)]
    c.tracks.extend(new)
    if new:
        c.edited = True
    return new


def add_via(c: Copper, net: str, at: Point, layers: Sequence[int], drill_mm: float = 0.3,
            pad_mm: float = 0.6) -> Via:
    k = 1
    taken = {v.id for v in c.vias}
    while f"LV{k}" in taken:
        k += 1
    v = Via(f"LV{k}", net, (float(at[0]), float(at[1])), float(drill_mm), float(pad_mm),
            list(layers), pad_mm={lid: float(pad_mm) for lid in layers})
    c.vias.append(v)
    c.edited = True
    return v


def set_width(c: Copper, tracks: Sequence[Track], width_mm: float) -> None:
    for t in tracks:
        t.width_mm = float(width_mm)
    c.edited = True


def set_layer(c: Copper, tracks: Sequence[Track], layer: int) -> None:
    for t in tracks:
        t.layer = int(layer)
    c.edited = True


def _drop_empty(c: Copper) -> None:
    c.tracks = [t for t in c.tracks if not _same(t.start, t.end, 1e-6)]


# ------------------------------------------------------------------ what it measures

def leg_nets(c: Copper, net: str) -> List[str]:
    """The nets of a channel leg that starts on ``net``: it and the nets past its series
    parts (``net_S1``, ``net_S2``…), as the builder names them."""
    pat = re.compile(re.escape(net) + r"(_S\d+)?$")
    names = {t.net for t in c.tracks} | {p.net for p in c.pads} | {v.net for v in c.vias}
    return sorted((n for n in names if pat.match(n)), key=lambda n: (n != net, n))


def net_length(c: Copper, nets: Sequence[str]) -> float:
    want = set(nets)
    return sum(track_length(t) for t in c.tracks if t.net in want)


def net_vias(c: Copper, nets: Sequence[str]) -> int:
    want = set(nets)
    return sum(1 for v in c.vias if v.net in want)


@dataclass
class Leg:
    channel: str
    label: str                 # "P", "N" or "" for a single-ended channel
    nets: List[str]
    length_mm: float
    vias: int


def legs(c: Copper, channels) -> List[Leg]:
    """Each channel's legs (``channels``: the setup's :class:`kipi_si.si.model.Channel`)
    with their copper length and vias."""
    out = []
    for ch in channels:
        for label, net in (("P", ch.net), ("N", ch.partner)) if ch.partner else \
                (("", ch.net),):
            nets = leg_nets(c, net)
            out.append(Leg(ch.name, label, nets, net_length(c, nets), net_vias(c, nets)))
    return out


def opens(c: Copper, channels) -> List[str]:
    """What no longer joins: for each channel leg whose copper does not reach from its
    driver's pad to its receiver's (through its series parts), one line."""
    out = []
    for ch in channels:
        for label, net in (("P", ch.net), ("N", ch.partner)) if ch.partner else \
                (("", ch.net),):
            leg = f"{ch.name}{' ' + label if label else ''}"
            start = next((p for p in c.pads if p.footprint == ch.driver_ref
                          and p.net == net), None)
            nets = set(leg_nets(c, net))
            end = next((p for p in c.pads if p.footprint == ch.receiver_ref
                        and p.net in nets), None)
            if start is None or end is None:
                out.append(f"{leg}: its driver's or receiver's pad is gone")
                continue
            if not _reaches(c, start, end):
                out.append(f"{leg}: the copper no longer joins {ch.driver_ref} to "
                           f"{ch.receiver_ref}")
    return out


def _reaches(c: Copper, start: Pad, end: Pad) -> bool:
    """Whether copper joins pad ``start`` to pad ``end``: track ends meeting (or ending on
    another piece of the same net), vias, pads, and across a series part's two pads."""
    nodes: List[tuple] = []          # (kind, object)
    for t in c.tracks:
        nodes.append(("t", t))
    for v in c.vias:
        nodes.append(("v", v))
    for p in c.pads:
        nodes.append(("p", p))
    index = {id(o): i for i, (_k, o) in enumerate(nodes)}
    parent = list(range(len(nodes)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(a, b):
        parent[find(index[id(a)])] = find(index[id(b)])

    tracks = c.tracks
    for i, t in enumerate(tracks):
        for end_pt in (t.start, t.end):
            for u in tracks[i + 1:]:
                if u.layer != t.layer or u.net != t.net:
                    continue
                if _project(end_pt, u.start, u.end)[2] <= max(u.width_mm / 2, TOL_MM) or \
                        _project(u.start, t.start, t.end)[2] <= max(t.width_mm / 2, TOL_MM) or \
                        _project(u.end, t.start, t.end)[2] <= max(t.width_mm / 2, TOL_MM):
                    join(t, u)
            for v in c.vias:
                if v.net == t.net and t.layer in v.layers and \
                        math.hypot(end_pt[0] - v.position[0], end_pt[1] - v.position[1]) \
                        <= v.diameter_mm / 2 + TOL_MM:
                    join(t, v)
            for p in c.pads:
                if p.net == t.net and _in_pad(p, end_pt, t.layer):
                    join(t, p)
    by_ref: Dict[str, List[Pad]] = {}
    for p in c.pads:
        by_ref.setdefault(p.footprint, []).append(p)
    for ref, ps in by_ref.items():
        if ref in (start.footprint, end.footprint):
            continue
        for p in ps[1:]:
            join(ps[0], p)                      # a series part passes the leg on
    return find(index[id(start)]) == find(index[id(end)])


# ------------------------------------------------------------------ solving it

def apply(built, c: Copper):
    """``built`` (a fresh :class:`kipi_si.schematic.build.Built`) with its copper replaced
    by ``c``: the planes, their antipads and the outline made again around it; the parts'
    values (a capacitor's, a resistor's) taken from the schematic's build."""
    from kipi_si.schematic.build import board_snapshot
    values = {f.reference: f.value for f in built.snap.footprints}
    fps = copy.deepcopy(c.footprints)
    for f in fps:
        f.value = values.get(f.reference, f.value)
    snap = board_snapshot(built.snap.board_name, built.snap.stackup,
                          copy.deepcopy(c.tracks), copy.deepcopy(c.vias),
                          copy.deepcopy(c.pads), fps, built.plane_ids)
    pin_nets = {p.id: p.net for p in snap.pads}
    return dataclasses.replace(built, snap=snap, nets=[n.name for n in snap.nets],
                               pin_nets=pin_nets)
