"""The experimental SI schematic, drawn the way circuit SI tools draw one: a channel is a
chain of parametrised elements joined by ideal wires, not a picture of the copper.

* **Parts** are drivers (``tx``) and receivers (``rx``), single-ended or differential;
  transmission lines (``tline``: one trace, ``W`` and ``L`` on a layer: a microstrip on an
  outer copper, a stripline on an inner one); coupled lines (``cline``: a pair, ``W``,
  ``S`` and ``L``); ``via`` (from one copper layer to another); series ``r``, ``c`` and
  ``l``; and shunt ``rsh``, ``csh`` and ``lsh``, from the line to GND (one pin: their
  other end is the ground drawn with them). Each has its parameters in ``params``;
  :data:`DEFAULTS` lists them.
* **Wires** are ideal: orthogonal polylines joining pins. Two wires meet at a shared point
  or where one's end lies on the other's run; a pin joins a wire end or run on its point,
  or another pin on the same point.
* The **stackup** (``layers``) and the **channels** (an interface, a driver and a
  receiver each) are blocks on the sheet too, at ``subst_pos`` and each channel's
  ``x``/``y``.

Schematic coordinates are grid units (the drawing's own, not millimetres), y down. A
schematic is saved as JSON (``*.kipi-sch.json``); :mod:`.build` lays out the board it
stands for and the engine solves that.
"""

from __future__ import annotations

import copy
import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from kipi_si.core.model.layers import B_CU, F_CU, canonical_name, inner_cu

FORMAT = "kipi-si-schematic"
VERSION = 2
EXTENSION = ".kipi-sch.json"

GRID = 0.5                 # parts, wire corners and blocks snap to this
CHANNEL_STEP = 15.0        # channel blocks (13 wide) sit this far apart beside the stackup
CHANNEL_H = 8.0            # a channel block's height (7.2), with a gap

PART_KINDS = ("tx", "rx", "tline", "cline", "via", "r", "c", "l", "rsh", "csh", "lsh")
SERIES = ("r", "c", "l")
#: Parts from the line to GND, and the series kind each is the same element as.
SHUNT = ("rsh", "csh", "lsh")
SHUNT_BASE = {"rsh": "r", "csh": "c", "lsh": "l"}
REF_PREFIX = {"tx": "TX", "rx": "RX", "tline": "TL", "cline": "CL", "via": "V",
              "r": "R", "c": "C", "l": "L", "rsh": "R", "csh": "C", "lsh": "L"}


def element(kind: str) -> str:
    """The R, C or L kind a series or shunt part is ("r", "c", "l"); else ``kind``."""
    return SHUNT_BASE.get(kind, kind)

#: Each kind's parameters and their defaults. ``edge_ps`` is the driver's 20–80 % rise, as
#: an interface's is. ``edge_ps`` 0 and ``r_term_ohm`` 0 take the
#: interface's own.
DEFAULTS: Dict[str, Dict[str, Any]] = {
    "tx": {"pins": 2, "vcc_v": 1.2, "r_out_ohm": 40.0, "edge_ps": 0.0, "c_pf": 1.0},
    "rx": {"pins": 2, "vcc_v": 1.2, "c_pf": 1.0, "r_term_ohm": 0.0, "open": False},
    "tline": {"layer": "F.Cu", "w_mm": 0.36, "l_mm": 25.0},
    "cline": {"layer": "F.Cu", "w_mm": 0.3, "s_mm": 0.15, "l_mm": 25.0},
    "via": {"from_layer": "F.Cu", "to_layer": "In2.Cu", "drill_mm": 0.3, "pad_mm": 0.6},
    "r": {"value": "33"},
    "c": {"value": "100n"},
    "l": {"value": "10n"},
    "rsh": {"value": "50"},
    "csh": {"value": "1p"},
    "lsh": {"value": "10n"},
}


@dataclass
class Layer:
    kind: str                       # "cu" (copper) or "diel" (dielectric)
    thickness_mm: float
    role: str = "signal"            # copper: "signal" or "plane" (a solid GND plane)
    material: str = "FR4"           # dielectric
    er: float = 4.2                 # dielectric's relative permittivity
    tand: float = 0.02              # dielectric's loss tangent


@dataclass
class Part:
    ref: str
    kind: str
    x: float
    y: float
    rot: int = 0                    # 0, 90, 180 or 270 degrees, clockwise on the sheet
    params: Dict[str, Any] = field(default_factory=dict)
    # Where its text sits, from its centre; None: the symbol's own place for it.
    label_dx: Optional[float] = None
    label_dy: Optional[float] = None

    def p(self, key: str):
        """A parameter, or its kind's default."""
        if key in self.params:
            return self.params[key]
        return DEFAULTS.get(self.kind, {}).get(key)


@dataclass
class Wire:
    points: List[List[float]]       # [[x, y], ...], at least two


@dataclass
class ChannelSpec:
    name: str
    protocol: str                   # a key of kipi_si.si.protocols.PROTOCOLS
    driver: str                     # a tx part's ref
    receiver: str                   # an rx part's ref
    tdr_ref_ohm: Optional[float] = None   # None: the interface's target impedance
    x: float = 0.0                  # its block on the sheet
    y: float = 0.0


def default_layers() -> List[Layer]:
    """Signal / GND / signal / GND, 4 layers: microstrip on the top, stripline on In2.Cu."""
    return [Layer("cu", 0.035, "signal"),
            Layer("diel", 0.2, material="FR4", er=4.2, tand=0.02),
            Layer("cu", 0.0175, "plane"),
            Layer("diel", 1.0, material="FR4", er=4.2, tand=0.02),
            Layer("cu", 0.0175, "signal"),
            Layer("diel", 0.2, material="FR4", er=4.2, tand=0.02),
            Layer("cu", 0.035, "plane")]


def stackup_of_layers(n_copper: int) -> List[Layer]:
    """A stack of ``n_copper`` copper layers (signal top and bottom, planes between them
    alternating with signals), with FR4 between: the default for a new count."""
    if n_copper < 2:
        raise ValueError("a stackup needs at least two copper layers")
    out: List[Layer] = []
    for i in range(n_copper):
        outer = i in (0, n_copper - 1)
        out.append(Layer("cu", 0.035 if outer else 0.0175, "plane" if i % 2 else "signal"))
        if i < n_copper - 1:
            # Thin prepreg next to an outer copper, the core between the inner ones.
            thin = i == 0 or i == n_copper - 2
            out.append(Layer("diel", 0.2 if thin else 1.0))
    return out


# ------------------------------------------------------------------------ pins

def local_pins(kind: str, params: Dict[str, Any]) -> List[Tuple[float, float]]:
    """A part's pins in its own frame (signal flowing left to right), before rotation."""
    if kind == "tx":
        return [(3.0, -1.0), (3.0, 1.0)] if _pins(params) == 2 else [(3.0, 0.0)]
    if kind == "rx":
        return [(-3.0, -1.0), (-3.0, 1.0)] if _pins(params) == 2 else [(-3.0, 0.0)]
    if kind == "tline":
        return [(-3.0, 0.0), (3.0, 0.0)]
    if kind == "cline":
        # 1 and 2 on the left (top line, bottom line), 3 and 4 on the right.
        return [(-3.0, -1.0), (-3.0, 1.0), (3.0, -1.0), (3.0, 1.0)]
    if kind in ("via",) + SERIES:
        return [(-2.0, 0.0), (2.0, 0.0)]
    if kind in SHUNT:
        return [(0.0, -2.0)]                # on the line above it; GND below
    return []


def _pins(params) -> int:
    return int(params.get("pins", 2))


#: The pin a signal leaves by, for the pin it came in by.
THROUGH = {"tline": {0: 1, 1: 0}, "via": {0: 1, 1: 0}, "r": {0: 1, 1: 0},
           "c": {0: 1, 1: 0}, "l": {0: 1, 1: 0}, "cline": {0: 2, 2: 0, 1: 3, 3: 1}}


def rotate(x: float, y: float, rot: int) -> Tuple[float, float]:
    """(x, y) turned ``rot`` degrees clockwise on the sheet (y down)."""
    r = rot % 360
    if r == 90:
        return (-y, x)
    if r == 180:
        return (-x, -y)
    if r == 270:
        return (y, -x)
    return (x, y)


def pin_points(part: Part) -> List[Tuple[float, float]]:
    """The part's pins on the sheet, in order."""
    params = {**DEFAULTS.get(part.kind, {}), **part.params}
    out = []
    for lx, ly in local_pins(part.kind, params):
        dx, dy = rotate(lx, ly, part.rot)
        out.append((round(part.x + dx, 4), round(part.y + dy, 4)))
    return out


def pin_label(part: Part, index: int) -> str:
    """The pin's name: P or N for a differential driver or receiver, else its number."""
    if part.kind in ("tx", "rx") and int(part.p("pins")) == 2:
        return ("P", "N")[index]
    return str(index + 1)


def snap(v: float) -> float:
    return round(round(v / GRID) * GRID, 6)


# ------------------------------------------------------------------------ netlist

PinRef = Tuple[str, int]               # (part ref, pin index)


@dataclass
class Netlist:
    """What the wires join: nets of pins, and what to mark on the drawing."""
    nets: List[List[PinRef]]                       # each net's pins
    net_of: Dict[PinRef, int]                      # pin -> index into nets
    junctions: List[Tuple[float, float]]           # where three or more things meet
    open_pins: List[PinRef]                        # pins nothing joins
    dangling: List[Tuple[float, float]]            # wire ends that join nothing


def _k(x: float, y: float) -> Tuple[int, int]:
    return (round(x * 1000), round(y * 1000))


def _on_run(p, a, b) -> bool:
    """Whether p lies on the segment a–b, strictly between its ends."""
    (px, py), (ax, ay), (bx, by) = p, a, b
    if abs((bx - ax) * (py - ay) - (by - ay) * (px - ax)) > 1e-6:
        return False
    if not (min(ax, bx) - 1e-6 <= px <= max(ax, bx) + 1e-6
            and min(ay, by) - 1e-6 <= py <= max(ay, by) + 1e-6):
        return False
    return _k(*p) != _k(*a) and _k(*p) != _k(*b)


def netlist(sch: "Schematic") -> Netlist:
    parent: Dict[Tuple[int, int], Tuple[int, int]] = {}

    def find(k):
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    segs = []
    degree: Dict[Tuple[int, int], int] = {}
    for w in sch.wires:
        pts = [(float(x), float(y)) for x, y in w.points]
        for p in pts:
            find(_k(*p))
        for a, b in zip(pts, pts[1:]):
            if _k(*a) != _k(*b):
                union(_k(*a), _k(*b))
                segs.append((a, b))
        if len(pts) >= 2:
            for e in (pts[0], pts[-1]):
                degree[_k(*e)] = degree.get(_k(*e), 0) + 1
        for c in pts[1:-1]:
            degree[_k(*c)] = degree.get(_k(*c), 0) + 2

    pins: List[Tuple[PinRef, Tuple[float, float]]] = []
    for part in sch.parts:
        for i, pt in enumerate(pin_points(part)):
            pins.append(((part.ref, i), pt))
            find(_k(*pt))
            degree[_k(*pt)] = degree.get(_k(*pt), 0) + 1

    # A wire end, wire corner or pin on another wire's run joins it there (a T).
    tees: Dict[Tuple[int, int], int] = {}
    points = {(float(x), float(y)) for w in sch.wires for x, y in w.points}
    points |= {pt for _, pt in pins}
    for p in points:
        for a, b in segs:
            if _on_run(p, a, b):
                union(_k(*p), _k(*a))
                tees[_k(*p)] = tees.get(_k(*p), 0) + 2

    groups: Dict[Tuple[int, int], List[PinRef]] = {}
    for ref, pt in pins:
        groups.setdefault(find(_k(*pt)), []).append(ref)
    nets = list(groups.values())
    net_of = {ref: i for i, refs in enumerate(nets) for ref in refs}

    size: Dict[Tuple[int, int], int] = {}
    for k in list(parent):
        size[find(k)] = size.get(find(k), 0) + 1
    open_pins = [ref for ref, pt in pins
                 if len(groups[find(_k(*pt))]) == 1 and size[find(_k(*pt))] == 1]

    junctions = []
    for k in set(degree) | set(tees):
        if degree.get(k, 0) + tees.get(k, 0) >= 3:
            junctions.append((k[0] / 1000, k[1] / 1000))
    dangling = []
    for w in sch.wires:
        if len(w.points) < 2:
            continue
        for e in (w.points[0], w.points[-1]):
            k = _k(*e)
            if degree.get(k, 0) + tees.get(k, 0) <= 1:
                dangling.append((float(e[0]), float(e[1])))
    return Netlist(nets, net_of, sorted(junctions), open_pins, dangling)


# ------------------------------------------------------------------------ schematic

@dataclass
class Schematic:
    name: str = "untitled"
    layers: List[Layer] = field(default_factory=default_layers)
    parts: List[Part] = field(default_factory=list)
    wires: List[Wire] = field(default_factory=list)
    channels: List[ChannelSpec] = field(default_factory=list)
    subst_pos: List[float] = field(default_factory=lambda: [0.0, -14.0])
    #: The solver's settings changed from their defaults (:class:`kipi_si.si.model.SISettings`).
    si: Dict[str, Any] = field(default_factory=dict)
    #: The layout as edited by hand (:func:`kipi_si.schematic.layout.to_dict`); None while
    #: the layout is the one the schematic lays out.
    layout: Optional[dict] = None

    # ------------------------------------------------------------ queries
    def copper_names(self) -> List[str]:
        """The copper layers' canonical names, top to bottom."""
        n = sum(1 for layer in self.layers if layer.kind == "cu")
        return [canonical_name(copper_id(i, n)) for i in range(n)]

    def copper_roles(self) -> Dict[str, str]:
        roles = [layer.role for layer in self.layers if layer.kind == "cu"]
        return dict(zip(self.copper_names(), roles))

    def signal_layers(self) -> List[str]:
        return [n for n, r in self.copper_roles().items() if r == "signal"]

    def is_outer(self, layer: str) -> bool:
        names = self.copper_names()
        return bool(names) and layer in (names[0], names[-1])

    def part(self, ref: str) -> Optional[Part]:
        return next((p for p in self.parts if p.ref == ref), None)

    def refs(self, kind: str) -> List[str]:
        return [p.ref for p in self.parts if p.kind == kind]

    def next_ref(self, kind: str) -> str:
        prefix = REF_PREFIX[kind]
        taken = {p.ref for p in self.parts}
        k = 1
        while f"{prefix}{k}" in taken:
            k += 1
        return f"{prefix}{k}"

    def new_part(self, kind: str, x: float, y: float, rot: int = 0, **params) -> Part:
        p = Part(self.next_ref(kind), kind, snap(x), snap(y), rot % 360,
                 {**copy.deepcopy(DEFAULTS[kind]), **params})
        self.parts.append(p)
        return p

    def channel_spot(self) -> Tuple[float, float]:
        """Where a new channel's block goes: in the row beside the stackup, in the first
        place no channel block covers."""
        sx, sy = self.subst_pos
        k = 1
        while True:
            x, y = snap(sx + CHANNEL_STEP * k), snap(sy)
            if all(abs(c.x - x) >= CHANNEL_STEP - 0.5 or abs(c.y - y) >= CHANNEL_H
                   for c in self.channels):
                return x, y
            k += 1

    def new_channel(self, diff: Optional[bool] = None) -> "ChannelSpec":
        """A channel from the first driver to the first receiver, its block placed
        beside the stackup. Its interface fits the driver: PCIe 3 for a pair, DDR4 DQ for
        one pin (``diff`` decides while there is no driver)."""
        tx, rx = self.refs("tx"), self.refs("rx")
        driver = self.part(tx[0]) if tx else None
        if driver is not None:
            diff = int(driver.p("pins")) == 2
        elif diff is None:
            diff = True
        x, y = self.channel_spot()
        spec = ChannelSpec(f"Channel {len(self.channels) + 1}", "pcie3" if diff else "ddr4_dq",
                           tx[0] if tx else "", rx[0] if rx else "", x=x, y=y)
        self.channels.append(spec)
        return spec

    # ------------------------------------------------------------ editing
    def move_parts(self, moves: Dict[str, Tuple[float, float]]) -> None:
        """Move parts to new centres; the wire ends on their pins follow, with an elbow so
        the wire stays level and upright."""
        shift: Dict[Tuple[int, int], Tuple[float, float]] = {}
        for ref, (x, y) in moves.items():
            p = self.part(ref)
            if p is None:
                continue
            old = pin_points(p)
            p.x, p.y = snap(x), snap(y)
            for (ox, oy), (nx, ny) in zip(old, pin_points(p)):
                shift[_k(ox, oy)] = (nx, ny)
        self._follow(shift)

    def rotate_part(self, ref: str, by: int = 90) -> None:
        """Turn a part ``by`` degrees clockwise about its centre; its wires follow."""
        p = self.part(ref)
        if p is None:
            return
        old = pin_points(p)
        p.rot = (p.rot + by) % 360
        self._follow({_k(*o): n for o, n in zip(old, pin_points(p))})

    def _follow(self, shift: Dict[Tuple[int, int], Tuple[float, float]]) -> None:
        """Wire ends on the points in ``shift`` go to their new places."""
        if not shift:
            return
        for w in self.wires:
            a, b = _k(*w.points[0]), _k(*w.points[-1])
            if a in shift and b in shift:
                da = (shift[a][0] - w.points[0][0], shift[a][1] - w.points[0][1])
                db = (shift[b][0] - w.points[-1][0], shift[b][1] - w.points[-1][1])
                if abs(da[0] - db[0]) < 1e-9 and abs(da[1] - db[1]) < 1e-9:
                    # Both ends move alike: the wire moves whole.
                    w.points = [[snap(x + da[0]), snap(y + da[1])] for x, y in w.points]
                    continue
            pts = [list(map(float, pt)) for pt in w.points]
            if a in shift:
                pts = _drag_end(pts[::-1], shift[a])[::-1]
            if b in shift:
                pts = _drag_end(pts, shift[b])
            w.points = _tidy(pts)

    def to_dict(self) -> dict:
        return {"format": FORMAT, "version": VERSION, "name": self.name,
                "layers": [asdict(x) for x in self.layers],
                "parts": [asdict(x) for x in self.parts],
                "wires": [asdict(x) for x in self.wires],
                "channels": [asdict(x) for x in self.channels],
                "subst_pos": list(self.subst_pos),
                **({"si": dict(self.si)} if self.si else {}),
                **({"layout": self.layout} if self.layout else {})}

    @classmethod
    def from_dict(cls, d: dict) -> "Schematic":
        if d.get("format") != FORMAT:
            raise ValueError("not a KiPI-SI schematic file")
        version = int(d.get("version", 0))
        if version > VERSION:
            raise ValueError(f"made by a newer KiPI-SI (schematic version {version})")
        if version < 2:
            raise ValueError("made by the earlier layout-style schematic editor, whose "
                             "drawings this one does not read: draw the link again "
                             "(File ▸ New example shows one)")

        def make(kind, items):
            known = {f.name for f in fields(kind)}
            return [kind(**{k: v for k, v in x.items() if k in known}) for x in items]

        parts = make(Part, d.get("parts", []))
        for p in parts:
            p.params = {**copy.deepcopy(DEFAULTS.get(p.kind, {})), **(p.params or {})}
        return cls(name=d.get("name", "untitled"),
                   layers=make(Layer, d.get("layers", [])),
                   parts=parts,
                   wires=make(Wire, d.get("wires", [])),
                   channels=make(ChannelSpec, d.get("channels", [])),
                   subst_pos=list(d.get("subst_pos", [0.0, -14.0])),
                   si=dict(d.get("si") or {}),
                   layout=d.get("layout") or None)

    def copy(self) -> "Schematic":
        return Schematic.from_dict(self.to_dict())

    def save(self, path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path) -> "Schematic":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _drag_end(pts: List[List[float]], new: Tuple[float, float]) -> List[List[float]]:
    """``pts`` with its last point moved to ``new``, the run before it kept level or
    upright by moving the corner before it, or by adding one."""
    nx, ny = new
    if len(pts) >= 3:
        a, b = pts[-3], pts[-2]
        if abs(b[1] - pts[-1][1]) < 1e-9 and abs(a[0] - b[0]) < 1e-9:   # ...| then —
            b[1] = ny
        elif abs(b[0] - pts[-1][0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9:  # ...— then |
            b[0] = nx
        else:
            pts.insert(-1, [pts[-2][0], ny] if abs(b[1] - pts[-1][1]) < 1e-9 else [nx, b[1]])
        pts[-1] = [nx, ny]
        return pts
    a = pts[0]
    if abs(a[0] - nx) < 1e-9 or abs(a[1] - ny) < 1e-9:
        return [a, [nx, ny]]
    level = abs(a[1] - pts[-1][1]) < 1e-9
    mid = [(a[0] + nx) / 2, a[1]] if level else [a[0], (a[1] + ny) / 2]
    mid = [snap(mid[0]), snap(mid[1])]
    if level:
        return [a, mid, [mid[0], ny], [nx, ny]]
    return [a, mid, [nx, mid[1]], [nx, ny]]


def _tidy(pts: List[List[float]]) -> List[List[float]]:
    """Without repeated points or corners on a straight run."""
    out: List[List[float]] = []
    for p in pts:
        if out and _k(*out[-1]) == _k(*p):
            continue
        out.append([snap(p[0]), snap(p[1])])
    i = 1
    while i < len(out) - 1:
        a, b, c = out[i - 1], out[i], out[i + 1]
        if (abs(a[0] - b[0]) < 1e-9 and abs(b[0] - c[0]) < 1e-9) or \
                (abs(a[1] - b[1]) < 1e-9 and abs(b[1] - c[1]) < 1e-9):
            del out[i]
        else:
            i += 1
    return out


def copper_id(index: int, n_layers: int) -> int:
    """KiCad's layer id for copper ``index`` (0 = top) of ``n_layers``."""
    if index == 0:
        return F_CU
    if index == n_layers - 1:
        return B_CU
    return inner_cu(index)


# ------------------------------------------------------------------------ example

def example() -> Schematic:
    """A PCIe Gen 3 link: TX1, a microstrip breakout, AC-coupling capacitors, a via pair
    down to a 40 mm stripline on In2.Cu, back up, and into RX1."""
    s = Schematic(name="Example: PCIe Gen 3 AC-coupled link")
    tx = s.new_part("tx", 0, 0, pins=2, vcc_v=0.85, r_out_ohm=42.5, c_pf=0.5)
    ms = {"layer": "F.Cu", "w_mm": 0.3, "s_mm": 0.15, "l_mm": 8.0}
    cl1 = s.new_part("cline", 8, 0, **ms)
    c1 = s.new_part("c", 15, -1, value="220n")
    c2 = s.new_part("c", 15, 1, value="220n")
    c1.label_dx, c1.label_dy = -1.5, -4.2
    c2.label_dx, c2.label_dy = -1.5, 1.4
    cl2 = s.new_part("cline", 22, 0, **{**ms, "l_mm": 4.0})
    v1 = s.new_part("via", 29, -1, from_layer="F.Cu", to_layer="In2.Cu")
    v2 = s.new_part("via", 29, 1, from_layer="F.Cu", to_layer="In2.Cu")
    v1.label_dx, v1.label_dy = -2.5, -5.4
    v2.label_dx, v2.label_dy = -2.5, 1.6
    sl = s.new_part("cline", 36, 0, layer="In2.Cu", w_mm=0.23, s_mm=0.2, l_mm=40.0)
    v3 = s.new_part("via", 43, -1, from_layer="In2.Cu", to_layer="F.Cu")
    v4 = s.new_part("via", 43, 1, from_layer="In2.Cu", to_layer="F.Cu")
    v3.label_dx, v3.label_dy = -2.5, -5.4
    v4.label_dx, v4.label_dy = -2.5, 1.6
    cl3 = s.new_part("cline", 50, 0, **{**ms, "l_mm": 6.0})
    rx = s.new_part("rx", 58, 0, pins=2, vcc_v=0.85, c_pf=0.5)

    def join(a: Part, ai: int, b: Part, bi: int):
        pa, pb = pin_points(a)[ai], pin_points(b)[bi]
        s.wires.append(Wire([list(pa), list(pb)]))

    for (a, ai, b, bi) in ((tx, 0, cl1, 0), (tx, 1, cl1, 1), (cl1, 2, c1, 0), (cl1, 3, c2, 0),
                           (c1, 1, cl2, 0), (c2, 1, cl2, 1), (cl2, 2, v1, 0), (cl2, 3, v2, 0),
                           (v1, 1, sl, 0), (v2, 1, sl, 1), (sl, 2, v3, 0), (sl, 3, v4, 0),
                           (v3, 1, cl3, 0), (v4, 1, cl3, 1), (cl3, 2, rx, 0), (cl3, 3, rx, 1)):
        join(a, ai, b, bi)
    s.channels = [ChannelSpec("PCIe Gen 3 link", "pcie3", "TX1", "RX1", x=40.0, y=-14.0)]
    return s
