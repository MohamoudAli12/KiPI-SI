"""Turn a schematic into what the signal integrity engine solves: a board (copper tracks
and vias by net, pads and footprints, GND planes with antipads) laid out from the
schematic's elements, and a setup with one channel per channel spec.

The schematic is topology and parameters; the board is geometry, laid out so that the
engine's own extraction finds exactly what the schematic says:

* each channel is walked from its driver to its receiver, one leg per pin (P and N);
* a transmission line becomes a trace of its width and *exactly* its length, on its layer;
* a coupled line becomes the pair's two traces side by side at its spacing; the legs'
  plain lines and parts sit :data:`UNCOUPLED_MM` apart, beyond the engine's coupling
  window, so only coupled lines couple;
* a via joins its two layers (a through via, with antipads in the planes), and the leg
  carries on on the other layer;
* a series part is a two-pad footprint on an outer copper, and the net changes across it;
* a shunt part (R, C or L to GND) is a footprint with one pad on the line and the other on
  GND, beside it; the line runs on past it;
* two parts joined pin to pin, with no line between, are joined by :data:`STUB_MM` of
  track (the engine follows copper, and a pad on a pad has none).

A trace fans in or out to its neighbours' pitch with 45° jogs inside its own length. Where
a pair's legs differ in length before a coupled line, the longer leg's longest plain line
is folded outward (a serpentine) so both legs reach the coupled line together and every
element keeps its length. Channels are laid out :data:`CHANNEL_GAP_MM` apart, so they do not
couple to each other.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from kipi_si.core.model.board import (BoardSnapshot, Footprint, Net, Pad, Poly, Track, Via,
                                      Zone)
from kipi_si.core.model.layers import canonical_name
from kipi_si.core.model.stackup import build_stackup
from kipi_si.dc.pi.model import PISetup
from kipi_si.si.ibis import edge_from_rise
from kipi_si.si.model import Buffer, Channel, settings_from_dict
from kipi_si.si.protocols import PROTOCOLS
from kipi_si.schematic.model import (SERIES, SHUNT, THROUGH, Part, PinRef, Schematic,
                                     copper_id, element, netlist, pin_label)

GROUND_NET = "GND"
OPEN_TERM_OHM = 1e12      # an Rx left open: far beyond kipi_si.si.model.OPEN_OHM
SOURCE = "KiPI-SI schematic (experimental)"

UNCOUPLED_MM = 4.0        # between a pair's legs where they do not couple
PIN_PITCH_MM = 0.8        # a differential driver's or receiver's pads
PART_PITCH_MM = 1.0       # a pair's two series parts, side by side; a part's pad pitch
VIA_PITCH_MM = 1.0        # a pair's two vias
PAD_MM = 0.5              # a series part's pads and a driver's or receiver's, square
STUB_MM = 0.5             # copper between two parts joined pin to pin, with no line drawn
STUB_W_MM = 0.2
SHUNT_DROP_MM = 1.0       # a shunt part's GND pad, beside its pad on the line (outward)
CHANNEL_GAP_MM = 12.0     # between channels' corridors
BUMP_MAX_MM = 1.5         # a serpentine bump's height, at most
MARGIN_MM = 3.0           # the board's outline beyond its copper


class SchematicError(ValueError):
    """What is wrong with the schematic, one line each."""


@dataclass
class Built:
    snap: BoardSnapshot
    setup: PISetup
    nets: List[str]
    pin_nets: Dict[str, str]                # "TX1.P" -> the board net it is on
    warnings: List[str] = field(default_factory=list)
    open_pins: List[PinRef] = field(default_factory=list)
    plane_ids: List[int] = field(default_factory=list)   # the GND planes' copper layers


# ------------------------------------------------------------------------ validation

def _validate(sch: Schematic) -> List[str]:
    from kipi_si.si.extract import parse_value
    errs: List[str] = []
    kinds = [layer.kind for layer in sch.layers]
    if len(kinds) < 3 or kinds[0] != "cu" or kinds[-1] != "cu" or any(
            kinds[i] == kinds[i + 1] for i in range(len(kinds) - 1)):
        errs.append("The stackup must alternate copper and dielectric, starting and ending "
                    "with copper (at least two copper layers)")
    if sum(k == "cu" for k in kinds) > 30:
        errs.append("A stackup has at most 30 copper layers")
    for layer in sch.layers:
        if layer.kind == "diel" and (layer.thickness_mm <= 0 or layer.er <= 0):
            errs.append("Every dielectric needs a thickness and an εr above zero")
        if layer.kind == "cu" and layer.thickness_mm <= 0:
            errs.append("Every copper layer needs a thickness above zero")
    names = set(sch.copper_names())
    signal = set(sch.signal_layers())
    seen = set()
    for p in sch.parts:
        if p.ref in seen:
            errs.append(f"Two parts are called {p.ref}")
        seen.add(p.ref)
        if p.kind in ("tx", "rx") and int(p.p("pins")) not in (1, 2):
            errs.append(f"{p.ref}: a driver or receiver has 1 or 2 pins")
        if p.kind in ("tline", "cline"):
            layer = p.p("layer")
            if layer not in names:
                errs.append(f"{p.ref} is on {layer}, which the stackup does not have")
            elif layer not in signal:
                errs.append(f"{p.ref} is on {layer}, a GND plane: make that layer signal")
            if p.p("w_mm") <= 0 or p.p("l_mm") <= 0:
                errs.append(f"{p.ref}: its width and length must be above zero")
            if p.kind == "cline" and p.p("s_mm") <= 0:
                errs.append(f"{p.ref}: its spacing must be above zero")
        if p.kind == "via":
            for key in ("from_layer", "to_layer"):
                if p.p(key) not in names:
                    errs.append(f"{p.ref} goes to {p.p(key)}, which the stackup does not have")
            if p.p("from_layer") == p.p("to_layer"):
                errs.append(f"{p.ref} goes from {p.p('from_layer')} to itself")
            if p.p("drill_mm") <= 0 or p.p("pad_mm") <= p.p("drill_mm"):
                errs.append(f"{p.ref}: its pad must be wider than its drill")
        if p.kind in SERIES + SHUNT:
            e = element(p.kind)
            if parse_value(str(p.p("value"))) is None:
                errs.append(f"{p.ref}: the value {p.p('value')!r} is not a number "
                            "(try 33, 100n, 4k7)")
            if not re.fullmatch(rf"{e.upper()}\d+", p.ref):
                how = "series" if p.kind in SERIES else "shunt"
                errs.append(f"{p.ref}: a {how} {_KIND_WORD[e]}'s name is "
                            f"{e.upper()} and a number ({e.upper()}1)")
    return errs


_KIND_WORD = {"r": "resistor", "c": "capacitor", "l": "inductor"}


# ------------------------------------------------------------------------ walking

@dataclass
class Step:
    part: Part
    pin_in: int
    pin_out: int


def _walk(sch: Schematic, nl, start: PinRef, rx_ref: str) -> Tuple[List[Step], int]:
    """The elements from driver pin ``start`` to a pin of ``rx_ref``: the steps, and the
    receiver pin it reaches. A shunt part (to GND) on the way is a step of its own, where
    it joins the line (its ``pin_out`` −1: the line goes on past it)."""
    steps: List[Step] = []
    cur = start
    seen = {start[0]}
    while True:
        here = nl.nets[nl.net_of[cur]]
        others = [m for m in here if m != cur]
        for ref, pin in [m for m in others if sch.part(m[0]).kind in SHUNT]:
            steps.append(Step(sch.part(ref), pin, -1))
            seen.add(ref)
        others = [m for m in others if sch.part(m[0]).kind not in SHUNT]
        where = f"{cur[0]}.{pin_label(sch.part(cur[0]), cur[1])}"
        if not others:
            raise SchematicError(f"{where} joins nothing: the channel stops there")
        if len(others) > 1:
            names = ", ".join(f"{r}.{pin_label(sch.part(r), i)}" for r, i in others)
            raise SchematicError(f"{where} branches to {names}: a channel is one path from "
                                 "its driver to its receiver (stubs are not supported yet)")
        ref, pin = others[0]
        part = sch.part(ref)
        if part.kind == "rx":
            if ref != rx_ref:
                raise SchematicError(f"The path from {start[0]} reaches {ref}, not the "
                                     f"channel's receiver {rx_ref}")
            return steps, pin
        if part.kind == "tx":
            raise SchematicError(f"The path from {start[0]} runs into another driver, {ref}")
        if ref in seen and part.kind != "cline":
            raise SchematicError(f"The path from {start[0]} runs through {ref} twice")
        seen.add(ref)
        out = THROUGH[part.kind][pin]
        steps.append(Step(part, pin, out))
        cur = (ref, out)


# ------------------------------------------------------------------------ layout

@dataclass
class _Item:
    """One element on one leg, as laid out."""
    step: Optional[Step]          # None for a stub
    kind: str                     # "trace", "part", "shunt", "via", or "stub"
    lane_in: float = 0.0          # half-pitch (mm) it starts at
    lane: float = 0.0             # its own
    lane_out: float = 0.0         # and ends at
    length: float = 0.0           # a trace's length
    width: float = 0.0
    fold: float = 0.0             # x the trace gives up to serpentine bumps
    coupled: bool = False


def _pref_lane(part: Part, diff: bool) -> float:
    """The half-pitch an element wants: where its leg sits from the pair's centre line."""
    if not diff:
        return 0.0
    if part.kind == "cline":
        return (part.p("w_mm") + part.p("s_mm")) / 2
    if part.kind == "tline":
        return UNCOUPLED_MM / 2
    if part.kind == "via":
        return max(VIA_PITCH_MM, part.p("pad_mm") + 0.3) / 2
    if part.kind in SERIES + SHUNT:
        return PART_PITCH_MM / 2
    return PIN_PITCH_MM / 2


def _items(steps: List[Step], diff: bool) -> List[_Item]:
    items: List[_Item] = []
    bare = True                   # the last pad laid (the driver's first) has no copper on
    for s in steps:
        k = s.part.kind
        kind = ("trace" if k in ("tline", "cline") else "via" if k == "via"
                else "shunt" if k in SHUNT else "part")
        if kind in ("part", "shunt") and bare:
            items.append(_stub_item())
        it = _Item(s, kind, lane=_pref_lane(s.part, diff), coupled=(k == "cline"))
        if kind == "trace":
            it.length = float(s.part.p("l_mm"))
            it.width = float(s.part.p("w_mm"))
        items.append(it)
        # A pad on a via is joined through the via; a pad on a pad by nothing.
        bare = kind in ("part", "shunt")
    if bare:                      # the receiver's pad next
        items.append(_stub_item())
    cur = PIN_PITCH_MM / 2 if diff else 0.0
    for i, it in enumerate(items):
        if it.kind == "trace":
            it.lane_in = cur
            nxt = items[i + 1] if i + 1 < len(items) else None
            if nxt is None:
                it.lane_out = PIN_PITCH_MM / 2 if diff else 0.0
            elif nxt.kind != "trace":
                it.lane_out = nxt.lane
            else:
                it.lane_out = it.lane
            cur = it.lane_out
        else:
            it.lane_in = it.lane = it.lane_out = cur
    return items


def _stub_item() -> _Item:
    return _Item(None, "stub", length=STUB_MM, width=STUB_W_MM)


def _jog(it: _Item) -> float:
    return abs(it.lane - it.lane_in) + abs(it.lane_out - it.lane)


def _advance(it: _Item) -> float:
    """How far along x the element takes its leg."""
    if it.kind == "trace":
        return it.length - (math.sqrt(2) - 1) * _jog(it) - it.fold
    if it.kind == "part":
        return PART_PITCH_MM
    if it.kind == "stub":
        return it.length
    return 0.0


def _check_trace(it: _Item):
    need = math.sqrt(2) * _jog(it)
    if it.length < need - 1e-9:
        raise SchematicError(
            f"{it.step.part.ref} is {it.length:g} mm long, too short to fan from the pitch "
            f"before it to its own and the next one's: make it at least {need:.2f} mm")


def _align(legs: List[List[_Item]], sch: Schematic):
    """For a pair: make both legs reach each coupled line at the same x, folding the
    longer leg's longest plain line into serpentine bumps."""
    p, n = legs
    cp = [i for i, it in enumerate(p) if it.coupled]
    cn = [i for i, it in enumerate(n) if it.coupled]
    if [p[i].step.part.ref for i in cp] != [n[i].step.part.ref for i in cn]:
        raise SchematicError("The P and N legs go through different coupled lines: a coupled "
                             "line must carry both legs of its pair")
    for i, j in zip(cp, cn):
        a, b = p[i].step, n[j].step
        if {a.pin_in, b.pin_in} not in ({0, 1}, {2, 3}):
            raise SchematicError(f"{a.part.ref}: the pair's legs must enter it on the same "
                                 "side, one on each line")
    start_p = start_n = 0
    for i, j in list(zip(cp, cn)) + [(len(p), len(n))]:
        run_p, run_n = p[start_p:i], n[start_n:j]
        xp = sum(_advance(it) for it in run_p)
        xn = sum(_advance(it) for it in run_n)
        if i < len(p):                    # before a coupled line: both reach it together
            longer, d = (run_p, xp - xn) if xp > xn else (run_n, xn - xp)
            if d > 1e-6:
                plain = [it for it in longer if it.kind == "trace" and not it.coupled]
                if not plain:
                    ref = p[i].step.part.ref
                    raise SchematicError(
                        f"Before {ref} one leg is {d:.2f} mm longer than the other, and has "
                        "no plain transmission line to fold it into: add one, or even the "
                        "legs' lengths")
                it = max(plain, key=_advance)
                it.fold += d
        start_p, start_n = i + 1, j + 1


def _bumps(straight: float, fold: float, width: float) -> Tuple[int, float, float]:
    """Serpentine bumps that give up ``fold`` mm of x along a ``straight`` run: their
    number, height and width."""
    if fold <= 1e-9:
        return 0, 0.0, 0.0
    n = max(1, math.ceil(fold / 2 / BUMP_MAX_MM))
    h = fold / 2 / n
    w = max(0.6, 4 * width)
    return n, h, w


def _trace_points(x: float, y_lane, it: _Item, side: float, name: str) -> List[Tuple[float, float]]:
    """The trace's centre line from (x, lane_in) with its jogs and bumps; ``y_lane`` maps a
    half-pitch to y; ``side`` is the leg's outward direction (−1 up, +1 down)."""
    _check_trace(it)
    y0, y1, y2 = y_lane(it.lane_in), y_lane(it.lane), y_lane(it.lane_out)
    pts = [(x, y0)]
    x += abs(y1 - y0)
    pts.append((x, y1))
    straight = it.length - math.sqrt(2) * _jog(it)
    n, h, w = _bumps(straight, it.fold, it.width)
    adv = straight - 2 * n * h               # x the straight run takes, bumps included
    if n:
        if adv < 2 * n * w - 1e-9:
            raise SchematicError(
                f"{name}: {it.fold:.2f} mm of length mismatch does not fold into its "
                f"{straight:.2f} mm: lengthen it or even the legs")
        pitch = adv / n
        for k in range(n):
            bx = x + k * pitch + (pitch - w) / 2
            pts += [(bx, y1), (bx, y1 + side * h), (bx + w, y1 + side * h), (bx + w, y1)]
    x += adv
    pts.append((x, y1))
    x += abs(y2 - y1)
    pts.append((x, y2))
    out = [pts[0]]
    for q in pts[1:]:
        if abs(q[0] - out[-1][0]) > 1e-9 or abs(q[1] - out[-1][1]) > 1e-9:
            out.append(q)
    return out


def _rect(x0, y0, x1, y1) -> List[Tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _circle(cx, cy, r, n=24) -> List[Tuple[float, float]]:
    return [(cx + r * math.cos(2 * math.pi * k / n), cy + r * math.sin(2 * math.pi * k / n))
            for k in range(n)]


@dataclass
class _Board:
    tracks: List[Track] = field(default_factory=list)
    vias: List[Via] = field(default_factory=list)
    pads: List[Pad] = field(default_factory=list)
    footprints: Dict[str, Footprint] = field(default_factory=dict)
    pin_nets: Dict[str, str] = field(default_factory=dict)

    def pad(self, ref: str, label: str, net: str, x: float, y: float, layer: int,
            value: str, kind: str):
        pid = f"{ref}.{label}"
        h = PAD_MM / 2
        self.pads.append(Pad(pid, net, ref, label, (x, y), "smd",
                             shapes={layer: [Poly(_rect(x - h, y - h, x + h, y + h))]}))
        self.pin_nets[pid] = net
        fp = self.footprints.get(ref)
        side = "top" if layer == _F else "bottom"
        if fp is None:
            fp = Footprint(ref, ref, value, (x, y), side, footprint=f"KiPI-SI {kind}")
            self.footprints[ref] = fp
        fp.pad_ids.append(pid)


_F = copper_id(0, 2)


def _lay_channel(sch: Schematic, spec, legs_steps, rx_pins, tx: Part, rx: Part,
                 centre: float, board: _Board, layer_id: Dict[str, int],
                 outer: Tuple[str, str], warnings: List[str]):
    diff = len(legs_steps) == 2
    legs = [_items(steps, diff) for steps in legs_steps]
    if diff:
        _align(legs, sch)
    signs = [-1.0, 1.0] if diff else [-1.0]
    labels = ["P", "N"] if diff else ["1"]
    ys = []
    for leg_i, (items, sign) in enumerate(zip(legs, signs)):
        y_lane = (lambda h, s=sign: centre + s * h) if diff else (lambda h: centre)
        side = sign
        x = 0.0
        layer = outer[0]
        net_base = f"{tx.ref}_{labels[leg_i]}" if diff else tx.ref
        k_net = 0
        net = net_base
        y = y_lane(PIN_PITCH_MM / 2 if diff else 0.0)
        board.pad(tx.ref, labels[leg_i], net, x, y, layer_id[layer], "driver", "tx")
        ys.append(y)
        for it in items:
            if it.kind == "stub":
                board.tracks.append(Track(net, layer_id[layer], it.width, (x, y),
                                          (x + it.length, y)))
                x += it.length
                continue
            part = it.step.part
            if it.kind == "trace":
                want = part.p("layer")
                if want != layer:
                    raise SchematicError(f"{part.ref} is on {want} but its leg arrives on "
                                         f"{layer}: put a via between")
                pts = _trace_points(x, y_lane, it, side, part.ref)
                for a, b in zip(pts, pts[1:]):
                    board.tracks.append(Track(net, layer_id[layer], it.width, a, b))
                x, y = pts[-1]
                ys += [q[1] for q in pts]
            elif it.kind == "via":
                ends = (part.p("from_layer"), part.p("to_layer"))
                if layer not in ends:
                    raise SchematicError(f"{part.ref} joins {ends[0]} and {ends[1]}, but its "
                                         f"leg arrives on {layer}")
                layer = ends[1] if layer == ends[0] else ends[0]
                ids = list(layer_id.values())        # top to bottom: a through via
                pad = float(part.p("pad_mm"))
                board.vias.append(Via(part.ref, net, (x, y), float(part.p("drill_mm")), pad,
                                      ids, pad_mm={lid: pad for lid in ids}))
            elif it.kind == "shunt":
                if layer not in outer:
                    raise SchematicError(f"{part.ref} is a surface part, but its leg arrives "
                                         f"on {layer}: put a via up to {outer[0]} or "
                                         f"{outer[1]} before it")
                # Its pad on the line, where the line goes on; its GND pad beside it,
                # outward from the pair.
                value = str(part.p("value"))
                board.pad(part.ref, "1", net, x, y, layer_id[layer], value, part.kind)
                board.pad(part.ref, "2", GROUND_NET, x, y + side * SHUNT_DROP_MM,
                          layer_id[layer], value, part.kind)
                ys.append(y + side * SHUNT_DROP_MM)
            else:
                if layer not in outer:
                    raise SchematicError(f"{part.ref} is a surface part, but its leg arrives "
                                         f"on {layer}: put a via up to {outer[0]} or "
                                         f"{outer[1]} before it")
                value = str(part.p("value"))
                board.pad(part.ref, "1", net, x, y, layer_id[layer], value, part.kind)
                k_net += 1
                net = f"{net_base}_S{k_net}"
                x += PART_PITCH_MM
                board.pad(part.ref, "2", net, x, y, layer_id[layer], value, part.kind)
        if layer not in outer:
            raise SchematicError(f"{spec.name}: the {labels[leg_i]} leg reaches {rx.ref} on "
                                 f"{layer}: put a via up to {outer[0]} or {outer[1]}")
        rlabel = pin_label(rx, rx_pins[leg_i])
        board.pad(rx.ref, rlabel, net, x, y, layer_id[layer], "receiver", "rx")
        if k_net > 3:
            warnings.append(f"{spec.name}: {k_net} series parts on a leg; the engine follows "
                            "at most 3")
    return min(ys), max(ys)


# ------------------------------------------------------------------------ build

def build(sch: Schematic) -> Built:
    """The board and setup for ``sch``; raises :class:`SchematicError` when the schematic
    cannot be solved as drawn."""
    errs = _validate(sch)
    if errs:
        raise SchematicError("\n".join(errs))
    warnings: List[str] = []

    # --- stackup -------------------------------------------------------------------
    n_cu = sum(1 for layer in sch.layers if layer.kind == "cu")
    cu_ids = [copper_id(i, n_cu) for i in range(n_cu)]
    names = {lid: canonical_name(lid) for lid in cu_ids}
    entries = []
    cu_i = 0
    for layer in sch.layers:
        if layer.kind == "cu":
            entries.append(("cu", cu_ids[cu_i], layer.thickness_mm, "", 0.0))
            cu_i += 1
        else:
            entries.append(("diel", -1, layer.thickness_mm, layer.material, layer.er,
                            layer.tand))
    stackup = build_stackup(entries, cu_ids, names, coatings=[])
    layer_id = {names[lid]: lid for lid in cu_ids}
    copper = sch.copper_names()
    outer = (copper[0], copper[-1])
    plane_ids = [lid for lid in cu_ids if sch.copper_roles()[names[lid]] == "plane"]
    if not plane_ids:
        warnings.append("The stackup has no GND plane: the traces have no return path")

    # --- channels: walk and lay out ------------------------------------------------------
    nl = netlist(sch)
    board = _Board()
    setup = PISetup()
    setup.si = settings_from_dict(sch.si)
    used_by: Dict[str, str] = {}
    names_seen = set()
    centre = 0.0
    for spec in sch.channels:
        if spec.name in names_seen:
            raise SchematicError(f"Two channels are called {spec.name!r}")
        names_seen.add(spec.name)
        proto = PROTOCOLS.get(spec.protocol)
        if proto is None:
            raise SchematicError(f"{spec.name}: no interface {spec.protocol!r}")
        tx, rx = sch.part(spec.driver), sch.part(spec.receiver)
        if tx is None or tx.kind != "tx":
            raise SchematicError(f"{spec.name}: {spec.driver or 'no driver'} is not a driver")
        if rx is None or rx.kind != "rx":
            raise SchematicError(f"{spec.name}: {spec.receiver or 'no receiver'} is not a "
                                 "receiver")
        # Custom follows the parts: a pair for P and N pins, one net for one pin.
        diff = int(tx.p("pins")) == 2 if spec.protocol == "custom" else proto.diff
        n_pins = 2 if diff else 1
        if int(tx.p("pins")) != n_pins or int(rx.p("pins")) != n_pins:
            if spec.protocol == "custom":
                raise SchematicError(f"{spec.name}: {tx.ref} and {rx.ref} need the same "
                                     "pins: both differential or both single-ended")
            if diff:
                raise SchematicError(f"{spec.name}: {proto.label} is differential: its "
                                     "driver and receiver need P and N pins")
            raise SchematicError(f"{spec.name}: {proto.label} is single-ended: its driver "
                                 "and receiver need one pin")
        legs, rx_pins = [], []
        for i in range(n_pins):
            steps, rpin = _walk(sch, nl, (tx.ref, i), rx.ref)
            legs.append(steps)
            rx_pins.append(rpin)
        if diff and rx_pins != [0, 1]:
            raise SchematicError(f"{spec.name}: P and N cross between {tx.ref} and {rx.ref} "
                                 f"({tx.ref}.P reaches {rx.ref}.{pin_label(rx, rx_pins[0])})")
        for ref in {s.part.ref for steps in legs for s in steps} | {tx.ref, rx.ref}:
            if ref in used_by:
                raise SchematicError(f"{ref} is in two channels: {used_by[ref]} and "
                                     f"{spec.name}")
            used_by[ref] = spec.name
        _lo, hi = _lay_channel(sch, spec, legs, rx_pins, tx, rx, centre, board, layer_id,
                              outer, warnings)
        centre = hi + CHANNEL_GAP_MM + UNCOUPLED_MM / 2 + BUMP_MAX_MM

        p_net = board.pin_nets[f"{tx.ref}.{'P' if diff else '1'}"]
        n_net = board.pin_nets[f"{tx.ref}.N"] if diff else ""
        # The Tx's rise is 20–80 %, as the interface's is; the generic driver takes its
        # raised-cosine edge's 0–100 %.
        rise = proto.rise_s if float(tx.p("edge_ps")) <= 0 else float(tx.p("edge_ps")) * 1e-12
        edge = edge_from_rise(rise)
        # The Rx's termination: none (open), its own, or (0) the interface's.
        rt = OPEN_TERM_OHM if rx.p("open") else float(rx.p("r_term_ohm") or 0)
        setup.si_channels.append(Channel(
            name=spec.name, net=p_net, partner=n_net, protocol=spec.protocol,
            driver_ref=tx.ref, receiver_ref=rx.ref, tdr_ref_ohm=spec.tdr_ref_ohm,
            r_term_ohm=rt if rt > 0 else None,
            driver=Buffer(kind="generic", vcc_v=float(tx.p("vcc_v")),
                          r_out_ohm=float(tx.p("r_out_ohm")), edge_s=edge,
                          c_pf=float(tx.p("c_pf"))),
            receiver=Buffer(kind="generic", vcc_v=float(rx.p("vcc_v")),
                            c_pf=float(rx.p("c_pf"))),
            ticked=True))

    left = sorted(p.ref for p in sch.parts if p.ref not in used_by)
    if left:
        warnings.append(f"Not on any channel, so left out: {', '.join(left)}")

    for fp in board.footprints.values():
        pts = [p.position for p in board.pads if p.footprint == fp.reference]
        fp.position = (sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts))
    snap = board_snapshot(sch.name or "schematic", stackup, board.tracks, board.vias,
                          board.pads, list(board.footprints.values()), plane_ids)
    return Built(snap=snap, setup=setup, nets=[n.name for n in snap.nets],
                 pin_nets=board.pin_nets, warnings=warnings, open_pins=list(nl.open_pins),
                 plane_ids=plane_ids)


def board_snapshot(name: str, stackup, tracks, vias, pads, footprints,
                   plane_ids: List[int]) -> BoardSnapshot:
    """A board of this copper: a GND plane on each of ``plane_ids`` with an antipad round
    every via, and an outline :data:`MARGIN_MM` beyond the copper. The layout editor's
    copper is solved through this too, so its planes follow its vias."""
    xs = [q[0] for t in tracks for q in (t.start, t.end)] + \
         [v.position[0] for v in vias] + [p.position[0] for p in pads]
    ys = [q[1] for t in tracks for q in (t.start, t.end)] + \
         [v.position[1] for v in vias] + [p.position[1] for p in pads]
    if not xs:
        xs, ys = [0.0, 20.0], [0.0, 10.0]
    outline = _rect(min(xs) - MARGIN_MM, min(ys) - MARGIN_MM,
                    max(xs) + MARGIN_MM, max(ys) + MARGIN_MM)
    zones: List[Zone] = []
    for lid in plane_ids:
        holes = [_circle(v.position[0], v.position[1], v.diameter_mm / 2 + 0.25)
                 for v in vias]
        zones.append(Zone(f"plane-{canonical_name(lid)}", GROUND_NET, "", 0,
                          {lid: [Poly(outline, holes)]}))
    used = {t.net for t in tracks} | {v.net for v in vias} | {p.net for p in pads}
    if zones:
        used.add(GROUND_NET)
    nets = [Net(i + 1, n) for i, n in enumerate(sorted(used))]
    return BoardSnapshot(board_name=name, project_dir="", stackup=stackup, nets=nets,
                         tracks=list(tracks), vias=list(vias), pads=list(pads),
                         footprints=list(footprints), zones=zones, outline=[Poly(outline)],
                         source=SOURCE, source_format="")


# ------------------------------------------------------------------------ line calculator

def line_impedance(sch: Schematic, part: Part) -> Tuple[float, Optional[float]]:
    """A transmission line's or coupled line's impedance, field-solved on ``sch``'s
    stackup as the engine solves it in a channel: (Z0 of a leg, Zdiff or None)."""
    from kipi_si.schematic.model import ChannelSpec, Wire, pin_points
    from kipi_si.si.board import SIBoard
    from kipi_si.si.extract import BuildOptions, build_channel

    diff = part.kind == "cline"
    layer = part.p("layer")
    rows = (-1.0, 1.0) if diff else (0.0,)
    t = Schematic(name="line", layers=sch.layers)
    outer = t.copper_names()[0]
    stages: List[List[Part]] = [[t.new_part("tx", 0, 0, pins=len(rows))]]
    if layer != outer:
        stages.append([t.new_part("via", 8, y, from_layer=outer, to_layer=layer) for y in rows])
    params = {"layer": layer, "w_mm": part.p("w_mm"), "l_mm": 8.0}
    if diff:
        params["s_mm"] = part.p("s_mm")
    stages.append([t.new_part(part.kind, 16, 0, **params)])
    if layer != outer:
        stages.append([t.new_part("via", 24, y, from_layer=layer, to_layer=outer) for y in rows])
    stages.append([t.new_part("rx", 32, 0, pins=len(rows))])
    for a, b in zip(stages, stages[1:]):
        outs = sorted((pt for q in a for pt in pin_points(q) if pt[0] > q.x), key=lambda v: v[1])
        ins = sorted((pt for q in b for pt in pin_points(q) if pt[0] < q.x), key=lambda v: v[1])
        for pa, pb in zip(outs, ins):
            t.wires.append(Wire([list(pa), list(pb)]))
    t.channels = [ChannelSpec("line", "pcie3" if diff else "ddr4_dq", "TX1", "RX1")]
    b = build(t)
    board = SIBoard(b.snap, b.setup.ac.loss_tangent, 0.0)
    ch0 = b.setup.si_channels[0]
    group = [ch0.net, ch0.partner] if diff else [ch0.net]
    ch = build_channel(board, [group], BuildOptions(via_models=False), workers=1)
    longest = max(ch.sections, key=lambda sec: sec.length_mm)
    return float(longest.z0[0]), (float(longest.zdiff) if diff and longest.zdiff else None)
