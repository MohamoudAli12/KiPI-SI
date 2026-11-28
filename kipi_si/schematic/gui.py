"""The schematic editor window (experimental): draw a channel the way circuit SI tools do
(a driver, transmission lines, coupled lines, vias, series parts and a receiver, joined by
ideal wires), set its stackup and channels, simulate it with the board engine, edit the
board it lays out (the Layout tab) and simulate again, and compare the runs' results.

Keys: S select · T driver · E receiver · M line · K coupled line · V via · R, C, L series
parts · W wire · H SI channel. Space turns the part being placed or the selection; Esc
ends a tool. Wire: click a pin, click corners, click a pin or wire to finish (or
double-click, Enter). Ctrl+Z undoes, Ctrl+C / Ctrl+X / Ctrl+V copy, cut and paste parts
(with the wires between them), Ctrl+D duplicates, Delete removes. The wheel zooms, a
right- or middle-button drag pans the sheet anywhere, a right click opens a menu, Ctrl+0
(or the Fit button) fits. A new channel's block goes beside the stackup. F5 simulates.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from qtpy.QtCore import QPointF, QRectF, QSize, Qt, QThread, QTimer, Signal
from qtpy.QtGui import (QAction, QBrush, QColor, QFont, QFontMetricsF, QIcon, QKeySequence,
                        QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap, QTransform)
from qtpy.QtWidgets import (QActionGroup, QApplication, QCheckBox, QComboBox, QDockWidget,
                            QDoubleSpinBox, QFileDialog, QFormLayout, QGraphicsItem,
                            QGraphicsPathItem, QGraphicsScene, QGraphicsView, QHBoxLayout,
                            QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
                            QPlainTextEdit,
                            QPushButton, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
                            QToolBar, QVBoxLayout, QWidget)

from kipi_si.core.progress import ProgressReporter
from kipi_si.core.model.layers import canonical_name
from kipi_si.schematic import model as M
from kipi_si.schematic import symbols as S
from kipi_si.schematic.build import Built, SchematicError, build, line_impedance
from kipi_si.schematic.run import solve
from kipi_si.gui.theme import SOLVE_BUTTON_STYLE
from kipi_si.schematic import layout as L
from kipi_si.schematic.layout_gui import LayoutEditor
from kipi_si.si.model import settings_from_dict
from kipi_si.si.protocols import PROTOCOLS

PX_PER_UNIT = 16.0
SHEET = 5000.0                    # the sheet reaches this far each way (grid units)
#: The copied parts and wires, shared by the schematic windows. Not the system clipboard:
#: a QMimeData handed to it is freed twice when the app ends (a crash at exit).
_CLIP: Optional[dict] = None
TITLE = "KiPI-SI Schematic (experimental)"
#: The Simulate button: the solve button's green, bigger.
SIM_BUTTON_STYLE = SOLVE_BUTTON_STYLE.replace("padding: 6px 14px;",
                                              "padding: 8px 22px; font-size: 14pt;")
KIND_NAMES = {"tx": "Driver (Tx)", "rx": "Receiver (Rx)", "tline": "Transmission line",
              "cline": "Coupled lines", "via": "Via", "r": "Series resistor",
              "c": "Series capacitor", "l": "Series inductor", "rsh": "Resistor to GND",
              "csh": "Capacitor to GND", "lsh": "Inductor to GND"}

LIGHT = {"bg": "#ffffff", "grid": "#c9ced8", "line": "#1f3566", "body": "#ffffff",
         "tx": "#e4efff", "rx": "#fff0de", "copper": "#e8a23a", "plane": "#7d8796",
         "glyph": "#2f6fd0", "wire": "#0b7a3e", "pin": "#d6303a", "title": "#6b7280",
         "ref": "#111827", "param": "#1f4fb4", "sel": "#ff9f1c", "block": "#f6f8fb",
         "block_edge": "#1f3566", "diel": "#cfe8c9", "cu_sig": "#e8a23a", "cu_plane": "#9aa3ad"}
DARK = {"bg": "#16181d", "grid": "#343944", "line": "#b9c7e6", "body": "#1d2129",
        "tx": "#1b2a40", "rx": "#3a2a18", "copper": "#c98a2e", "plane": "#7d8796",
        "glyph": "#6aa5ff", "wire": "#43c47a", "pin": "#ff5a63", "title": "#9aa3ad",
        "ref": "#eef1f6", "param": "#86b4ff", "sel": "#ffb347", "block": "#1d2129",
        "block_edge": "#8fa3c9", "diel": "#2f4a33", "cu_sig": "#c98a2e", "cu_plane": "#6b7380"}


def _font(pt=10.0, bold=False) -> QFont:
    f = QFont()
    f.setPointSizeF(pt)
    f.setBold(bold)
    return f


def _text(painter: QPainter, x: float, y: float, text: str, height: float, color,
          bold=False, align="left"):
    """``text`` ``height`` units tall with its top-left (or centre, or right) at (x, y)."""
    font = _font(10, bold)
    fm = QFontMetricsF(font)
    k = height / fm.height()
    painter.save()
    painter.setFont(font)
    painter.setPen(QColor(color))
    w = fm.horizontalAdvance(text) * k
    dx = {"left": 0, "centre": -w / 2, "right": -w}[align]
    painter.translate(x + dx, y)
    painter.scale(k, k)
    painter.drawText(QPointF(0, fm.ascent()), text)
    painter.restore()


def _text_width(text: str, height: float, bold=False) -> float:
    fm = QFontMetricsF(_font(10, bold))
    return fm.horizontalAdvance(text) * height / fm.height()


# ---------------------------------------------------------------------------- items

class PartItem(QGraphicsItem):
    """A part: its symbol, open pins, and its text (a child you can drag)."""

    def __init__(self, canvas: "Canvas", part: M.Part, ghost=False):
        super().__init__()
        self.canvas = canvas
        self.part = part
        self.ghost = ghost
        outer = canvas.sch.is_outer(part.p("layer")) if part.kind in ("tline", "cline") else True
        self.shapes = S.shapes(part, outer)
        self.body = S.body_bounds(part)
        self.open = set()
        self.setPos(part.x, part.y)
        if ghost:
            self.setOpacity(0.55)
            self.setZValue(10)
        else:
            self.setFlags(QGraphicsItem.ItemIsSelectable | QGraphicsItem.ItemIsMovable
                          | QGraphicsItem.ItemSendsGeometryChanges)
            self.setData(0, ("part", part.ref))
            self.setToolTip(f"{part.ref}: {KIND_NAMES.get(part.kind, part.kind)}")
            self.setZValue(2)
        self.label = LabelItem(self, S.label_lines(part, canvas.sch))
        dx, dy = (part.label_dx, part.label_dy) if part.label_dx is not None \
            else S.default_label_pos(part)
        self.label.setPos(dx, dy)

    def boundingRect(self) -> QRectF:
        return self.body.adjusted(-0.3, -0.3, 0.3, 0.3)

    def shape(self) -> QPainterPath:
        p = QPainterPath()
        p.addRect(self.body.adjusted(-0.15, -0.15, 0.15, 0.15))
        return p

    def paint(self, painter: QPainter, option, widget=None):
        c = self.canvas.ink
        if self.isSelected():
            sel = QColor(c["sel"])
            sel.setAlpha(60)
            painter.fillRect(self.body.adjusted(-0.25, -0.25, 0.25, 0.25), sel)
            pen = QPen(QColor(c["sel"]), 1.2, Qt.DashLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(self.body.adjusted(-0.25, -0.25, 0.25, 0.25))
        for path, role in self.shapes:
            if role == S.PLANE:
                pen = QPen(QColor(c["plane"]), 1.0, Qt.DashLine)
            elif role == S.GLYPH:
                pen = QPen(QColor(c["glyph"]), 1.3)
            else:
                pen = QPen(QColor(c["line"]), 1.6)
            pen.setCosmetic(True)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            fill = {S.BODY: c["body"], S.TX: c["tx"], S.RX: c["rx"], S.COPPER: c["copper"]}
            painter.setBrush(QColor(fill[role]) if role in fill else Qt.NoBrush)
            painter.drawPath(path)
        for x, y, name in S.pin_texts(self.part):
            _text(painter, x, y - 0.42, name, 0.75, c["title"], bold=True, align="centre")
        for i, (px, py) in enumerate(M.pin_points(self.part)):
            if (self.part.ref, i) in self.open:
                r = QRectF(px - self.part.x - 0.22, py - self.part.y - 0.22, 0.44, 0.44)
                pen = QPen(QColor(c["pin"]), 1.4)
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(r)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionChange and not self.ghost:
            return QPointF(M.snap(value.x()), M.snap(value.y()))
        if change == QGraphicsItem.ItemPositionHasChanged and not self.ghost:
            self.canvas.dragging()
        return super().itemChange(change, value)

    def mouseDoubleClickEvent(self, event):
        self.canvas.opened.emit(("part", self.part.ref))


class LabelItem(QGraphicsItem):
    """A part's text: kind, name and parameters, one a line; drag it to move it."""
    H = {"title": 0.8, "ref": 0.9, "param": 0.8}

    def __init__(self, parent: PartItem, lines):
        super().__init__(parent)
        self.owner = parent
        self.lines = lines
        self.step = 1.0
        w = max((_text_width(t, self.H[s], s == "ref") for t, s in lines), default=1.0)
        self._rect = QRectF(-0.1, -0.1, w + 0.2, self.step * len(lines) + 0.1)
        if not parent.ghost:
            self.setFlags(QGraphicsItem.ItemIsMovable | QGraphicsItem.ItemSendsGeometryChanges)
            self.setCursor(Qt.OpenHandCursor)
            self.setToolTip("Drag to move the text")

    def boundingRect(self) -> QRectF:
        return self._rect

    def paint(self, painter, option, widget=None):
        c = self.owner.canvas.ink
        y = 0.0
        for text, style in self.lines:
            color = {"title": c["title"], "ref": c["ref"], "param": c["param"]}[style]
            _text(painter, 0, y, text, self.H[style], color, bold=(style == "ref"))
            y += self.step

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionChange:
            return QPointF(round(value.x() * 4) / 4, round(value.y() * 4) / 4)
        return super().itemChange(change, value)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self.owner.canvas.label_moved(self.owner.part.ref, self.pos().x(), self.pos().y())


class WireItem(QGraphicsPathItem):
    def __init__(self, canvas: "Canvas", index: int, points):
        path = QPainterPath()
        path.moveTo(*points[0])
        for x, y in points[1:]:
            path.lineTo(x, y)
        super().__init__(path)
        self.canvas = canvas
        self.setData(0, ("wire", index))
        self.setFlags(QGraphicsItem.ItemIsSelectable)
        self.setZValue(1)

    def shape(self) -> QPainterPath:
        s = QPainterPathStroker()
        s.setWidth(0.5)
        return s.createStroke(self.path())

    def paint(self, painter, option, widget=None):
        c = self.canvas.ink
        pen = QPen(QColor(c["sel"] if self.isSelected() else c["wire"]),
                   3.0 if self.isSelected() else 2.2)
        pen.setCosmetic(True)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.drawPath(self.path())


class BlockItem(QGraphicsItem):
    """A block on the sheet that is not a part: the stackup, or an SI channel."""

    def __init__(self, canvas: "Canvas", key, x: float, y: float):
        super().__init__()
        self.canvas = canvas
        self.key = key
        self.setData(0, key)
        self.setPos(x, y)
        self.setFlags(QGraphicsItem.ItemIsSelectable | QGraphicsItem.ItemIsMovable
                      | QGraphicsItem.ItemSendsGeometryChanges)
        self.setZValue(1)
        self._rect = QRectF(0, 0, 10, 6)

    def boundingRect(self):
        return self._rect.adjusted(-0.3, -0.3, 0.3, 0.3)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionChange:
            return QPointF(M.snap(value.x()), M.snap(value.y()))
        return super().itemChange(change, value)

    def mouseDoubleClickEvent(self, event):
        self.canvas.opened.emit(self.key)

    def _frame(self, painter, title: str):
        c = self.canvas.ink
        if self.isSelected():
            sel = QColor(c["sel"])
            sel.setAlpha(60)
            painter.fillRect(self._rect.adjusted(-0.25, -0.25, 0.25, 0.25), sel)
        pen = QPen(QColor(c["sel"] if self.isSelected() else c["block_edge"]), 1.4)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(QColor(c["block"]))
        painter.drawRect(self._rect)
        band = QRectF(self._rect.left(), self._rect.top(), self._rect.width(), 1.4)
        painter.fillRect(band, QColor(c["block_edge"]))
        _text(painter, self._rect.left() + 0.4, self._rect.top() + 0.25, title, 0.9,
              c["block"], bold=True)


class StackupBlock(BlockItem):
    """The stackup, drawn as its layers (copper signal, copper plane, dielectric)."""

    def __init__(self, canvas, x, y):
        super().__init__(canvas, ("subst", 0), x, y)
        n = len(canvas.sch.layers)
        self._rect = QRectF(0, 0, 13.0, 2.4 + 0.75 * n + 0.4)
        self.setToolTip("The stackup: double-click to edit it")

    def paint(self, painter, option, widget=None):
        c = self.canvas.ink
        self._frame(painter, "STACKUP")
        names = iter(self.canvas.sch.copper_names())
        y = 1.8
        for layer in self.canvas.sch.layers:
            if layer.kind == "cu":
                name = next(names)
                col = c["cu_sig"] if layer.role == "signal" else c["cu_plane"]
                painter.fillRect(QRectF(0.4, y + 0.15, 3.4, 0.45), QColor(col))
                role = "signal" if layer.role == "signal" else "GND plane"
                _text(painter, 4.1, y, f"{name}  {role}", 0.7, c["ref"])
            else:
                painter.fillRect(QRectF(0.4, y, 3.4, 0.75), QColor(c["diel"]))
                _text(painter, 4.1, y, f"H={layer.thickness_mm:g} mm  εr={layer.er:g}  "
                      f"tanδ={layer.tand:g}", 0.65, c["param"])
            y += 0.75


class ChannelBlock(BlockItem):
    """An SI channel: its interface, driver, receiver and TDR reference."""

    def __init__(self, canvas, index: int, spec: M.ChannelSpec):
        super().__init__(canvas, ("chan", index), spec.x, spec.y)
        self.spec = spec
        self._rect = QRectF(0, 0, 13.0, 7.2)
        self.setToolTip("An SI channel: double-click to edit it")

    def paint(self, painter, option, widget=None):
        c = self.canvas.ink
        self._frame(painter, "SI CHANNEL")
        s = self.spec
        proto = PROTOCOLS.get(s.protocol)
        # An eye, as a simulation controller's icon.
        eye = QPainterPath()
        eye.moveTo(10.0, 3.6)
        eye.cubicTo(10.6, 2.3, 11.8, 2.3, 12.4, 3.6)
        eye.cubicTo(11.8, 4.9, 10.6, 4.9, 10.0, 3.6)
        pen = QPen(QColor(c["glyph"]), 1.4)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(eye)
        lines = [(s.name, "ref"),
                 (f"Interface={proto.label if proto else s.protocol}", "param"),
                 (f"Tx={s.driver or '?'}   Rx={s.receiver or '?'}", "param"),
                 (f"Zref={s.tdr_ref_ohm:g} Ω" if s.tdr_ref_ohm else "Zref=interface", "param")]
        y = 1.8
        for text, style in lines:
            _text(painter, 0.5, y, text, 0.85 if style == "ref" else 0.75,
                  c["ref"] if style == "ref" else c["param"], bold=(style == "ref"))
            y += 1.2


# ---------------------------------------------------------------------------- canvas

class Canvas(QGraphicsView):
    edited = Signal()                 # the schematic changed (the window refreshes panels)
    picked = Signal(object)           # selection key: ("part", ref), ("wire", i), ...
    opened = Signal(object)           # a part or block double-clicked
    mode_changed = Signal(str)

    def __init__(self, sch: M.Schematic, parent=None):
        super().__init__(parent)
        self.sch = sch
        self.scene_ = QGraphicsScene(self)
        self.setScene(self.scene_)
        self.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setTransform(QTransform().scale(PX_PER_UNIT, PX_PER_UNIT))
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        # A sheet far bigger than any drawing, so the view pans anywhere, not only as far
        # as the parts reach; the drag pans it, so no scroll bars.
        self.scene_.setSceneRect(-SHEET, -SHEET, 2 * SHEET, 2 * SHEET)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.dark = self.palette().window().color().lightness() < 128
        self.ink = DARK if self.dark else LIGHT
        self.mode = "select"
        self.diff = True
        self.place_rot = 0
        self.undo_stack: List[dict] = []
        self.redo_stack: List[dict] = []
        self._pending: List[List[float]] = []     # the wire being drawn, corners so far
        self._tail: List[tuple] = []              # the route to the pointer, not yet a corner
        self._hover: Optional[tuple] = None
        self._hover_hit = False
        self._rubber: Optional[QGraphicsPathItem] = None
        self._marker = None
        self._ghost: Optional[PartItem] = None
        self._ghost_at = (0.0, 0.0)
        self._wire_items: list = []
        self._sel_keys: list = []
        self._refreshing = False
        self._pan = None
        self._pan_button = None
        self._pan_moved = False
        self._drag_due = False
        self._pastes = 0
        self.scene_.selectionChanged.connect(self._on_selection)
        self.refresh()
        self.fit_schematic()

    # ------------------------------------------------------------ view
    def fit_schematic(self):
        rect = self.scene_.itemsBoundingRect().adjusted(-3, -3, 3, 3)
        if not rect.isEmpty():
            self.fitInView(rect, Qt.KeepAspectRatio)

    def drawBackground(self, painter, rect):
        c = self.ink
        painter.fillRect(rect, QColor(c["bg"]))
        scale = self.transform().m11()
        step = 1.0 if scale >= 9 else (5.0 if scale >= 2.5 else 0)
        if not step:
            return
        pen = QPen(QColor(c["grid"]), 1.5 if step == 1 else 2.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        x0 = math.floor(rect.left() / step) * step
        y0 = math.floor(rect.top() / step) * step
        pts = []
        y = y0
        while y <= rect.bottom():
            x = x0
            while x <= rect.right():
                pts.append(QPointF(x, y))
                x += step
            y += step
        painter.drawPoints(pts)

    # ------------------------------------------------------------ drawing
    def refresh(self):
        self._refreshing = True
        keep = list(self._sel_keys)
        self.scene_.clear()
        self._rubber = self._marker = self._ghost = None
        self._wire_items = []
        nl = M.netlist(self.sch)
        open_pins = set(nl.open_pins)
        self._add_wires(self.sch, nl)
        for part in self.sch.parts:
            item = PartItem(self, part)
            item.open = {pr for pr in open_pins if pr[0] == part.ref}
            self.scene_.addItem(item)
        self.scene_.addItem(StackupBlock(self, *self.sch.subst_pos))
        for i, spec in enumerate(self.sch.channels):
            self.scene_.addItem(ChannelBlock(self, i, spec))
        self._place_labels()
        for it in self.scene_.items():
            if it.data(0) in keep:
                it.setSelected(True)
        self._refreshing = False
        self._update_overlay()

    def _place_labels(self):
        """Put each part's text that was not moved by hand where it clears the other
        parts, their text and the blocks: the first of its places (see
        :func:`symbols.label_candidates`) that does, else the one that covers least."""
        parts = [it for it in self.scene_.items() if isinstance(it, PartItem)]
        parts.sort(key=lambda it: self.sch.parts.index(it.part))
        taken = [(None, it.sceneBoundingRect()) for it in self.scene_.items()
                 if isinstance(it, (StackupBlock, ChannelBlock))]
        taken += [(it, it.mapRectToScene(it.body)) for it in parts]
        auto = []
        for it in parts:
            if it.part.label_dx is None:
                auto.append(it)
            else:
                taken.append((it, it.label.sceneBoundingRect()))
        def covered(it, spot):
            box = it.label.boundingRect().translated(it.pos().x() + spot[0],
                                                     it.pos().y() + spot[1])
            out = 0.0
            for owner, t in taken:
                if owner is not it and box.intersects(t):
                    o = box.intersected(t)
                    out += max(o.width() * o.height(), 1e-6)
            return out

        def put(it, pos):
            it.label.setPos(*pos)
            taken.append((it, it.label.sceneBoundingRect()))
        # First the texts that fit in one of their four plain places, so that one slid
        # along its symbol does not take the room a neighbour's plain place needed.
        later = []
        for it in auto:
            r = it.label.boundingRect()
            spots = S.label_candidates(it.part, r.width(), r.height())
            pos = next((s for s in spots[:4] if covered(it, s) == 0.0), None)
            if pos is None:
                later.append((it, spots))
            else:
                put(it, pos)
        for it, spots in later:
            put(it, next((s for s in spots if covered(it, s) == 0.0), None)
                or min(spots, key=lambda s: covered(it, s)))

    def _add_wires(self, sch: M.Schematic, nl: M.Netlist):
        c = self.ink
        for i, w in enumerate(sch.wires):
            if len(w.points) < 2:
                continue
            item = WireItem(self, i, w.points)
            self.scene_.addItem(item)
            self._wire_items.append(item)
        for x, y in nl.junctions:
            dot = self.scene_.addEllipse(x - 0.25, y - 0.25, 0.5, 0.5, QPen(Qt.NoPen),
                                         QBrush(QColor(c["wire"])))
            dot.setZValue(1.5)
            self._wire_items.append(dot)
        for x, y in nl.dangling:
            pen = QPen(QColor(c["pin"]), 1.4)
            pen.setCosmetic(True)
            for sx in (1, -1):
                ln = self.scene_.addLine(x - 0.25, y - 0.25 * sx, x + 0.25, y + 0.25 * sx, pen)
                ln.setZValue(1.5)
                self._wire_items.append(ln)

    def dragging(self):
        """Parts being dragged: their wires follow, redrawn once the pointer's move has
        been taken (one redraw however many parts move)."""
        if self._refreshing or self._drag_due:
            return
        self._drag_due = True
        QTimer.singleShot(0, self._redraw_dragged_wires)

    def _redraw_dragged_wires(self):
        """The wires as the dragged parts leave them, drawn from a scratch copy."""
        self._drag_due = False
        if self._refreshing:
            return
        moves = self._moves()
        if not moves:
            return
        tmp = self.sch.copy()
        tmp.move_parts(moves)
        for it in self._wire_items:
            self.scene_.removeItem(it)
        self._wire_items = []
        self._add_wires(tmp, M.netlist(tmp))

    def _moves(self) -> Dict[str, Tuple[float, float]]:
        out = {}
        for it in self.scene_.items():
            if isinstance(it, PartItem) and not it.ghost:
                p = it.part
                if abs(it.pos().x() - p.x) > 1e-9 or abs(it.pos().y() - p.y) > 1e-9:
                    out[p.ref] = (it.pos().x(), it.pos().y())
        return out

    def _update_overlay(self):
        """The wire being drawn (dashed), the ring at the snap point, the part being placed."""
        for item in (self._rubber, self._marker):
            if item is not None:
                self.scene_.removeItem(item)
        self._rubber = self._marker = None
        c = self.ink
        if self.mode == "wire":
            pts = list(self._pending) + list(self._tail)
            if len(pts) >= 2:
                path = QPainterPath()
                path.moveTo(*pts[0])
                for x, y in pts[1:]:
                    path.lineTo(x, y)
                pen = QPen(QColor(c["wire"]), 1.8, Qt.DashLine)
                pen.setCosmetic(True)
                self._rubber = self.scene_.addPath(path, pen)
                self._rubber.setZValue(5)
            if self._hover is not None:
                x, y = self._hover
                pen = QPen(QColor(c["sel"] if self._hover_hit else c["title"]), 1.6)
                pen.setCosmetic(True)
                self._marker = self.scene_.addEllipse(x - 0.35, y - 0.35, 0.7, 0.7, pen)
                self._marker.setZValue(5)

    def _show_ghost(self, x: float, y: float):
        if self.mode not in M.PART_KINDS:
            return
        self._ghost_at = (x, y)
        if self._ghost is not None:
            self.scene_.removeItem(self._ghost)
        params = {"pins": 2 if self.diff else 1} if self.mode in ("tx", "rx") else {}
        part = M.Part(self.sch.next_ref(self.mode), self.mode, x, y, self.place_rot,
                      {**M.DEFAULTS[self.mode], **params})
        if self.mode == "via":
            sig = self.sch.signal_layers()
            part.params["from_layer"] = sig[0] if sig else "F.Cu"
            part.params["to_layer"] = sig[1] if len(sig) > 1 else part.params["to_layer"]
        self._ghost = PartItem(self, part, ghost=True)
        self.scene_.addItem(self._ghost)

    def _drop_ghost(self):
        if self._ghost is not None:
            self.scene_.removeItem(self._ghost)
            self._ghost = None

    # ------------------------------------------------------------ wires
    def _anchors(self) -> List[tuple]:
        out: List[tuple] = []
        for p in self.sch.parts:
            out.extend(M.pin_points(p))
        for w in self.sch.wires:
            out.extend((x, y) for x, y in w.points)
        return out

    def _target(self, raw: QPointF):
        """The point under the pointer: a pin or wire point within reach (hit), a point on
        a wire's run (hit), else the grid."""
        best, best_d = None, 0.6
        for x, y in self._anchors():
            d = math.hypot(x - raw.x(), y - raw.y())
            if d < best_d:
                best, best_d = (x, y), d
        if best is not None:
            return best, True
        gx, gy = M.snap(raw.x()), M.snap(raw.y())
        for w in self.sch.wires:
            for a, b in zip(w.points, w.points[1:]):
                if M._on_run((gx, gy), tuple(a), tuple(b)):
                    return (gx, gy), True
        return (gx, gy), False

    @staticmethod
    def _route(last: tuple, target: tuple) -> List[tuple]:
        lx, ly = last
        tx, ty = target
        if lx == tx or ly == ty:
            return [target]
        corner = (tx, ly) if abs(tx - lx) >= abs(ty - ly) else (lx, ty)
        return [corner, target]

    def _wire_hover(self, raw: QPointF):
        target, hit = self._target(raw)
        self._hover, self._hover_hit = target, hit
        self._tail = self._route(tuple(self._pending[-1]), target) if self._pending else []
        self._update_overlay()

    def _wire_click(self, raw: QPointF):
        target, hit = self._target(raw)
        if not self._pending:
            self._pending = [list(target)]
        else:
            for p in self._route(tuple(self._pending[-1]), target):
                if list(p) != self._pending[-1]:
                    self._pending.append(list(p))
            if hit and len(self._pending) >= 2:
                self.finish_wire()
                return
        self._hover, self._hover_hit = target, hit
        self._tail = []
        self._update_overlay()

    def finish_wire(self):
        pts = M._tidy([list(p) for p in self._pending])
        self._pending = []
        self._tail = []
        self._update_overlay()
        if len(pts) >= 2:
            self.checkpoint()
            self.sch.wires.append(M.Wire(pts))
            self._edit()

    # ------------------------------------------------------------ editing
    def checkpoint(self):
        """Keep the schematic as it is now, for Undo."""
        self.undo_stack.append(self.sch.to_dict())
        del self.undo_stack[:-100]
        self.redo_stack.clear()

    def _restore(self, d: dict):
        new = M.Schematic.from_dict(d)
        # The layout's edits and the solver's settings have their own Undo and form.
        new.layout, new.si = self.sch.layout, self.sch.si
        self.sch.__dict__.update(new.__dict__)
        self._sel_keys = []
        self._edit()

    def undo(self):
        if self.undo_stack:
            self.redo_stack.append(self.sch.to_dict())
            self._restore(self.undo_stack.pop())

    def redo(self):
        if self.redo_stack:
            self.undo_stack.append(self.sch.to_dict())
            self._restore(self.redo_stack.pop())

    def set_mode(self, mode: str):
        self._pending = []
        self._tail = []
        self._hover = None
        self._drop_ghost()
        self.mode = mode
        self.setDragMode(QGraphicsView.RubberBandDrag if mode == "select"
                         else QGraphicsView.NoDrag)
        self._update_overlay()
        self.setCursor(Qt.ArrowCursor if mode == "select" else Qt.CrossCursor)
        if mode in M.PART_KINDS:
            pos = self.mapToScene(self.mapFromGlobal(self.cursor().pos()))
            self._show_ghost(M.snap(pos.x()), M.snap(pos.y()))
        self.mode_changed.emit(mode)

    def _edit(self):
        self.refresh()
        self.edited.emit()

    def _on_selection(self):
        if self._refreshing:
            return
        sel = self.scene_.selectedItems()
        self._sel_keys = [it.data(0) for it in sel if it.data(0) is not None]
        self.picked.emit(self._sel_keys[0] if len(self._sel_keys) == 1 else None)

    def select_key(self, key):
        self._sel_keys = [key] if key is not None else []
        self.refresh()
        self.picked.emit(key)

    def _place(self, x: float, y: float):
        if self.mode in M.PART_KINDS:
            self.checkpoint()
            ghost = self._ghost.part if self._ghost is not None else None
            params = dict(ghost.params) if ghost else {}
            part = self.sch.new_part(self.mode, x, y, self.place_rot, **params)
            self._sel_keys = [("part", part.ref)]
        else:
            return
        self._edit()
        self.picked.emit(self._sel_keys[0])
        if self.mode in M.PART_KINDS:
            self._show_ghost(x, y)

    def delete_selected(self):
        keys = list(self._sel_keys)
        if not keys:
            return
        self.checkpoint()
        refs = {k[1] for k in keys if k[0] == "part"}
        wires = {k[1] for k in keys if k[0] == "wire"}
        chans = {k[1] for k in keys if k[0] == "chan"}
        self.sch.parts = [p for p in self.sch.parts if p.ref not in refs]
        self.sch.wires = [w for i, w in enumerate(self.sch.wires) if i not in wires]
        self.sch.channels = [c for i, c in enumerate(self.sch.channels) if i not in chans]
        self._sel_keys = []
        self._edit()
        self.picked.emit(None)

    def rotate(self):
        if self._ghost is not None:
            self.place_rot = (self.place_rot + 90) % 360
            self._show_ghost(*self._ghost_at)
            return
        refs = [k[1] for k in self._sel_keys if k[0] == "part"]
        if not refs:
            return
        self.checkpoint()
        for ref in refs:
            self.sch.rotate_part(ref)
        self._edit()

    def add_channel(self):
        """A new SI channel, its block put beside the stackup (like the stackup's, no
        click places it)."""
        self.checkpoint()
        self.sch.new_channel(self.diff)
        if self.mode != "select":
            self.set_mode("select")
        self._sel_keys = [("chan", len(self.sch.channels) - 1)]
        self._edit()
        self.picked.emit(self._sel_keys[0])
        self.opened.emit(self._sel_keys[0])
        item = next((it for it in self.scene_.items() if it.data(0) == self._sel_keys[0]), None)
        if item is not None:
            self.ensureVisible(item)

    # ------------------------------------------------------------ copy and paste
    def _clip_of_selection(self) -> Optional[dict]:
        """The selected parts, and the wires picked or running between their pins."""
        refs = [k[1] for k in self._sel_keys if k[0] == "part"]
        picked = {k[1] for k in self._sel_keys if k[0] == "wire"}
        parts = [self.sch.part(r) for r in refs if self.sch.part(r) is not None]
        if not parts:
            return None
        pins = {M._k(*pt) for p in parts for pt in M.pin_points(p)}
        wires = [w for i, w in enumerate(self.sch.wires) if len(w.points) >= 2 and (
            i in picked or (M._k(*w.points[0]) in pins and M._k(*w.points[-1]) in pins))]
        return {"parts": [asdict(p) for p in parts],
                "wires": [[list(pt) for pt in w.points] for w in wires]}

    def copy_selected(self) -> bool:
        """Copy the selection to the clipboard every schematic window here shares."""
        global _CLIP
        clip = self._clip_of_selection()
        if clip is None:
            return False
        _CLIP = json.loads(json.dumps(clip))
        self._pastes = 0
        return True

    def cut_selected(self):
        if self.copy_selected():
            self.delete_selected()

    @staticmethod
    def _clipboard() -> Optional[dict]:
        return _CLIP

    def paste(self, at: Optional[Tuple[float, float]] = None):
        """The copied parts (new names) and their wires: their top-left part at ``at``,
        else at the pointer when it is on the sheet, else a step down from the copies."""
        clip = self._clipboard()
        if not clip or not clip.get("parts"):
            return
        x0 = min(p["x"] for p in clip["parts"])
        y0 = min(p["y"] for p in clip["parts"])
        if at is None:
            local = self.mapFromGlobal(self.cursor().pos())
            if self.viewport().rect().contains(local):
                pt = self.mapToScene(local)
                at = (M.snap(pt.x()), M.snap(pt.y()))
        if at is None:
            self._pastes += 1
            dx, dy = 2.0 * self._pastes, 4.0 * self._pastes
        else:
            dx, dy = at[0] - x0, at[1] - y0
        self._paste_shifted(clip, M.snap(dx), M.snap(dy))

    def _paste_shifted(self, clip: dict, dx: float, dy: float):
        self.checkpoint()
        new = []
        for d in clip["parts"]:
            q = self.sch.new_part(d["kind"], d["x"] + dx, d["y"] + dy, d.get("rot", 0),
                                  **dict(d.get("params") or {}))
            q.label_dx, q.label_dy = d.get("label_dx"), d.get("label_dy")
            new.append(("part", q.ref))
        for pts in clip.get("wires", []):
            self.sch.wires.append(M.Wire([[M.snap(x + dx), M.snap(y + dy)] for x, y in pts]))
            new.append(("wire", len(self.sch.wires) - 1))
        self._sel_keys = new
        self._edit()
        self.picked.emit(new[0] if len(new) == 1 else None)

    def duplicate(self):
        """A copy of the selection, a step down and right of it (the clipboard is kept)."""
        clip = self._clip_of_selection()
        if clip is not None:
            self._paste_shifted(clip, 2.0, 4.0)

    def _context_menu(self, global_pos, at: Tuple[float, float]):
        has_parts = any(k[0] == "part" for k in self._sel_keys)
        menu = QMenu(self)
        for text, slot, key, on in (
                ("Copy", self.copy_selected, "Ctrl+C", has_parts),
                ("Cut", self.cut_selected, "Ctrl+X", has_parts),
                ("Paste", lambda: self.paste(at), "Ctrl+V", bool(self._clipboard())),
                ("Duplicate", self.duplicate, "Ctrl+D", has_parts),
                (None, None, None, None),
                ("Rotate", self.rotate, "Space", has_parts),
                ("Delete", self.delete_selected, "Del", bool(self._sel_keys)),
                (None, None, None, None),
                ("Fit view", self.fit_schematic, "Ctrl+0", True)):
            if text is None:
                menu.addSeparator()
                continue
            a = menu.addAction(f"{text}\t{key}")
            a.setEnabled(on)
            a.triggered.connect(lambda _c=False, s=slot: s())
        menu.exec(global_pos)

    def label_moved(self, ref: str, dx: float, dy: float):
        p = self.sch.part(ref)
        if p is None or (p.label_dx, p.label_dy) == (dx, dy):
            return
        self.checkpoint()
        p.label_dx, p.label_dy = dx, dy
        # Called from the label's own mouse handler: the redraw (which deletes it) waits
        # until that handler has returned.
        QTimer.singleShot(0, self.edited.emit)

    def _sync_moves(self):
        """Parts and blocks dragged on the sheet: their new places go to the schematic."""
        moves = self._moves()
        blocks = {}
        for it in self.scene_.items():
            if isinstance(it, BlockItem):
                kind, i = it.key
                old = self.sch.subst_pos if kind == "subst" else \
                    [self.sch.channels[i].x, self.sch.channels[i].y]
                if abs(it.pos().x() - old[0]) > 1e-9 or abs(it.pos().y() - old[1]) > 1e-9:
                    blocks[it.key] = (it.pos().x(), it.pos().y())
        if not moves and not blocks:
            return
        self.checkpoint()
        self.sch.move_parts(moves)
        for (kind, i), (x, y) in blocks.items():
            if kind == "subst":
                self.sch.subst_pos = [x, y]
            else:
                self.sch.channels[i].x, self.sch.channels[i].y = x, y
        self._edit()

    # ------------------------------------------------------------ input
    def _raw(self, event) -> QPointF:
        p = event.position().toPoint() if hasattr(event, "position") else event.pos()
        return self.mapToScene(p)

    @staticmethod
    def _at(event):
        return event.position().toPoint() if hasattr(event, "position") else event.pos()

    def mousePressEvent(self, event):
        if event.button() in (Qt.MiddleButton, Qt.RightButton) and self._pan is None:
            # The middle or right button drags the sheet; a right click that does not move
            # is a click (the menu, or ending the tool) when it is let go.
            self._pan = self._pan_start = self._at(event)
            self._pan_button = event.button()
            self._pan_moved = False
            if event.button() == Qt.MiddleButton:
                self.setCursor(Qt.ClosedHandCursor)
            return
        raw = self._raw(event)
        if event.button() == Qt.LeftButton and self.mode != "select":
            if self.mode == "wire":
                self._wire_click(raw)
            else:
                self._place(M.snap(raw.x()), M.snap(raw.y()))
            return
        super().mousePressEvent(event)

    def _right_click(self, event):
        if self.mode != "select":
            if self.mode == "wire" and self._pending:
                self.finish_wire()
            else:
                self.set_mode("select")
            return
        raw = self._raw(event)
        hit = self.itemAt(self._at(event))
        while hit is not None and hit.data(0) is None and hit.parentItem() is not None:
            hit = hit.parentItem()
        if hit is not None and hit.data(0) is not None and not hit.isSelected():
            self.scene_.clearSelection()
            hit.setSelected(True)
        gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") \
            else event.globalPos()
        self._context_menu(gp, (M.snap(raw.x()), M.snap(raw.y())))

    def mouseMoveEvent(self, event):
        if self._pan is not None:
            p = self._at(event)
            if not self._pan_moved and (p - self._pan_start).manhattanLength() < 4:
                return
            if not self._pan_moved:
                self._pan_moved = True
                self.setCursor(Qt.ClosedHandCursor)
            d = p - self._pan
            self._pan = p
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - d.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - d.y())
            return
        raw = self._raw(event)
        if self.mode == "wire":
            self._wire_hover(raw)
        elif self.mode in M.PART_KINDS:
            at = (M.snap(raw.x()), M.snap(raw.y()))
            if at != self._ghost_at or self._ghost is None:
                self._show_ghost(*at)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pan is not None and event.button() == self._pan_button:
            clicked = self._pan_button == Qt.RightButton and not self._pan_moved
            self._pan = self._pan_button = None
            self.setCursor(Qt.ArrowCursor if self.mode == "select" else Qt.CrossCursor)
            if clicked:
                self._right_click(event)
            return
        super().mouseReleaseEvent(event)
        if self.mode == "select":
            self._sync_moves()

    def mouseDoubleClickEvent(self, event):
        if self.mode == "wire":
            self.finish_wire()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        k = event.key()
        if k in (Qt.Key_Return, Qt.Key_Enter) and self.mode == "wire":
            self.finish_wire()
        elif k == Qt.Key_Escape:
            if self._pending:
                self._pending = []
                self._tail = []
                self._update_overlay()
            elif self.mode != "select":
                self.set_mode("select")
            else:
                self.scene_.clearSelection()
        elif k == Qt.Key_Backspace and self.mode == "wire" and self._pending:
            self._pending.pop()
            self._tail = []
            self._update_overlay()
        elif k in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selected()
        elif k == Qt.Key_Space:
            self.rotate()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        event.accept()                # the right button's release shows the menu

    def wheelEvent(self, event):
        f = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        s = self.transform().m11() * f
        if 1.0 <= s <= 120:
            self.scale(f, f)

    def leaveEvent(self, event):
        self._drop_ghost()
        super().leaveEvent(event)


# ---------------------------------------------------------------------------- icons

def tool_icon(kind: str, dark: bool) -> QIcon:
    """A toolbar icon: the part's own symbol."""
    c = DARK if dark else LIGHT
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(32, 32)
    if kind in M.PART_KINDS:
        part = M.Part("X", kind, 0, 0, 0, dict(M.DEFAULTS[kind]))
        shapes = S.shapes(part, kind != "tline" or True)
        box = QRectF()
        for p, _ in shapes:
            box = box.united(p.boundingRect())
        k = 56 / max(box.width(), box.height())
        painter.scale(k, k)
        painter.translate(-box.center())
        for path, role in shapes:
            pen = QPen(QColor(c["glyph"] if role == S.GLYPH else c["line"]), 2.4 / k)
            painter.setPen(pen)
            fill = {S.BODY: c["body"], S.TX: c["tx"], S.RX: c["rx"], S.COPPER: c["copper"]}
            painter.setBrush(QColor(fill[role]) if role in fill else Qt.NoBrush)
            painter.drawPath(path)
    elif kind == "wire":
        painter.setPen(QPen(QColor(c["wire"]), 5))
        painter.drawPolyline([QPointF(-24, 18), QPointF(0, 18), QPointF(0, -18), QPointF(24, -18)])
        painter.setBrush(QColor(c["wire"]))
        painter.drawEllipse(QPointF(0, 18), 5, 5)
    elif kind == "chan":
        painter.setPen(QPen(QColor(c["line"]), 3))
        painter.setBrush(QColor(c["block"]))
        painter.drawRect(QRectF(-28, -22, 56, 44))
        painter.fillRect(QRectF(-28, -22, 56, 12), QColor(c["line"]))
        eye = QPainterPath()
        eye.moveTo(-18, 8)
        eye.cubicTo(-8, -10, 8, -10, 18, 8)
        eye.cubicTo(8, 26, -8, 26, -18, 8)
        painter.setPen(QPen(QColor(c["glyph"]), 3.5))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(eye)
    elif kind == "fit":
        # Four corners closing on a box.
        pen = QPen(QColor(c["line"]), 4)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            painter.drawPolyline([QPointF(26 * sx, 12 * sy), QPointF(26 * sx, 26 * sy),
                                  QPointF(12 * sx, 26 * sy)])
        painter.setPen(QPen(QColor(c["glyph"]), 3.5))
        painter.setBrush(QColor(c["block"]))
        painter.drawRect(QRectF(-12, -9, 24, 18))
    elif kind == "select":
        arrow = QPainterPath()
        arrow.moveTo(-14, -24)
        arrow.lineTo(16, 6)
        arrow.lineTo(2, 7)
        arrow.lineTo(10, 24)
        arrow.lineTo(3, 27)
        arrow.lineTo(-5, 10)
        arrow.lineTo(-14, 19)
        arrow.closeSubpath()
        painter.setPen(QPen(QColor(c["line"]), 3))
        painter.setBrush(QColor(c["body"]))
        painter.drawPath(arrow)
    painter.end()
    return QIcon(pm)


# ---------------------------------------------------------------------------- panels

FIELDS = {
    "tx": [("pins", "Pins", "pins"),
           ("vcc_v", "Supply", ("f", 0.1, 5.0, 2, 0.05, "V")),
           ("r_out_ohm", "Output resistance", ("f", 0.1, 500.0, 1, 1.0, "Ω")),
           ("edge_ps", "Rise 20–80 % (0: interface's)", ("f", 0.0, 2000.0, 0, 5.0, "ps")),
           ("c_pf", "Pad capacitance", ("f", 0.0, 50.0, 2, 0.1, "pF"))],
    "rx": [("pins", "Pins", "pins"),
           ("open", "Unterminated (open)", "check"),
           ("r_term_ohm", "Termination (0: interface's)", ("f", 0.0, 10000.0, 1, 1.0, "Ω")),
           ("vcc_v", "Supply", ("f", 0.1, 5.0, 2, 0.05, "V")),
           ("c_pf", "Pad capacitance", ("f", 0.0, 50.0, 2, 0.1, "pF"))],
    "tline": [("layer", "Layer", "signal"),
              ("w_mm", "Width W", ("f", 0.02, 5.0, 3, 0.01, "mm")),
              ("l_mm", "Length L", ("f", 0.01, 2000.0, 2, 1.0, "mm"))],
    "cline": [("layer", "Layer", "signal"),
              ("w_mm", "Width W", ("f", 0.02, 5.0, 3, 0.01, "mm")),
              ("s_mm", "Spacing S", ("f", 0.02, 5.0, 3, 0.01, "mm")),
              ("l_mm", "Length L", ("f", 0.01, 2000.0, 2, 1.0, "mm"))],
    "via": [("from_layer", "From", "copper"), ("to_layer", "To", "copper"),
            ("drill_mm", "Drill", ("f", 0.05, 2.0, 3, 0.05, "mm")),
            ("pad_mm", "Pad", ("f", 0.1, 3.0, 3, 0.05, "mm"))],
    "r": [("value", "Resistance (33, 4k7)", "text")],
    "c": [("value", "Capacitance (100n, 1u)", "text")],
    "l": [("value", "Inductance (10n)", "text")],
    "rsh": [("value", "Resistance (50, 4k7)", "text")],
    "csh": [("value", "Capacitance (1p, 100n)", "text")],
    "lsh": [("value", "Inductance (10n)", "text")],
}

NOTES = {
    "tx": "The driver's output resistance and edge set its waveform; a differential "
          "driver needs a differential interface.",
    "rx": "Termination 0 takes the interface's. Unterminated leaves the line open at the "
          "receiver (only its pad capacitance loads it).",
    "tline": "One trace. On an outer copper it is a microstrip, on an inner one a "
             "stripline. In a pair, each leg's plain lines do not couple.",
    "cline": "A coupled pair: pins 1 and 2 on one side, 3 and 4 on the other. Both legs of "
             "a differential channel go through it.",
    "via": "A through via; the signal goes from one layer to the other.",
    "rsh": "From the line to GND: its pin joins the line (a wire to it, or another part's "
           "pin), and the line carries on past it.",
    "csh": "From the line to GND: its pin joins the line, and the line carries on past it.",
    "lsh": "From the line to GND: its pin joins the line, and the line carries on past it.",
}


class PropsPanel(QWidget):
    """The selected part's parameters, as a form: each change goes to the schematic."""
    edited = Signal()

    def __init__(self, canvas: Canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self._key = None
        self._loading = False
        self._shown = None                # (ref, kind, layers) the form was built for
        self._inputs: Dict[str, QWidget] = {}
        self._lay = QVBoxLayout(self)
        self.head = QLabel()
        self.head.setStyleSheet("font-weight: bold; font-size: 13px;")
        self._lay.addWidget(self.head)
        self.form_host = QWidget()
        self.form = QFormLayout(self.form_host)
        self._lay.addWidget(self.form_host)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self._lay.addWidget(self.note)
        self.z_btn = QPushButton("Calculate impedance")
        self.z_btn.setToolTip("Field-solve this line's cross-section on the stackup")
        self.z_btn.clicked.connect(self._calc_z)
        self._lay.addWidget(self.z_btn)
        self.z_out = QLabel()
        self.z_out.setStyleSheet("font-size: 13px;")
        self._lay.addWidget(self.z_out)
        self._lay.addStretch(1)
        self.show_key(None)

    @property
    def sch(self) -> M.Schematic:
        return self.canvas.sch

    def show_key(self, key):
        """Build the form for ``key``. The old form is let go with deleteLater, never
        deleted outright: this can run while one of its own fields is mid-signal."""
        self._key = key
        self._loading = True
        try:
            old = self.form_host
            self.form_host = QWidget()
            self.form = QFormLayout(self.form_host)
            self._lay.replaceWidget(old, self.form_host)
            old.hide()
            old.deleteLater()
            self._inputs = {}
            self._shown = None
            self.z_btn.hide()
            self.z_out.clear()
            self.note.clear()
            part = self.sch.part(key[1]) if key and key[0] == "part" else None
            if part is None:
                self.head.setText("Nothing selected")
                self.note.setText("Pick a part to set its parameters. Double-click the stackup "
                                  "or a channel block to edit it.\n\nPlace parts from the "
                                  "toolbar (Space turns them), and join their pins with wires "
                                  "(W).")
                return
            self.head.setText(f"{part.ref}: {KIND_NAMES.get(part.kind, part.kind)}  "
                              f"({S.title(part, self.sch)})")
            ref = QLineEdit(part.ref)
            ref.editingFinished.connect(lambda w=ref: self._rename(w.text().strip()))
            self.form.addRow("Name", ref)
            rot = QComboBox()
            for a in (0, 90, 180, 270):
                rot.addItem(f"{a}°", a)
            rot.setCurrentIndex(rot.findData(part.rot % 360))
            rot.currentIndexChanged.connect(lambda _i, w=rot: self._set_rot(w.currentData()))
            self.form.addRow("Rotation", rot)
            self._inputs = {"ref": ref, "rot": rot}
            for key_, label, spec in FIELDS.get(part.kind, []):
                w = self._widget(part, key_, spec)
                self._inputs[key_] = w
                self.form.addRow(label, w)
            self.note.setText(NOTES.get(part.kind, ""))
            if part.kind in ("tline", "cline"):
                self.z_btn.show()
            self._shown = (part.ref, part.kind, tuple(self.sch.copper_names()),
                           tuple(self.sch.signal_layers()))
        finally:
            self._loading = False

    def _widget(self, part: M.Part, key: str, spec):
        val = part.p(key)
        if spec == "pins":
            w = QComboBox()
            w.addItem("Differential (P and N)", 2)
            w.addItem("Single-ended", 1)
            w.setCurrentIndex(w.findData(int(val)))
            w.currentIndexChanged.connect(lambda _i: self._set(key, w.currentData()))
            return w
        if spec in ("signal", "copper"):
            w = QComboBox()
            names = self.sch.signal_layers() if spec == "signal" else self.sch.copper_names()
            w.addItems(names)
            if val not in names:
                w.addItem(val)
            w.setCurrentText(val)
            w.currentTextChanged.connect(lambda t: self._set(key, t))
            return w
        if spec == "check":
            w = QCheckBox()
            w.setChecked(bool(val))
            w.toggled.connect(lambda on: self._set(key, bool(on)))
            return w
        if spec == "text":
            w = QLineEdit(str(val))
            w.editingFinished.connect(lambda: self._set(key, w.text().strip()))
            return w
        _, lo, hi, dec, step, unit = spec
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(dec)
        w.setSingleStep(step)
        w.setSuffix(" " + unit)
        w.setValue(float(val))
        w.setKeyboardTracking(False)
        w.valueChanged.connect(lambda v: self._set(key, v))
        return w

    def reload(self):
        """Show the schematic's values again: in the same fields when the same part is
        shown (so the field being edited keeps its focus), else in a new form."""
        part = self.sch.part(self._key[1]) if self._key and self._key[0] == "part" else None
        if part is None or self._shown != (part.ref, part.kind, tuple(self.sch.copper_names()),
                                           tuple(self.sch.signal_layers())):
            self.show_key(self._key)
            return
        self._loading = True
        try:
            self.head.setText(f"{part.ref}: {KIND_NAMES.get(part.kind, part.kind)}  "
                              f"({S.title(part, self.sch)})")
            for key, w in self._inputs.items():
                w.blockSignals(True)
                try:
                    if key == "ref":
                        w.setText(part.ref)
                    elif key == "rot":
                        w.setCurrentIndex(w.findData(part.rot % 360))
                    elif isinstance(w, QDoubleSpinBox):
                        w.setValue(float(part.p(key)))
                    elif isinstance(w, QLineEdit):
                        w.setText(str(part.p(key)))
                    elif isinstance(w, QComboBox) and key == "pins":
                        w.setCurrentIndex(w.findData(int(part.p(key))))
                    elif isinstance(w, QComboBox):
                        w.setCurrentText(str(part.p(key)))
                finally:
                    w.blockSignals(False)
        finally:
            self._loading = False

    def _part(self) -> Optional[M.Part]:
        if self._loading or self._key is None or self._key[0] != "part":
            return None
        return self.sch.part(self._key[1])

    def _set(self, key, value):
        part = self._part()
        if part is None or part.params.get(key) == value:
            return
        self.canvas.checkpoint()
        old = M.pin_points(part)
        part.params[key] = value
        if key == "pins":                    # its pins move: the wires on them follow
            new = M.pin_points(part)
            self.sch._follow({M._k(*o): n for o, n in zip(old, new)})
        self.z_out.clear()
        self.edited.emit()

    def _set_rot(self, rot):
        part = self._part()
        if part is None or part.rot == rot:
            return
        self.canvas.checkpoint()
        self.sch.rotate_part(part.ref, (rot - part.rot) % 360)
        self.edited.emit()

    def _rename(self, new: str):
        part = self._part()
        if part is None or not new or new == part.ref:
            return
        if self.sch.part(new) is not None:
            self.note.setText(f"{new} is already a part's name")
            return
        self.canvas.checkpoint()
        for ch in self.sch.channels:
            if ch.driver == part.ref:
                ch.driver = new
            if ch.receiver == part.ref:
                ch.receiver = new
        part.ref = new
        self._key = ("part", new)
        if self._shown is not None:           # the same form, under its new name
            self._shown = (new,) + self._shown[1:]
        self.canvas._sel_keys = [self._key]
        self.edited.emit()

    def _calc_z(self):
        part = self.sch.part(self._key[1]) if self._key else None
        if part is None:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            z0, zd = line_impedance(self.sch, part)
        except Exception as e:                # the stackup or layer may not be solvable yet
            self.z_out.setText(f"Cannot solve it: {e}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        text = f"Z0 = {z0:.1f} Ω"
        if zd is not None:
            text = f"Zdiff = {zd:.1f} Ω   (Z0 of a leg {z0:.1f} Ω)"
        self.z_out.setText(text)


class ChannelsPanel(QWidget):
    """The channels: an interface and a driver and a receiver for each."""
    edited = Signal()

    def __init__(self, canvas: Canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self._loading = False
        lay = QVBoxLayout(self)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Name", "Interface", "Driver", "Receiver",
                                              "TDR ref (Ω)"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.itemChanged.connect(self._renamed)
        lay.addWidget(self.table)
        row = QHBoxLayout()
        self.btn_add = QPushButton("Add channel")
        self.btn_add.clicked.connect(self._add)
        self.btn_del = QPushButton("Remove")
        self.btn_del.clicked.connect(self._remove)
        row.addWidget(self.btn_add)
        row.addWidget(self.btn_del)
        lay.addLayout(row)
        note = QLabel("Each channel is a block on the sheet too (double-click it to come "
                      "here). A channel runs from its driver to its receiver along the wires.")
        note.setWordWrap(True)
        lay.addWidget(note)
        self.reload()

    @property
    def sch(self) -> M.Schematic:
        return self.canvas.sch

    def reload(self):
        self._loading = True
        try:
            self.table.setRowCount(0)
            for i, ch in enumerate(self.sch.channels):
                self.table.insertRow(i)
                self.table.setItem(i, 0, QTableWidgetItem(ch.name))
                proto = QComboBox()
                for key, p in PROTOCOLS.items():
                    proto.addItem(p.label, key)
                proto.setCurrentIndex(max(0, proto.findData(ch.protocol)))
                proto.currentIndexChanged.connect(
                    lambda _x, r=i, c=proto: self._set(r, "protocol", c.currentData()))
                self.table.setCellWidget(i, 1, proto)
                for col, kind, attr in ((2, "tx", "driver"), (3, "rx", "receiver")):
                    box = QComboBox()
                    refs = self.sch.refs(kind)
                    box.addItems(refs or ["(none)"])
                    cur = getattr(ch, attr)
                    if cur in refs:
                        box.setCurrentText(cur)
                    box.currentTextChanged.connect(
                        lambda t, r=i, a=attr: self._set(r, a, t if t != "(none)" else ""))
                    self.table.setCellWidget(i, col, box)
                ref = QDoubleSpinBox()
                ref.setRange(0, 1000)
                ref.setDecimals(1)
                ref.setSpecialValueText("interface's")
                ref.setValue(ch.tdr_ref_ohm or 0)
                ref.setToolTip("The impedance the TDR is referred to; interface's = the "
                               "interface's target (Zdiff for a pair, Z0 single-ended)")
                ref.valueChanged.connect(lambda v, r=i: self._set(r, "tdr_ref_ohm", v or None))
                self.table.setCellWidget(i, 4, ref)
            self.table.resizeRowsToContents()
        finally:
            self._loading = False

    def select_row(self, i: int):
        if 0 <= i < self.table.rowCount():
            self.table.selectRow(i)

    def _set(self, row, attr, value):
        if self._loading or row >= len(self.sch.channels):
            return
        self.canvas.checkpoint()
        setattr(self.sch.channels[row], attr, value)
        self.edited.emit()

    def _add(self):
        self.canvas.add_channel()

    def _remove(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.sch.channels):
            self.canvas.checkpoint()
            del self.sch.channels[row]
            self.edited.emit()

    def _renamed(self, item):
        row = item.row()
        if item.column() == 0 and not self._loading and row < len(self.sch.channels):
            name = item.text().strip()
            if name and name != self.sch.channels[row].name:
                self.canvas.checkpoint()
                self.sch.channels[row].name = name
                self.edited.emit()


class StackupEditor(QWidget):
    """The stackup, top to bottom: copper (thickness, signal or GND plane) and dielectric
    (thickness, εr, tan δ)."""

    applied = Signal(object)          # the new layers, when Apply is pressed

    def __init__(self, layers: List[M.Layer], parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Copper layers:"))
        self.n = QSpinBox()
        self.n.setRange(2, 12)
        self.n.setValue(sum(1 for x in layers if x.kind == "cu") or 4)
        top.addWidget(self.n)
        self.btn_default = QPushButton("Reset to a default stack of that many")
        self.btn_default.clicked.connect(self._reset)
        top.addWidget(self.btn_default)
        top.addStretch(1)
        lay.addLayout(top)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Layer", "Type", "Thickness (mm)",
                                              "Role / εr", "tan δ"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        lay.addWidget(self.table)
        self._fill(layers)
        note = QLabel("Lines on an outer copper are microstrips; on an inner copper between "
                      "two planes, striplines. Plane layers take a solid GND.")
        note.setWordWrap(True)
        lay.addWidget(note)
        apply_btn = QPushButton("Apply stackup")
        apply_btn.setToolTip("Use these layers for the next simulation")
        apply_btn.clicked.connect(lambda: self.applied.emit(self.layers()))
        lay.addWidget(apply_btn)

    def load(self, layers: List[M.Layer]):
        self.n.setValue(sum(1 for x in layers if x.kind == "cu") or 4)
        self._fill(layers)

    @staticmethod
    def _dspin(value, lo, hi, dec, step):
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(dec)
        s.setSingleStep(step)
        s.setValue(value)
        return s

    def _fill(self, layers):
        self.table.setRowCount(0)
        names = iter(_copper_labels(sum(1 for x in layers if x.kind == "cu")))
        for layer in layers:
            r = self.table.rowCount()
            self.table.insertRow(r)
            if layer.kind == "cu":
                self.table.setItem(r, 0, QTableWidgetItem(next(names)))
                self.table.setItem(r, 1, QTableWidgetItem("Copper"))
                self.table.setCellWidget(r, 2, self._dspin(layer.thickness_mm, 0.005, 0.5, 4, 0.005))
                role = QComboBox()
                role.addItems(["signal", "plane"])
                role.setCurrentText(layer.role)
                self.table.setCellWidget(r, 3, role)
                self.table.setItem(r, 4, QTableWidgetItem(""))
            else:
                self.table.setItem(r, 0, QTableWidgetItem(""))
                self.table.setItem(r, 1, QTableWidgetItem("Dielectric"))
                self.table.setCellWidget(r, 2, self._dspin(layer.thickness_mm, 0.005, 10, 4, 0.01))
                self.table.setCellWidget(r, 3, self._dspin(layer.er, 1.0, 20.0, 2, 0.1))
                self.table.setCellWidget(r, 4, self._dspin(layer.tand, 0.0, 0.2, 4, 0.001))

    def _reset(self):
        self._fill(M.stackup_of_layers(self.n.value()))

    def layers(self) -> List[M.Layer]:
        out = []
        for r in range(self.table.rowCount()):
            kind = self.table.item(r, 1).text()
            t = self.table.cellWidget(r, 2).value()
            if kind == "Copper":
                out.append(M.Layer("cu", t, self.table.cellWidget(r, 3).currentText()))
            else:
                out.append(M.Layer("diel", t, material="FR4",
                                   er=self.table.cellWidget(r, 3).value(),
                                   tand=self.table.cellWidget(r, 4).value()))
        return out


def _copper_labels(n: int) -> List[str]:
    return [canonical_name(3 if i == 0 else (34 if i == n - 1 else 3 + i)) for i in range(n)]


# ---------------------------------------------------------------------------- solving

HINTS = {
    "select": "Select: click or drag a box to pick, drag to move (wires follow); right- or "
              "middle-drag pans, right-click for a menu; Ctrl+C/Ctrl+V copy and paste, "
              "Space turns, Delete removes",
    "tx": "Driver: click to place (Space turns it); Esc or right-click ends",
    "rx": "Receiver: click to place (Space turns it); Esc or right-click ends",
    "tline": "Transmission line: click to place; set W, L and its layer in Properties",
    "cline": "Coupled lines: click to place; set W, S, L and its layer in Properties",
    "via": "Via: click to place; set the layers it joins in Properties",
    "r": "Series resistor: click to place (Space turns it)",
    "c": "Series capacitor: click to place (Space turns it)",
    "l": "Series inductor: click to place (Space turns it)",
    "rsh": "Resistor to GND: click to place its pin on the line (a termination, a pull-down)",
    "csh": "Capacitor to GND: click to place its pin on the line (a pad, a filter)",
    "lsh": "Inductor to GND: click to place its pin on the line",
    "wire": "Wire: click a pin, click corners, click a pin or wire to finish (or "
            "double-click); Backspace takes a corner back, Esc cancels",
}


class _Log(ProgressReporter):
    """The solve's progress, sent to the window's log from the solver thread."""

    def __init__(self, thread: "SolveThread"):
        super().__init__()
        self._thread = thread

    def message(self, text: str, level: int = logging.INFO):
        if level > logging.DEBUG:
            self._thread.log.emit(text)


class SolveThread(QThread):
    log = Signal(str)
    result_ready = Signal(str, object)

    def __init__(self, built: Built, names: List[str], parent=None):
        super().__init__(parent)
        self.built = built
        self.names = names

    def run(self):
        try:
            solve(self.built, self.names, _Log(self),
                  on_result=lambda n, r: self.result_ready.emit(n, r))
        except Exception as e:           # reported, not left to kill the thread silently
            self.log.emit(f"Solve stopped: {e}")


# ---------------------------------------------------------------------------- settings

class SettingsPanel(QWidget):
    """The solver's settings for this schematic: how its copper is cut into cross-sections
    and how far its sweep goes. Kept in the schematic (only what differs from the
    defaults)."""

    edited = Signal()

    def __init__(self, window: "SchematicWindow"):
        super().__init__()
        from kipi_si.si.model import ROUGHNESS_MODELS, SISettings
        self.window = window
        self.defaults = SISettings()
        self._inputs = {}
        f = QFormLayout(self)

        def spin(key, label, lo, hi, dec, suffix, scale=1.0, tip="", special=""):
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setDecimals(dec)
            sp.setSuffix(suffix)
            sp.setKeyboardTracking(False)
            if special:
                sp.setSpecialValueText(special)
            sp.setToolTip(tip)
            sp.valueChanged.connect(lambda v, k=key, s=scale, lo=lo, sp_=special:
                                    self._set(k, None if (sp_ and v <= lo) else v * s))
            self._inputs[key] = (sp, scale, special, lo)
            f.addRow(label, sp)

        f.addRow(QLabel("<b>Cross-sections</b>"))
        spin("segment_mm", "Section length", 0.1, 50, 2, " mm",
             tip="The traces are cut into sections at most this long, each solved alone")
        spin("window_mm", "Neighbour window", 0.2, 20, 2, " mm",
             tip="Copper this far either side of a trace is in its cross-section")
        spin("etch_mm", "Etch (each side)", 0, 0.2, 3, " mm",
             tip="A trace's top is this much narrower each side than its bottom")
        self.cmb_rough = QComboBox()
        for key, text in ROUGHNESS_MODELS:
            self.cmb_rough.addItem(text, key)
        self.cmb_rough.currentIndexChanged.connect(
            lambda _i: self._set("roughness", self.cmb_rough.currentData()))
        f.addRow("Copper roughness", self.cmb_rough)
        spin("rq_um", "RMS roughness", 0, 20, 2, " µm", tip="Hammerstad and Groisse")
        spin("huray_radius_um", "Nodule radius", 0.01, 10, 2, " µm", tip="Huray")
        spin("huray_sr", "Surface ratio", 1, 20, 2, "", tip="Huray: the nodules' area over "
                                                            "the flat area")
        self.chk_vias = QCheckBox("Model vias (barrel, pads, antipads and return path)")
        self.chk_vias.toggled.connect(lambda on: self._set("via_models", bool(on)))
        f.addRow(self.chk_vias)
        f.addRow(QLabel("<b>Frequency sweep</b>"))
        spin("f_max_hz", "Highest frequency", 0, 200, 2, " GHz", 1e9, special="from the rate",
             tip="The sweep's top; at the minimum, from the interface's rate and edge")
        spin("df_hz", "Step", 0.1, 1000, 1, " MHz", 1e6,
             tip="The sweep's step (its inverse is the time window)")
        spin("tdr_span_s", "TDR plot to", 0, 1e6, 0, " ps", 1e-12, special="automatic",
             tip="The TDR plot's time axis (round trip); at the minimum, the line and its "
                 "far end. At most the sweep's time window (1 / step).")
        reset = QPushButton("Defaults")
        reset.setToolTip("Put every setting back to its default")
        reset.clicked.connect(self._reset)
        f.addRow(reset)
        self.load()

    def _settings(self):
        from kipi_si.si.model import settings_from_dict
        return settings_from_dict(self.window.sch.si)

    def load(self):
        s = self._settings()
        for key, (sp, scale, special, lo) in self._inputs.items():
            v = getattr(s, key)
            sp.blockSignals(True)
            sp.setValue(lo if (special and v is None) else (v or 0.0) / scale)
            sp.blockSignals(False)
        self.cmb_rough.blockSignals(True)
        self.cmb_rough.setCurrentIndex(max(0, self.cmb_rough.findData(s.roughness)))
        self.cmb_rough.blockSignals(False)
        self.chk_vias.blockSignals(True)
        self.chk_vias.setChecked(bool(s.via_models))
        self.chk_vias.blockSignals(False)

    def _set(self, key, value):
        si = self.window.sch.si
        if value == getattr(self.defaults, key):
            si.pop(key, None)
        else:
            si[key] = value
        self.edited.emit()

    def _reset(self):
        self.window.sch.si.clear()
        self.load()
        self.edited.emit()


# ---------------------------------------------------------------------------- results

@dataclass
class Run:
    """One Simulate: its results by channel, and what was solved."""
    number: int
    built: Built
    layout_edited: bool
    results: Dict[str, object] = field(default_factory=dict)
    failed: Dict[str, str] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"Run {self.number}"

    def title(self) -> str:
        return f"{self.label} ({'edited layout' if self.layout_edited else 'from schematic'})"


def _nyquist_il(r) -> float:
    import numpy as np
    return float(np.interp(r.nyquist_hz, r.freqs, r.il_db))


def result_numbers(r) -> List[Tuple[str, float, str]]:
    """(name, value, unit) of a result's headline numbers."""
    out = []
    e = r.eye
    if e is not None:
        out += [("eye height", e.height_v * 1e3, "mV"), ("eye width", e.width_ui, "UI")]
    if r.channel.partner:
        out.append(("skew", r.skew_s * 1e12, "ps"))
    out.append(("IL at Nyquist", _nyquist_il(r), "dB"))
    out.append(("delay", r.delay_s * 1e12, "ps"))
    return out


class ResultsBar(QWidget):
    """Above the Results plots: which run and channel are shown, the run they are compared
    with, how the shown one did, and its exports."""

    changed = Signal()
    export = Signal(str)               # "report", "touchstone", "spice", "save"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.runs: List[Run] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 0)
        row = QHBoxLayout()
        row.addWidget(QLabel("Run"))
        self.cmb_run = QComboBox()
        self.cmb_run.setToolTip("Each Simulate is a run; pick the one to show")
        row.addWidget(self.cmb_run)
        row.addWidget(QLabel("Channel"))
        self.cmb_channel = QComboBox()
        row.addWidget(self.cmb_channel, 1)
        row.addWidget(QLabel("Compare with"))
        self.cmb_compare = QComboBox()
        self.cmb_compare.setToolTip("Draw the same channel from another run dashed under "
                                    "this one, and give the differences")
        row.addWidget(self.cmb_compare)
        row.addSpacing(12)
        self.buttons = {}
        for key, text, tip in (
                ("report", "Report…", "Write the shown channel's HTML report and open it"),
                ("touchstone", "Touchstone…", "Export the shown channel's S-parameters at "
                                              "its die ports (.s2p / .s4p)"),
                ("spice", "SPICE…", "Fit the shown channel's S-parameters as a SPICE "
                                    "subcircuit (.lib)"),
                ("save", "Save results…", "Save the shown run's solved channels, to reopen "
                                          "without solving")):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, k=key: self.export.emit(k))
            self.buttons[key] = b
            row.addWidget(b)
        lay.addLayout(row)
        self.lbl = QLabel("Simulate (F5) to see results here.")
        self.lbl.setWordWrap(True)
        self.lbl.setTextFormat(Qt.RichText)
        lay.addWidget(self.lbl)
        for cmb in (self.cmb_run, self.cmb_compare):
            cmb.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.lbl.setToolTip("")
        self.cmb_run.currentIndexChanged.connect(self._run_picked)
        self.cmb_channel.currentIndexChanged.connect(lambda _i: self._update())
        self.cmb_compare.currentIndexChanged.connect(lambda _i: self._update())
        self._enable()

    # ------------------------------------------------------------ data
    def run(self) -> Optional[Run]:
        k = self.cmb_run.currentData()
        return next((r for r in self.runs if r.number == k), None)

    def compare_run(self) -> Optional[Run]:
        k = self.cmb_compare.currentData()
        return next((r for r in self.runs if r.number == k), None)

    def channel(self) -> str:
        return self.cmb_channel.currentText()

    def result(self):
        run = self.run()
        return run.results.get(self.channel()) if run else None

    def compare_result(self):
        run = self.compare_run()
        return run.results.get(self.channel()) if run else None

    def add_run(self, run: Run):
        self.runs.append(run)
        before = self.run()
        self.cmb_run.blockSignals(True)
        self.cmb_run.insertItem(0, run.title(), run.number)
        self.cmb_run.setCurrentIndex(0)
        self.cmb_run.blockSignals(False)
        self._fill_compare(default=before.number if before else None)
        self._fill_channels()
        self._update()

    def refresh(self):
        """The shown run got a result (or a failure)."""
        self._fill_channels()
        self._update()

    def _run_picked(self, _i):
        self._fill_compare(default=self.cmb_compare.currentData())
        self._fill_channels()
        self._update()

    def _fill_compare(self, default=None):
        run = self.run()
        self.cmb_compare.blockSignals(True)
        self.cmb_compare.clear()
        self.cmb_compare.addItem("Nothing", None)
        for r in reversed(self.runs):
            if run is None or r.number != run.number:
                self.cmb_compare.addItem(r.title(), r.number)
        i = self.cmb_compare.findData(default) if default is not None else 0
        self.cmb_compare.setCurrentIndex(max(0, i))
        self.cmb_compare.blockSignals(False)

    def _fill_channels(self):
        run = self.run()
        keep = self.channel()
        names = [c.name for c in run.built.setup.si_channels] if run else []
        self.cmb_channel.blockSignals(True)
        self.cmb_channel.clear()
        for n in names:
            self.cmb_channel.addItem(n)
        i = self.cmb_channel.findText(keep)
        self.cmb_channel.setCurrentIndex(max(0, i))
        self.cmb_channel.blockSignals(False)

    def _enable(self):
        r = self.result()
        for key, b in self.buttons.items():
            b.setEnabled(r is not None if key != "save" else bool(self.run() and
                                                                 self.run().results))

    def _update(self):
        self._enable()
        self.lbl.setText(self.summary())
        self.lbl.setToolTip(self.checks_text())
        self.changed.emit()

    def summary(self) -> str:
        run = self.run()
        if run is None:
            return "Simulate (F5) to see results here."
        name = self.channel()
        if name in run.failed:
            return f"<span style='color:#ff6b6b'><b>{name} failed:</b></span> {run.failed[name]}"
        r = self.result()
        if r is None:
            return f"{run.label}: solving {name}…"
        color = {"PASS": "#43c47a", "WARN": "#f5a524", "FAIL": "#ff6b6b"}.get(r.status, "#9aa3ad")
        bad = [c.check for c in r.checks if c.status in ("FAIL", "WARN")]
        text = f"<span style='color:{color}'><b>{r.status}</b></span>"
        if bad:
            text += f" ({', '.join(bad)})"
        other = self.compare_result()
        theirs = {k: v for k, v, _u in result_numbers(other)} if other is not None else {}
        parts = []
        for k, v, unit in result_numbers(r):
            s = f"{k} {v:.3g} {unit}"
            if k in theirs:
                d = v - theirs[k]
                s += f" <span style='color:#9aa3ad'>({d:+.3g} vs {self.compare_run().label})</span>"
            parts.append(s)
        return text + " — " + " · ".join(parts)

    def checks_text(self) -> str:
        r = self.result()
        if r is None:
            return ""
        return "Every check:\n" + "\n".join(f"{c.check}: {c.status} — {c.text}"
                                             for c in r.checks)


# ---------------------------------------------------------------------------- window

class SchematicWindow(QMainWindow):
    def __init__(self, sch: Optional[M.Schematic] = None, path: Optional[str] = None):
        super().__init__()
        from kipi_si.si.gui.plot import SIPlot
        self.path: Optional[str] = path
        self.dirty = False
        self.sch = sch if sch is not None else M.Schematic()
        self.built: Optional[Built] = None
        self._thread: Optional[SolveThread] = None
        self.runs: List[Run] = []
        self._layout_stale = True

        self.canvas = Canvas(self.sch)
        self.layout_ed = LayoutEditor()
        self.plots = SIPlot(self)
        self.results_bar = ResultsBar()
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self.results_bar)
        v.addWidget(self.plots, 1)
        self.results_page = page
        self.views = QTabWidget()
        self.views.addTab(self.canvas, "Schematic")
        self.views.addTab(self.layout_ed, "Layout")
        self.views.addTab(page, "Results")
        self.setCentralWidget(self.views)

        self.props = PropsPanel(self.canvas)
        self.channels = ChannelsPanel(self.canvas)
        self.stackup = StackupEditor(self.sch.layers)
        self.settings = SettingsPanel(self)
        self.setup_tabs = QTabWidget()
        self.setup_tabs.addTab(self.props, "Properties")
        self.setup_tabs.addTab(self.channels, "Channels")
        self.setup_tabs.addTab(self.stackup, "Stackup")
        self.setup_tabs.addTab(self.settings, "Settings")

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(4000)

        self._build_actions()
        self._build_toolbar()
        self._build_docks()

        self.canvas.edited.connect(self._on_edit)
        self.canvas.picked.connect(self._picked)
        self.canvas.opened.connect(self._opened)
        self.canvas.mode_changed.connect(self._mode_seen)
        self.props.edited.connect(self._on_edit)
        self.channels.edited.connect(self._on_edit)
        self.settings.edited.connect(self._settings_edited)
        self.stackup.applied.connect(self._apply_stackup)
        self.layout_ed.edited.connect(self._layout_edited)
        self.layout_ed.rebuild_requested.connect(self.rebuild_layout)
        self.layout_ed.message.connect(self.statusBar().showMessage)
        self.results_bar.changed.connect(self._show_result)
        self.results_bar.export.connect(self._export)
        self.views.currentChanged.connect(self._view_changed)
        self.plots.results_source = self._compared_results
        self.plots.tdr_span_source = lambda: settings_from_dict(self.sch.si).tdr_span_s
        self.statusBar().showMessage(HINTS["select"])
        self._update_title()
        self.resize(1500, 950)
        if self.sch.layout:
            QTimer.singleShot(0, lambda: self.check(quiet=True))

    # ------------------------------------------------------------ UI build
    def _act(self, text, slot, key=None, tip=""):
        a = QAction(text, self)
        if key:
            a.setShortcut(QKeySequence(key))
        if tip:
            a.setToolTip(tip)
        a.triggered.connect(slot)
        self.addAction(a)
        return a

    def _build_actions(self):
        m = self.menuBar().addMenu("&File")
        m.addAction(self._act("&New window", lambda: self._new_window(M.Schematic()), "Ctrl+N"))
        m.addAction(self._act("New &example", lambda: self._new_window(M.example())))
        m.addAction(self._act("&Open…", self.open_file, "Ctrl+O"))
        m.addAction(self._act("&Save", self.save, "Ctrl+S"))
        m.addAction(self._act("Save &as…", self.save_as, "Ctrl+Shift+S"))
        m.addSeparator()
        m.addAction(self._act("Start screen", self._show_hub,
                              tip="The start screen: open another schematic or board"))
        m.addAction(self._act("&Close window", self.close, "Ctrl+W"))
        e = self.menuBar().addMenu("&Edit")
        self.act_undo = self._act("&Undo", self.undo, "Ctrl+Z")
        self.act_redo = self._act("&Redo", self.redo, "Ctrl+Shift+Z")
        e.addAction(self.act_undo)
        e.addAction(self.act_redo)
        e.addSeparator()
        e.addAction(self._act("Delete selected", self.delete_selected, "Del"))
        self.act_rotate = self._act("Rotate", self.canvas.rotate, "Ctrl+R")
        self.act_dup = self._act("Duplicate", self.canvas.duplicate, "Ctrl+D")
        self.act_copy = self._act("&Copy", self.canvas.copy_selected, "Ctrl+C",
                                  "Copy the selected parts and the wires between them")
        self.act_cut = self._act("Cu&t", self.canvas.cut_selected, "Ctrl+X")
        self.act_paste = self._act("&Paste", lambda: self.canvas.paste(), "Ctrl+V",
                                   "Paste the copied parts at the pointer")
        e.addAction(self.act_copy)
        e.addAction(self.act_cut)
        e.addAction(self.act_paste)
        e.addAction(self.act_dup)
        e.addAction(self.act_rotate)
        e.addAction(self._act("Add SI channel", self.canvas.add_channel,
                              tip="A new channel, its block beside the stackup"))
        e.addSeparator()
        e.addAction(self._act("Stackup…", lambda: self._opened(("subst", 0))))
        e.addAction(self._act("Fit view", self.fit_view, "Ctrl+0"))
        lay = self.menuBar().addMenu("&Layout")
        lay.addAction(self._act("Show the layout", lambda: self.views.setCurrentWidget(
            self.layout_ed)))
        lay.addAction(self._act("Rebuild from schematic", self.rebuild_layout,
                                tip="Throw the layout's edits away"))
        s = self.menuBar().addMenu("&Simulate")
        s.addAction(self._act("Check and lay out", self.check, "Ctrl+K"))
        self.act_sim = self._act("Simulate", self.simulate, "F5")
        s.addAction(self.act_sim)
        r = self.menuBar().addMenu("&Results")
        self.result_actions = {}
        for key, text in (("report", "Write report…"), ("touchstone", "Export Touchstone…"),
                          ("spice", "Export SPICE model…"), ("save", "Save results…")):
            a = self._act(text, lambda _c=False, k=key: self._export(k))
            self.result_actions[key] = a
            r.addAction(a)
        r.aboutToShow.connect(self._enable_result_actions)

    def _build_toolbar(self):
        tb = QToolBar("Parts")
        tb.setObjectName("parts")
        tb.setIconSize(QSize(30, 30))
        tb.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.addToolBar(tb)
        self.parts_bar = tb
        group = QActionGroup(self)
        self._mode_actions = {}
        dark = self.canvas.dark
        for mode, text, key, tip in (
                ("select", "Select", "S", "Select and move (S)"),
                ("tx", "Tx", "T", "Driver (T): differential or single-ended in Properties"),
                ("rx", "Rx", "E", "Receiver (E): differential or single-ended in Properties"),
                ("tline", "Line", "M", "Transmission line: microstrip or stripline (M)"),
                ("cline", "Coupled", "K", "Coupled lines, a differential pair (K)"),
                ("via", "Via", "V", "Via (V)"),
                ("r", "R", "R", "Series resistor (R)"),
                ("c", "C", "C", "Series capacitor (C)"),
                ("l", "L", "L", "Series inductor (L)"),
                ("rsh", "R⏚", "Shift+R", "Resistor to GND (Shift+R): a termination or "
                 "pull-down"),
                ("csh", "C⏚", "Shift+C", "Capacitor to GND (Shift+C)"),
                ("lsh", "L⏚", "Shift+L", "Inductor to GND (Shift+L)"),
                ("wire", "Wire", "W", "Wire (W): join pins")):
            a = QAction(tool_icon(mode, dark), text, self)
            a.setCheckable(True)
            a.setShortcut(QKeySequence(key))
            a.setToolTip(tip)
            a.triggered.connect(lambda _c=False, m=mode: self.canvas.set_mode(m))
            group.addAction(a)
            tb.addAction(a)
            self.addAction(a)
            self._mode_actions[mode] = a
            if mode in ("select", "rx", "via", "l", "lsh"):
                tb.addSeparator()
        self._mode_actions["select"].setChecked(True)
        # Not tools: a click does it. A channel's block goes beside the stackup.
        self.act_chan = QAction(tool_icon("chan", dark), "Channel", self)
        self.act_chan.setShortcut(QKeySequence("H"))
        self.act_chan.setToolTip("Add an SI channel (H): its block goes beside the stackup")
        self.act_chan.triggered.connect(self.canvas.add_channel)
        tb.addAction(self.act_chan)
        self.addAction(self.act_chan)
        tb.addSeparator()
        self.act_fit = QAction(tool_icon("fit", dark), "Fit", self)
        self.act_fit.setToolTip("Fit the drawing in the view (Ctrl+0)")
        self.act_fit.triggered.connect(self.fit_view)
        tb.addAction(self.act_fit)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.btn_sim = QPushButton("▶  Simulate")
        self.btn_sim.setStyleSheet(SIM_BUTTON_STYLE)
        self.btn_sim.setMinimumHeight(44)
        self.btn_sim.setToolTip("Lay out the board (or take the layout as edited) and solve "
                                "its channels (F5)")
        self.btn_sim.clicked.connect(self.simulate)
        tb.addWidget(self.btn_sim)

    def _build_docks(self):
        self.dock_setup = QDockWidget("Setup", self)
        self.dock_setup.setObjectName("setup")
        self.dock_setup.setWidget(self.setup_tabs)
        self.addDockWidget(Qt.RightDockWidgetArea, self.dock_setup)
        self.dock_log = QDockWidget("Log", self)
        self.dock_log.setObjectName("log")
        self.dock_log.setWidget(self.log_box)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.dock_log)
        self.resizeDocks([self.dock_log], [140], Qt.Vertical)
        self.resizeDocks([self.dock_setup], [380], Qt.Horizontal)

    def _picked(self, key):
        self.props.show_key(key)
        if key is None:
            return
        if key[0] == "part":
            self.setup_tabs.setCurrentWidget(self.props)
        elif key[0] == "chan":
            self.setup_tabs.setCurrentWidget(self.channels)
            self.channels.select_row(key[1])

    def _opened(self, key):
        self.dock_setup.show()
        if key[0] == "subst":
            self.setup_tabs.setCurrentWidget(self.stackup)
        elif key[0] == "chan":
            self.setup_tabs.setCurrentWidget(self.channels)
            self.channels.select_row(key[1])
        else:
            self.setup_tabs.setCurrentWidget(self.props)

    def _mode_seen(self, mode):
        a = self._mode_actions.get(mode)
        if a is not None and not a.isChecked():
            a.setChecked(True)
        self.statusBar().showMessage(HINTS.get(mode, ""))

    # ------------------------------------------------------------ which view has the keys
    def _on_layout(self) -> bool:
        return self.views.currentWidget() is self.layout_ed

    def _view_changed(self, _i):
        on_sch = self.views.currentWidget() is self.canvas
        # The schematic's one-letter tools would take the layout's keys (S, V, …).
        for a in list(self._mode_actions.values()) + [self.act_rotate, self.act_dup,
                                                       self.act_copy, self.act_cut,
                                                       self.act_paste, self.act_chan]:
            a.setEnabled(on_sch)
        self.parts_bar.setEnabled(True)
        if self._on_layout():
            self.layout_ed.canvas.setFocus()
            if self.sch.parts and (self.layout_ed.copper is None or
                                   (self._layout_stale and not self.layout_ed.copper.edited)):
                self.check(quiet=True)
            self.statusBar().showMessage(
                "Layout: drag corners, tracks, vias or parts; double-click a track to add a "
                "corner; X routes, S selects; the wheel zooms, drag empty board to pan, F fits.")
        elif on_sch:
            self.statusBar().showMessage(HINTS.get(self.canvas.mode, ""))

    def undo(self):
        (self.layout_ed.canvas if self._on_layout() else self.canvas).undo()

    def redo(self):
        (self.layout_ed.canvas if self._on_layout() else self.canvas).redo()

    def delete_selected(self):
        if self._on_layout():
            self.layout_ed.canvas.delete_selected()
        else:
            self.canvas.delete_selected()

    def fit_view(self):
        if self._on_layout():
            self.layout_ed.canvas.fit()
        else:
            self.canvas.fit_schematic()

    # ------------------------------------------------------------ state
    def _on_edit(self):
        self.canvas.refresh()
        self.props.reload()
        # The channels table rebuilds its cell widgets, and an edit can come from one of
        # them mid-signal: rebuild once that signal has returned.
        if not getattr(self, "_channels_due", False):
            self._channels_due = True
            QTimer.singleShot(0, self._reload_channels)
        # New drivers and receivers take the pins of the one last set.
        for kind, ref in getattr(self.canvas, "_sel_keys", []):
            p = self.sch.part(ref) if kind == "part" else None
            if p is not None and p.kind in ("tx", "rx"):
                self.canvas.diff = int(p.p("pins")) == 2
        self._layout_stale = True
        self.dirty = True
        self._update_title()

    def _settings_edited(self):
        self.dirty = True
        self._update_title()
        self.plots.redraw()                 # the TDR's span follows the setting

    def _reload_channels(self):
        self._channels_due = False
        self.channels.reload()

    def _update_title(self):
        name = Path(self.path).name if self.path else self.sch.name
        self.setWindowTitle(f"{'*' if self.dirty else ''}{name} — {TITLE}")

    def _log(self, text: str):
        self.log_box.appendPlainText(text)

    def _new_window(self, sch: M.Schematic, path: Optional[str] = None):
        win = SchematicWindow(sch, path)
        win.show()
        win.raise_()
        from kipi_si.gui import hub
        hub.keep(win)               # kept alive, and counted open by the start screen

    # ------------------------------------------------------------ files
    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open schematic", "",
                                              f"KiPI-SI schematic (*{M.EXTENSION})")
        if not path:
            return
        try:
            sch = M.Schematic.load(path)
        except (OSError, ValueError) as e:
            self._log(f"Cannot open {path}: {e}")
            return
        _remember(path)
        if self.dirty or self.path or self.sch.parts or self.sch.wires:
            self._new_window(sch, path)
            return
        self.sch.__dict__.update(sch.__dict__)
        self.stackup.load(self.sch.layers)
        self.settings.load()
        self.layout_ed.clear_board()
        self.path = path
        self.canvas.undo_stack.clear()
        self._on_edit()
        self.canvas.fit_schematic()
        self.dirty = False
        self._update_title()
        if self.sch.layout:
            self.check(quiet=True)

    def save(self) -> bool:
        if not self.path:
            return self.save_as()
        try:
            self.sch.save(self.path)
        except OSError as e:
            self._log(f"Cannot save: {e}")
            return False
        self.dirty = False
        _remember(self.path)
        self._update_title()
        self.statusBar().showMessage(f"Saved {self.path}")
        return True

    def save_as(self) -> bool:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save schematic", self.path or f"schematic{M.EXTENSION}",
            f"KiPI-SI schematic (*{M.EXTENSION})")
        if not path:
            return False
        if not path.endswith(M.EXTENSION):
            path += M.EXTENSION
        self.path = path
        return self.save()

    def _apply_stackup(self, layers):
        n_old = set(self.sch.copper_names())
        self.canvas.checkpoint()
        self.sch.layers = layers
        n_new = set(self.sch.copper_names())
        gone = sorted({p.ref for p in self.sch.parts
                       for k in ("layer", "from_layer", "to_layer")
                       if k in p.params and p.params[k] not in n_new})
        if gone:
            self._log("On a layer the stackup no longer has: " + ", ".join(gone)
                      + ". Pick their layers again before Simulate.")
        self._on_edit()
        self._log(f"Stackup applied: {len(n_new)} copper layers"
                  + ("" if n_new == n_old else " (layer names changed)"))

    # ------------------------------------------------------------ layout
    def _stored_copper(self) -> Optional[L.Copper]:
        """The layout's copper: the editor's, else the one saved in the schematic."""
        if self.layout_ed.copper is not None:
            return self.layout_ed.copper
        if self.sch.layout:
            try:
                return L.from_dict(self.sch.layout)
            except (KeyError, TypeError, ValueError) as e:
                self._log(f"! The saved layout could not be read ({e}): laid out again")
        return None

    def ask_layout_choice(self) -> Optional[str]:
        """The schematic changed what it lays out since the layout was edited: "rebuild",
        "keep", or None to stop."""
        box = QMessageBox(self)
        box.setWindowTitle("The layout was edited")
        box.setText("The schematic has changed since you edited the layout.")
        box.setInformativeText("Rebuild the layout from the schematic (your layout edits are "
                               "lost), or keep simulating the layout as you edited it (the "
                               "schematic's new geometry is not used; its part values, "
                               "drivers and receivers are)?")
        rebuild = box.addButton("Rebuild from schematic", QMessageBox.DestructiveRole)
        keep = box.addButton("Keep my layout", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(keep)
        box.exec()
        if box.clickedButton() is rebuild:
            return "rebuild"
        if box.clickedButton() is keep:
            return "keep"
        return None

    def _layout_edited(self):
        c = self.layout_ed.copper
        if c is None:
            return
        self.sch.layout = L.to_dict(c) if c.edited else None
        self.dirty = True
        self._update_title()
        self.statusBar().showMessage("Layout edited: Simulate (F5) to see what it does.")

    def rebuild_layout(self):
        """Lay the board out from the schematic again, dropping the layout's edits (one
        Undo step in the Layout tab)."""
        try:
            built = build(self.sch)
        except SchematicError as e:
            for line in str(e).splitlines():
                self._log(f"✗ {line}")
            return
        old = self.layout_ed.copper
        fresh = L.from_snapshot(built.snap)
        if old is not None and old.edited:
            self.layout_ed.canvas.checkpoint(old)
        self.layout_ed.set_board(fresh, built)
        self.sch.layout = None
        self._layout_stale = False
        if old is not None and old.edited:
            self.dirty = True
            self._update_title()
            self._log("Layout rebuilt from the schematic (Ctrl+Z in the Layout tab brings "
                      "the edits back)")

    # ------------------------------------------------------------ simulate
    def check(self, quiet: bool = False) -> Optional[Built]:
        """Build the schematic and put its layout in the Layout tab; with the layout's
        copper as edited, if it was. Returns what to solve, or None."""
        try:
            built = build(self.sch)
        except SchematicError as e:
            if quiet:
                self.layout_ed.clear_board("The schematic cannot be laid out yet: Check "
                                           "(Ctrl+K) says why.")
                return None
            for line in str(e).splitlines():
                self._log(f"✗ {line}")
            self.statusBar().showMessage("The schematic cannot be simulated yet: see the log.")
            return None
        fresh = L.from_snapshot(built.snap)
        copper = self._stored_copper()
        if copper is None or not copper.edited:
            copper = fresh
        elif copper.base != fresh.base:
            ids = {c.id for c in built.snap.stackup.copper}
            if not L.layers_used(copper) <= ids:
                self._log("! The stackup has different copper layers now: the layout is laid "
                          "out again from the schematic, without its edits")
                copper = fresh
            elif quiet:
                pass                                  # asked when it is simulated
            else:
                choice = self.ask_layout_choice()
                if choice is None:
                    return None
                if choice == "rebuild":
                    if self.layout_ed.copper is not None:
                        self.layout_ed.canvas.checkpoint(self.layout_ed.copper)
                    copper = fresh
                else:
                    copper.base = fresh.base
        if copper.edited:
            built = L.apply(built, copper)
        self.layout_ed.set_board(copper, built)
        self.sch.layout = L.to_dict(copper) if copper.edited else None
        self._layout_stale = False
        if quiet:
            return built
        for w in built.warnings:
            self._log(f"! {w}")
        self._log(f"Laid out: {len(built.setup.si_channels)} channel(s), nets "
                  f"{', '.join(n for n in built.nets if n != 'GND')}; "
                  f"{len(built.snap.tracks)} track pieces, {len(built.snap.vias)} vias"
                  + (" (the layout as edited)" if copper.edited else ""))
        self.statusBar().showMessage("Schematic OK: the Layout tab shows the board it stands for.")
        return built

    def simulate(self):
        if self._thread is not None and self._thread.isRunning():
            self.statusBar().showMessage("A solve is still running.")
            return
        built = self.check()
        if built is None:
            return
        if not built.setup.si_channels:
            self._log("Add a channel (the Channel tool, or the Channels tab) to solve.")
            return
        copper = self.layout_ed.copper
        if copper is not None and copper.edited:
            problems = L.opens(copper, built.setup.si_channels)
            if problems:
                for p in problems:
                    self._log(f"✗ {p}")
                self.statusBar().showMessage("The edited layout has an open: see the log, "
                                             "fix it in the Layout tab (or Undo).")
                self.views.setCurrentWidget(self.layout_ed)
                return
        self.built = built
        run = Run(len(self.runs) + 1, built, bool(copper is not None and copper.edited))
        self.runs.append(run)
        self.results_bar.add_run(run)
        self._start(run, [c.name for c in built.setup.si_channels])

    def _start(self, run: Run, names: List[str]):
        self._log(f"== {run.title()}: solving {len(names)} channel(s): {', '.join(names)}")
        self._thread = SolveThread(run.built, names, self)
        self._thread.log.connect(self._log)
        self._thread.result_ready.connect(lambda n, r, run=run: self._on_result(run, n, r))
        self._thread.finished.connect(self._on_done)
        self.btn_sim.setEnabled(False)
        self.btn_sim.setText("Simulating…")
        self.act_sim.setEnabled(False)
        self._thread.start()

    def _on_result(self, run: Run, name, result):
        if isinstance(result, str):
            self._log(f"✗ {name}: {result}")
            run.failed[name] = result
        else:
            self._log(f"✓ {name}: {result.status}")
            run.results[name] = result
            if result.length_mm > 0:
                self.layout_ed.delay_per_mm[name] = result.delay_s / result.length_mm
        if self.results_bar.run() is run:
            self.results_bar.refresh()

    def _on_done(self):
        self.btn_sim.setEnabled(True)
        self.btn_sim.setText("▶  Simulate")
        self.act_sim.setEnabled(True)
        self.layout_ed._fill_legs()
        if self.results_bar.result() is not None:
            self.views.setCurrentWidget(self.results_page)
        self.statusBar().showMessage("Simulation done.")

    # ------------------------------------------------------------ results
    def _show_result(self):
        bar = self.results_bar
        r = bar.result()
        if r is None:
            self.plots.clear()
            return
        other = bar.compare_result()
        run, crun = bar.run(), bar.compare_run()
        self.plots.set_result(r, (crun.label, other) if other is not None else None,
                              run.label if run else "")

    def _compared_results(self) -> List[object]:
        """The Compare plot's bars: the shown run's channels, and the compared run's
        beside each, named by run."""
        import copy as _copy
        bar = self.results_bar
        run, other = bar.run(), bar.compare_run()
        if run is None:
            return []
        out = []
        for ch in run.built.setup.si_channels:
            for rn in ([run, other] if other is not None else [run]):
                r = rn.results.get(ch.name)
                if r is None:
                    continue
                if other is not None:
                    r = _copy.copy(r)
                    r.channel = _copy.copy(r.channel)
                    r.channel.name = f"{ch.name} · {rn.label}"
                out.append(r)
        return out

    def _enable_result_actions(self):
        r = self.results_bar.result()
        run = self.results_bar.run()
        for key, a in self.result_actions.items():
            a.setEnabled(bool(run and run.results) if key == "save" else r is not None)

    def _out_dir(self) -> Path:
        return Path(self.path).parent if self.path else Path.cwd()

    def _stem(self) -> str:
        return Path(self.path).name[:-len(M.EXTENSION)] if self.path else (self.sch.name or
                                                                          "schematic")

    def _export(self, what: str):
        from qtpy.QtCore import QUrl
        from qtpy.QtGui import QDesktopServices
        bar = self.results_bar
        run, r = bar.run(), bar.result()
        if run is None or (r is None and what != "save"):
            self.statusBar().showMessage("Simulate first: there is nothing to export.")
            return
        stem = f"{self._stem()}_{run.label.replace(' ', '')}"
        try:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            if what == "report":
                from kipi_si.si.html_report import report_name, write_si_report
                path, _ = self._save_dialog("Write report", report_name(stem, r.channel.name),
                                            "HTML report (*.html)")
                if path:
                    out = write_si_report(path, r, run.built.snap, run.built.setup)
                    self._log(f"Wrote {out}")
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(out)))
            elif what == "touchstone":
                from kipi_si.si.report import export_touchstone, touchstone_name
                path, _ = self._save_dialog("Export Touchstone", touchstone_name(
                    stem, r.channel.name, len(r.port_names)), "Touchstone (*.s*p)")
                if path:
                    self._log(f"Wrote {export_touchstone(path, r)}")
            elif what == "spice":
                from kipi_si.si.report import export_spice, spice_name
                path, _ = self._save_dialog("Export SPICE model", spice_name(stem, r.channel.name),
                                            "SPICE library (*.lib *.sp *.cir)")
                if path:
                    written, notes = export_spice(path, r)
                    self._log(f"Wrote {written}: {'; '.join(notes)}")
            elif what == "save":
                from kipi_si.si.report import OPEN_FILTER, RESULTS_SUFFIX, save_results
                path, _ = self._save_dialog("Save results", stem + RESULTS_SUFFIX, OPEN_FILTER)
                if path:
                    out = save_results(path, run.results, None, run.built.snap.board_name,
                                       run.built.setup)
                    self._log(f"Saved {out}")
        except Exception as e:  # noqa: BLE001 - any failure to write is reported
            self._log(f"✗ Could not export: {e}")
        finally:
            QApplication.restoreOverrideCursor()

    def _save_dialog(self, title: str, name: str, filt: str):
        QApplication.restoreOverrideCursor()
        out = QFileDialog.getSaveFileName(self, title, str(self._out_dir() / name), filt)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        return out

    def _show_hub(self):
        from kipi_si.gui import hub
        hub.show_hub()

    def closeEvent(self, event):
        if self._thread is not None and self._thread.isRunning():
            self._thread.wait()
        super().closeEvent(event)


def _remember(path: Optional[str]) -> None:
    """List ``path`` first among the start screen's recent schematics."""
    if path:
        from kipi_si.gui import recent
        recent.add_schematic(path)


def open_window(path: Optional[str] = None) -> SchematicWindow:
    sch = None
    if path:
        sch = M.Schematic.load(path)
        _remember(path)
    win = SchematicWindow(sch, path)
    win.show()
    return win
