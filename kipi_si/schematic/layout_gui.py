"""The Layout tab: the schematic's board, to look round and to edit by hand.

Navigation: the wheel zooms about the pointer, dragging empty board (or with the middle
button anywhere) pans, F (or Home) fits the board, + and − zoom. Names and handles stay
the same size on screen at any zoom, and a scale bar shows how far a millimetre is.

Editing (Select tool): drag a track's corner or end (the pieces either side bend to it),
a track piece (it moves out square to itself, joined back where it was: a bump that makes
its leg twice the pull longer), a via, or a part (its pads and the track ends on them
follow). Double-click a track to put a corner in it,
Delete removes the selected tracks and vias. The Route tool draws new track from copper:
click where it starts, click its corners, click copper of the same net (or double-click)
to end it; V puts a via in and carries on on the next signal layer. Drags snap to a
:data:`GRID_MM` grid; hold Ctrl to move freely.

Every edit can be undone, and each channel leg's length (and a pair's P−N difference) is
shown as it changes. Simulate solves the copper as edited.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from qtpy.QtCore import QPointF, QRectF, Qt, Signal
from qtpy.QtGui import (QBrush, QColor, QFont, QPainter, QPainterPath, QPainterPathStroker,
                         QPen, QPolygonF)
from qtpy.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox,
                            QDoubleSpinBox, QFormLayout, QGraphicsItem, QGraphicsScene,
                            QGraphicsView, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                            QSplitter, QTableWidget, QTableWidgetItem, QToolButton,
                            QVBoxLayout, QWidget)

from kipi_si.core.model.layers import canonical_name
from kipi_si.schematic import layout as L

GRID_MM = 0.05
LAYER_COLORS = ["#e5484d", "#30a46c", "#f5d90a", "#8e4ec6", "#12a594", "#f76b15"]
BOTTOM_COLOR = "#4dabf7"
PICK_PX = 7               # how near the pointer a corner or edge is picked


def _snap(v: float, grid: float = GRID_MM) -> float:
    return round(v / grid) * grid


def _qpoly(points) -> QPolygonF:
    return QPolygonF([QPointF(x, y) for x, y in points])


class LayoutCanvas(QGraphicsView):
    """The board, drawn from :attr:`copper`, and the mouse work that edits it."""

    edited = Signal()                  # the copper changed (one Undo step)
    selection_changed = Signal()
    cursor_moved = Signal(float, float)
    message = Signal(str)
    tool_key = Signal(str)             # S or X pressed: the Select or Route tool

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QColor("#101216"))
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.copper: Optional[L.Copper] = None
        self.layers: List[Tuple[int, str]] = []    # (id, name), top to bottom
        self.signal_ids: List[int] = []
        self.hidden: set = set()
        self.active_layer: Optional[int] = None
        self.route_width = 0.2
        self.tool = "select"
        self.sel: List[tuple] = []                # ("track", i) | ("via", i) | ("fp", ref)
        self.undo_stack: List[L.Copper] = []
        self.redo_stack: List[L.Copper] = []
        self._drag: Optional[dict] = None
        self._pan: Optional[QPointF] = None
        self._route: Optional[dict] = None
        self._cursor = (0.0, 0.0)
        self._fitted = False
        self._hint = None
        self.show_hint("Simulate (F5) lays the schematic out as a board here.")

    # ------------------------------------------------------------ data
    def show_hint(self, text: str):
        sc = self.scene()
        sc.clear()
        self._hint = sc.addText(text)
        self._hint.setDefaultTextColor(QColor("#9aa3ad"))
        self._hint.setFlag(QGraphicsItem.ItemIgnoresTransformations)

    def set_copper(self, copper: L.Copper, stackup, plane_ids, keep_view: bool = True):
        """Show ``copper`` on ``stackup``'s layers. The view stays where it was unless this
        is the first board shown (or ``keep_view`` is False)."""
        first = self.copper is None or not keep_view
        self.copper = copper
        self.layers = [(c.id, c.name or canonical_name(c.id)) for c in stackup.copper]
        self.signal_ids = [lid for lid, _n in self.layers if lid not in set(plane_ids)]
        if self.active_layer not in self.signal_ids:
            self.active_layer = self.signal_ids[0] if self.signal_ids else None
        self.sel = [s for s in self.sel if self._valid(s)]
        self._route = None
        self.redraw()
        if first or not self._fitted:
            self.fit()

    def clear_board(self, hint: str):
        self.copper = None
        self.sel = []
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._fitted = False
        self.show_hint(hint)

    def color(self, lid: int) -> QColor:
        ids = [x for x, _n in self.layers]
        i = ids.index(lid) if lid in ids else 0
        if i == len(ids) - 1 and i:
            return QColor(BOTTOM_COLOR)
        return QColor(LAYER_COLORS[i % len(LAYER_COLORS)])

    def layer_name(self, lid: int) -> str:
        return next((n for x, n in self.layers if x == lid), canonical_name(lid))

    def _valid(self, s) -> bool:
        if self.copper is None:
            return False
        kind, k = s
        if kind == "track":
            return 0 <= k < len(self.copper.tracks)
        if kind == "via":
            return 0 <= k < len(self.copper.vias)
        return any(f.reference == k for f in self.copper.footprints)

    def selected_tracks(self) -> List:
        return [self.copper.tracks[k] for kind, k in self.sel if kind == "track"]

    def selected_vias(self) -> List:
        return [self.copper.vias[k] for kind, k in self.sel if kind == "via"]

    def selected_nets(self) -> set:
        if self.copper is None:
            return set()
        nets = {t.net for t in self.selected_tracks()} | {v.net for v in self.selected_vias()}
        for kind, ref in self.sel:
            if kind == "fp":
                nets |= {p.net for p in self.copper.pads if p.footprint == ref}
        return nets

    # ------------------------------------------------------------ undo
    def checkpoint(self, before: Optional[L.Copper] = None):
        self.undo_stack.append((before or self.copper).copy())
        del self.undo_stack[:-200]
        self.redo_stack.clear()

    def undo(self):
        if self.undo_stack and self.copper is not None:
            self.redo_stack.append(self.copper.copy())
            self.copper = self.undo_stack.pop()
            self._after_history()

    def redo(self):
        if self.redo_stack and self.copper is not None:
            self.undo_stack.append(self.copper.copy())
            self.copper = self.redo_stack.pop()
            self._after_history()

    def _after_history(self):
        self.sel = [s for s in self.sel if self._valid(s)]
        self.redraw()
        self.edited.emit()
        self.selection_changed.emit()

    def commit(self, before: L.Copper):
        """An edit is done: keep ``before`` for Undo if the copper changed."""
        if L.fingerprint(before) == L.fingerprint(self.copper):
            self.redraw()
            return False
        self.checkpoint(before)
        self.copper.edited = True
        self.redraw()
        self.edited.emit()
        return True

    # ------------------------------------------------------------ drawing
    def px(self) -> float:
        """A screen pixel, in mm."""
        s = self.transform().m11()
        return 1.0 / s if s else 0.05

    def redraw(self):
        sc = self.scene()
        sc.clear()
        self._hint = None
        c = self.copper
        if c is None:
            return
        pts = [q for t in c.tracks for q in (t.start, t.end)] + \
              [v.position for v in c.vias] + [p.position for p in c.pads]
        if pts:
            xs, ys = [q[0] for q in pts], [q[1] for q in pts]
            m = 3.0
            sc.addRect(QRectF(min(xs) - m, min(ys) - m, max(xs) - min(xs) + 2 * m,
                              max(ys) - min(ys) + 2 * m),
                       QPen(QColor("#5b6270"), 0), QBrush(QColor(34, 38, 46)))
        nets = self.selected_nets()
        sel_tracks = {k for kind, k in self.sel if kind == "track"}
        sel_vias = {k for kind, k in self.sel if kind == "via"}
        sel_fps = {k for kind, k in self.sel if kind == "fp"}
        order = [lid for lid, _n in self.layers]
        # The active layer on top, the others under it.
        draw_order = [lid for lid in reversed(order) if lid != self.active_layer]
        if self.active_layer is not None:
            draw_order.append(self.active_layer)
        for lid in draw_order:
            if lid in self.hidden:
                continue
            base = self.color(lid)
            for i, t in enumerate(c.tracks):
                if t.layer != lid:
                    continue
                col = QColor(base)
                if nets and t.net not in nets:
                    col.setAlpha(70)
                elif lid != self.active_layer:
                    col.setAlpha(150)
                else:
                    col.setAlpha(235)
                pen = QPen(col, t.width_mm)
                pen.setCapStyle(Qt.RoundCap)
                sc.addLine(t.start[0], t.start[1], t.end[0], t.end[1], pen)
                if i in sel_tracks:
                    hi = QPen(QColor("#ffffff"), 0)
                    hi.setCosmetic(True)
                    hi.setWidthF(1.5)
                    path = QPainterPath()
                    path.moveTo(*t.start)
                    path.lineTo(*t.end)
                    st = QPainterPathStroker()
                    st.setWidth(t.width_mm)
                    st.setCapStyle(Qt.RoundCap)
                    sc.addPath(st.createStroke(path), hi)
        for p in c.pads:
            shown = [lid for lid in p.shapes if lid not in self.hidden]
            if not shown:
                continue
            col = QColor("#d4a72c")
            if nets and p.net not in nets:
                col.setAlpha(90)
            for lid in shown:
                for poly in p.shapes[lid]:
                    path = QPainterPath()
                    path.addPolygon(_qpoly(poly.outline))
                    path.closeSubpath()
                    pen = QPen(QColor("#ffffff"), 0) if p.footprint in sel_fps else QPen(Qt.NoPen)
                    sc.addPath(path, pen, QBrush(col))
        for i, v in enumerate(c.vias):
            r = v.diameter_mm / 2
            col = QColor("#c7ccd4")
            if nets and v.net not in nets:
                col.setAlpha(90)
            pen = QPen(QColor("#ffffff"), 0) if i in sel_vias else QPen(Qt.NoPen)
            if i in sel_vias:
                pen.setCosmetic(True)
                pen.setWidthF(2)
            sc.addEllipse(v.position[0] - r, v.position[1] - r, 2 * r, 2 * r, pen, QBrush(col))
            d = v.drill_mm / 2
            sc.addEllipse(v.position[0] - d, v.position[1] - d, 2 * d, 2 * d, QPen(Qt.NoPen),
                          QBrush(QColor("#101216")))
        # Part names, the same size at any zoom.
        font = QFont()
        font.setPointSizeF(8.5)
        for fp in c.footprints:
            pads = [p for p in c.pads if p.footprint == fp.reference]
            if not pads:
                continue
            top = min(p.position[1] - L.pad_half(p) for p in pads)
            cx = sum(p.position[0] for p in pads) / len(pads)
            t = sc.addSimpleText(fp.reference, font)
            t.setBrush(QColor("#ffffff" if fp.reference in sel_fps else "#e6e9ef"))
            t.setFlag(QGraphicsItem.ItemIgnoresTransformations)
            t.setPos(cx, top)
            br = t.boundingRect()
            t.setPos(QPointF(cx, top) - QPointF(br.width() / 2 * self.px(),
                                                br.height() * self.px() + 0.1))
        # The selected tracks' corners: handles to drag.
        hpen = QPen(QColor("#ffffff"), 0)
        hpen.setCosmetic(True)
        for t in self.selected_tracks():
            for q in (t.start, t.end):
                h = sc.addRect(QRectF(-4, -4, 8, 8), hpen, QBrush(QColor("#101216")))
                h.setFlag(QGraphicsItem.ItemIgnoresTransformations)
                h.setPos(q[0], q[1])
        if self._route is not None:
            pts = self._route["points"] + [self._route_end(self._cursor)]
            col = self.color(self._route["layer"])
            col.setAlpha(200)
            pen = QPen(col, self._route["width"])
            pen.setCapStyle(Qt.RoundCap)
            for a, b in zip(pts, pts[1:]):
                sc.addLine(a[0], a[1], b[0], b[1], pen)
        sc.setSceneRect(sc.itemsBoundingRect().adjusted(-200, -200, 200, 200))

    def drawForeground(self, painter: QPainter, rect: QRectF):
        """A scale bar at the bottom left, in screen space."""
        if self.copper is None:
            return
        painter.save()
        painter.resetTransform()
        mm_px = 1.0 / self.px()
        target = 120.0
        steps = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100]
        length = next((s for s in steps if s * mm_px >= target / 2), steps[-1])
        w = length * mm_px
        x0, y0 = 14, self.viewport().height() - 16
        pen = QPen(QColor("#c7ccd4"))
        pen.setWidth(2)
        painter.setPen(pen)
        painter.drawLine(QPointF(x0, y0), QPointF(x0 + w, y0))
        painter.drawLine(QPointF(x0, y0 - 5), QPointF(x0, y0 + 5))
        painter.drawLine(QPointF(x0 + w, y0 - 5), QPointF(x0 + w, y0 + 5))
        painter.drawText(QPointF(x0 + w + 8, y0 + 4), f"{length:g} mm")
        painter.restore()

    # ------------------------------------------------------------ navigation
    def fit(self):
        if self.copper is None:
            return
        rect = QRectF()
        for it in self.scene().items():
            if not it.flags() & QGraphicsItem.ItemIgnoresTransformations:
                rect = rect.united(it.sceneBoundingRect())
        if rect.isEmpty():
            return
        self.fitInView(rect.adjusted(-1, -1, 1, 1), Qt.KeepAspectRatio)
        self._fitted = True
        self.redraw()

    def zoom(self, f: float):
        s = self.transform().m11() * f
        if 0.5 <= s <= 20000:
            self.scale(f, f)
            self.redraw()

    def wheelEvent(self, event):
        self.zoom(1.2 if event.angleDelta().y() > 0 else 1 / 1.2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.copper is not None and not self._fitted:
            self.fit()

    # ------------------------------------------------------------ picking
    def _pick(self, p: Tuple[float, float]):
        """What is under scene point ``p``: ("via", i), ("pad", pad), ("corner", (point,
        layer)), ("track", i), or None."""
        c = self.copper
        tol = PICK_PX * self.px()
        for i, v in enumerate(c.vias):
            if math.hypot(p[0] - v.position[0], p[1] - v.position[1]) <= v.diameter_mm / 2 + tol / 2:
                return ("via", i)
        selected = {k for kind, k in self.sel if kind == "track"}
        best = None
        for i, t in enumerate(c.tracks):
            if t.layer in self.hidden:
                continue
            for q in (t.start, t.end):
                d = math.hypot(p[0] - q[0], p[1] - q[1])
                on_pad = any(pd.net == t.net and L._same(pd.position, q) for pd in c.pads)
                if on_pad and i not in selected:
                    continue                     # a pad's end: the part is what moves
                rank = 0 if i in selected else 1
                if d <= tol and (best is None or (rank, d) < best[0]):
                    best = ((rank, d), ("corner", (q, t.layer)))
        if best is not None:
            return best[1]
        for p_ in c.pads:
            if any(lid not in self.hidden for lid in p_.shapes) and \
                    max(abs(p[0] - p_.position[0]), abs(p[1] - p_.position[1])) <= \
                    L.pad_half(p_) + tol / 3:
                return ("pad", p_)
        hits = []
        for i, t in enumerate(c.tracks):
            if t.layer in self.hidden:
                continue
            d = L._project(p, t.start, t.end)[2]
            if d <= t.width_mm / 2 + tol:
                hits.append((t.layer != self.active_layer, d, i))
        if hits:
            return ("track", min(hits)[2])
        return None

    def _route_end(self, p):
        """Where the route's next corner goes for pointer ``p``: on copper of its net if
        near, else on the grid."""
        hit = self._copper_at(p, self._route["net"] if self._route else None)
        return hit[0] if hit else (_snap(p[0]), _snap(p[1]))

    def _copper_at(self, p, net: Optional[str] = None, layer: Optional[int] = None):
        """(point, net, width or None) of copper to start or end a route on near ``p``:
        a track end, a pad, a via, or a point on a track."""
        c = self.copper
        tol = PICK_PX * self.px()
        layer = self.active_layer if layer is None else layer
        for v in c.vias:
            if (net is None or v.net == net) and \
                    math.hypot(p[0] - v.position[0], p[1] - v.position[1]) <= v.diameter_mm / 2 + tol:
                return v.position, v.net, None
        for t in c.tracks:
            if t.layer != layer or (net is not None and t.net != net):
                continue
            for q in (t.start, t.end):
                if math.hypot(p[0] - q[0], p[1] - q[1]) <= tol:
                    return q, t.net, t.width_mm
        for pd in c.pads:
            if layer in pd.shapes and (net is None or pd.net == net) and \
                    max(abs(p[0] - pd.position[0]), abs(p[1] - pd.position[1])) <= L.pad_half(pd):
                return pd.position, pd.net, None
        for t in c.tracks:
            if t.layer != layer or (net is not None and t.net != net):
                continue
            _u, q, d = L._project(p, t.start, t.end)
            if d <= t.width_mm / 2 + tol:
                return (q[0], q[1]), t.net, t.width_mm
        return None

    # ------------------------------------------------------------ mouse
    def _scene(self, event) -> Tuple[float, float]:
        q = self.mapToScene(event.position().toPoint() if hasattr(event, "position")
                            else event.pos())
        return (q.x(), q.y())

    def _snapped(self, p, event) -> Tuple[float, float]:
        if event.modifiers() & Qt.ControlModifier:
            return p
        return (_snap(p[0]), _snap(p[1]))

    def mousePressEvent(self, event):
        if event.button() == Qt.MiddleButton or (self.copper is None and
                                                 event.button() == Qt.LeftButton):
            self._pan = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self.setCursor(Qt.ClosedHandCursor)
            return
        if self.copper is None:
            return
        p = self._scene(event)
        if event.button() == Qt.RightButton:
            if self._route is not None:
                self._finish_route()
            return
        if event.button() != Qt.LeftButton:
            return
        if self.tool == "route":
            self._route_click(p, event)
            return
        hit = self._pick(p)
        add = bool(event.modifiers() & Qt.ShiftModifier)
        if hit is None:
            if not add:
                self.sel = []
                self.redraw()
                self.selection_changed.emit()
            self._pan = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self.setCursor(Qt.ClosedHandCursor)
            return
        kind, obj = hit
        if kind == "pad":
            key = ("fp", obj.footprint)
        elif kind == "corner":
            key = None
        else:
            key = (kind, obj)
        if key is not None:
            if add:
                if key in self.sel:
                    self.sel.remove(key)
                else:
                    self.sel.append(key)
            elif key not in self.sel:
                self.sel = [key]
            self.redraw()
            self.selection_changed.emit()
        self._drag = {"kind": kind, "obj": obj, "from": self._snapped(p, event),
                      "before": self.copper.copy(), "moved": False}

    def mouseMoveEvent(self, event):
        if self.copper is None and self._pan is None:
            return
        if self._pan is not None:
            now = event.position() if hasattr(event, "position") else QPointF(event.pos())
            d = now - self._pan
            self._pan = now
            self.horizontalScrollBar().setValue(int(self.horizontalScrollBar().value() - d.x()))
            self.verticalScrollBar().setValue(int(self.verticalScrollBar().value() - d.y()))
            return
        p = self._scene(event)
        self._cursor = p
        self.cursor_moved.emit(*p)
        if self._route is not None:
            self.redraw()
            return
        dr = self._drag
        if dr is None:
            return
        to = self._snapped(p, event)
        dx, dy = to[0] - dr["from"][0], to[1] - dr["from"][1]
        if not dr["moved"] and math.hypot(dx, dy) < 1e-9:
            return
        dr["moved"] = True
        # Each move starts again from the copper as it was, so a drag is one edit.
        c = dr["before"].copy()
        kind, obj = dr["kind"], dr["obj"]
        if kind == "corner":
            q, layer = obj
            L.move_corner(c, q, (q[0] + dx, q[1] + dy), layer)
        elif kind == "via":
            v = c.vias[obj]
            L.move_via(c, v, (v.position[0] + dx, v.position[1] + dy))
        elif kind == "track":
            off = L.move_track(c, c.tracks[obj], dx, dy)
            self.copper = c
            self.redraw()
            self.message.emit(f"Pulled out {abs(off):.3f} mm: the leg {2 * abs(off):.3f} mm "
                              "longer")
            return
        elif kind == "pad":
            L.move_footprint(c, obj.footprint, dx, dy)
        self.copper = c
        self.redraw()
        self.message.emit(f"Δx {dx:+.3f} mm  Δy {dy:+.3f} mm")

    def mouseReleaseEvent(self, event):
        if self._pan is not None:
            self._pan = None
            self.unsetCursor()
            return
        dr = self._drag
        self._drag = None
        if dr is not None and dr["moved"]:
            if dr["kind"] == "track":
                self.sel = [("track", dr["obj"] + 1)]   # a joining piece went in before it
            self.sel = [s for s in self.sel if self._valid(s)]
            self.commit(dr["before"])
            self.selection_changed.emit()

    def mouseDoubleClickEvent(self, event):
        if self.copper is None or event.button() != Qt.LeftButton:
            return
        p = self._scene(event)
        if self.tool == "route":
            if self._route is not None:
                self._finish_route()
            return
        hit = self._pick(p)
        if hit is not None and hit[0] == "track":
            before = self.copper.copy()
            t = self.copper.tracks[hit[1]]
            L.split_track(self.copper, t, self._snapped(p, event))
            self.sel = [("track", hit[1]), ("track", hit[1] + 1)]
            self.commit(before)
            self.selection_changed.emit()
            self.message.emit("A corner put in: drag it to bend the track.")

    # ------------------------------------------------------------ routing
    def set_tool(self, tool: str):
        if self._route is not None:
            self._finish_route()
        self.tool = tool
        self.setCursor(Qt.CrossCursor if tool == "route" else Qt.ArrowCursor)
        self.message.emit("Route: click copper to start, click corners, click copper of the "
                          "same net (or double-click) to end; V adds a via; Esc stops."
                          if tool == "route" else
                          "Select: drag corners, tracks, vias or parts; double-click a "
                          "track to add a corner; Delete removes.")

    def _route_click(self, p, event):
        if self._route is None:
            hit = self._copper_at(p)
            if hit is None:
                self.message.emit(f"Start a route on copper on {self.layer_name(self.active_layer)}"
                                  " (a track, pad or via): pick its layer in Layer.")
                return
            q, net, width = hit
            self._route = {"net": net, "layer": self.active_layer,
                           "width": width or self.route_width, "points": [q],
                           "before": self.copper.copy(), "start": q}
            self.message.emit(f"Routing {net} on {self.layer_name(self.active_layer)}")
            self.redraw()
            return
        r = self._route
        q = self._route_end(p)
        r["points"].append(q)
        hit = self._copper_at(p, r["net"])
        if hit is not None and not L._same(hit[0], r["start"]) and len(r["points"]) > 1:
            self._finish_route()
            return
        self.redraw()

    def _finish_route(self):
        r = self._route
        self._route = None
        if r is None:
            return
        pts = r["points"]
        new = L.add_track(self.copper, r["net"], r["layer"], r["width"], pts)
        if new:
            n = len(self.copper.tracks)
            self.sel = [("track", k) for k in range(n - len(new), n)]
            self.commit(r["before"])
            self.selection_changed.emit()
        else:
            self.redraw()

    def _route_via(self):
        """A via at the route's last corner; the route carries on on the next signal layer."""
        r = self._route
        if r is None or len(self.signal_ids) < 2:
            return
        at = r["points"][-1]
        L.add_track(self.copper, r["net"], r["layer"], r["width"], r["points"])
        L.add_via(self.copper, r["net"], at, [lid for lid, _n in self.layers])
        i = self.signal_ids.index(r["layer"]) if r["layer"] in self.signal_ids else 0
        r["layer"] = self.signal_ids[(i + 1) % len(self.signal_ids)]
        self.active_layer = r["layer"]
        r["points"] = [at]
        r["start"] = at
        self.redraw()
        self.message.emit(f"Via in: routing {r['net']} on {self.layer_name(r['layer'])}")
        self.selection_changed.emit()

    # ------------------------------------------------------------ keys
    def keyPressEvent(self, event):
        k = event.key()
        if k in (Qt.Key_F, Qt.Key_Home):
            self.fit()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom(1.25)
        elif k == Qt.Key_Minus:
            self.zoom(0.8)
        elif k == Qt.Key_Escape:
            if self._route is not None:
                self._finish_route()
            elif self.sel:
                self.sel = []
                self.redraw()
                self.selection_changed.emit()
        elif k == Qt.Key_V and self._route is not None:
            self._route_via()
        elif k == Qt.Key_S and not event.modifiers():
            self.tool_key.emit("select")
        elif k == Qt.Key_X and not event.modifiers():
            self.tool_key.emit("route")
        elif k in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selected()
        else:
            super().keyPressEvent(event)

    def delete_selected(self):
        if self.copper is None:
            return
        tracks, vias = self.selected_tracks(), self.selected_vias()
        if not tracks and not vias:
            return
        before = self.copper.copy()
        L.delete(self.copper, tracks, vias)
        self.sel = []
        self.commit(before)
        self.selection_changed.emit()


# ---------------------------------------------------------------------------- the tab

class LayoutEditor(QWidget):
    """The Layout tab: the canvas, its tools and layers above it, and beside it what is
    selected and each channel leg's length."""

    edited = Signal()
    rebuild_requested = Signal()
    message = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.canvas = LayoutCanvas(self)
        self.channels = []
        self.delay_per_mm: Dict[str, float] = {}     # channel -> s/mm, from the last run
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 2, 4, 2)
        self.tool_group = QButtonGroup(self)
        self.tool_buttons = {}
        for key, text, tip in (("select", "Select", "Select and drag corners, tracks, vias "
                                "and parts (S)"),
                               ("route", "Route", "Draw new track from copper (X)")):
            b = QToolButton()
            b.setText(text)
            b.setCheckable(True)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, k=key: self.set_tool(k))
            self.tool_group.addButton(b)
            self.tool_buttons[key] = b
            bar.addWidget(b)
        self.tool_buttons["select"].setChecked(True)
        bar.addSpacing(10)
        bar.addWidget(QLabel("Layer"))
        self.cmb_layer = QComboBox()
        self.cmb_layer.setToolTip("The layer drawn on top and routed on")
        self.cmb_layer.currentIndexChanged.connect(self._layer_picked)
        bar.addWidget(self.cmb_layer)
        bar.addWidget(QLabel("Width"))
        self.spin_width = QDoubleSpinBox()
        self.spin_width.setRange(0.03, 5.0)
        self.spin_width.setDecimals(3)
        self.spin_width.setSingleStep(0.01)
        self.spin_width.setSuffix(" mm")
        self.spin_width.setValue(0.2)
        self.spin_width.setToolTip("A new route's width, where it does not start on a track")
        self.spin_width.valueChanged.connect(lambda v: setattr(self.canvas, "route_width", v))
        bar.addWidget(self.spin_width)
        bar.addSpacing(10)
        self.layer_boxes = QHBoxLayout()
        bar.addLayout(self.layer_boxes)
        bar.addStretch(1)
        b_fit = QPushButton("Fit (F)")
        b_fit.setToolTip("Show the whole board")
        b_fit.clicked.connect(self.canvas.fit)
        bar.addWidget(b_fit)
        self.btn_rebuild = QPushButton("Rebuild from schematic")
        self.btn_rebuild.setToolTip("Throw the layout's edits away and lay the board out "
                                    "from the schematic again")
        self.btn_rebuild.clicked.connect(self.rebuild_requested)
        bar.addWidget(self.btn_rebuild)

        side = QWidget()
        sv = QVBoxLayout(side)
        sv.setContentsMargins(4, 4, 4, 4)
        self.lbl_state = QLabel()
        self.lbl_state.setWordWrap(True)
        sv.addWidget(self.lbl_state)
        sv.addWidget(QLabel("<b>Channel legs</b>"))
        self.tbl_legs = QTableWidget(0, 5)
        self.tbl_legs.setHorizontalHeaderLabels(("Channel", "Leg", "Length", "Vias", "P−N"))
        self.tbl_legs.verticalHeader().setVisible(False)
        self.tbl_legs.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_legs.setSelectionMode(QAbstractItemView.NoSelection)
        hdr = self.tbl_legs.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)      # a long channel name gives way
        self.tbl_legs.setWordWrap(True)
        sv.addWidget(self.tbl_legs, 1)
        sv.addWidget(QLabel("<b>Selected</b>"))
        self.sel_form_host = QWidget()
        self.sel_form = QFormLayout(self.sel_form_host)
        self.sel_form.setContentsMargins(0, 0, 0, 0)
        sv.addWidget(self.sel_form_host)
        self.lbl_sel = QLabel("Nothing selected. Click a track, via or part.")
        self.lbl_sel.setWordWrap(True)
        sv.addWidget(self.lbl_sel)
        self.cmb_sel_layer = QComboBox()
        self.cmb_sel_layer.setToolTip("Move the selected tracks to this layer")
        self.cmb_sel_layer.activated.connect(self._sel_layer)
        self.spin_sel_width = QDoubleSpinBox()
        self.spin_sel_width.setRange(0.03, 5.0)
        self.spin_sel_width.setDecimals(3)
        self.spin_sel_width.setSingleStep(0.01)
        self.spin_sel_width.setSuffix(" mm")
        self.spin_sel_width.setKeyboardTracking(False)
        self.spin_sel_width.setToolTip("The selected tracks' width")
        self.spin_sel_width.valueChanged.connect(self._sel_width)
        self.sel_form.addRow("Width", self.spin_sel_width)
        self.sel_form.addRow("Layer", self.cmb_sel_layer)
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.clicked.connect(self.canvas.delete_selected)
        self.sel_form.addRow(self.btn_delete)
        self.sel_form_host.setVisible(False)
        self.lbl_cursor = QLabel()
        self.lbl_cursor.setStyleSheet("color: #9aa3ad;")
        sv.addWidget(self.lbl_cursor)
        sv.addStretch(0)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.canvas)
        split.addWidget(side)
        split.setStretchFactor(0, 1)
        split.setSizes([900, 300])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(bar)
        lay.addWidget(split, 1)

        self.canvas.edited.connect(self._edited)
        self.canvas.selection_changed.connect(self._show_selection)
        self.canvas.cursor_moved.connect(
            lambda x, y: self.lbl_cursor.setText(f"x {x:.3f}  y {y:.3f} mm"))
        self.canvas.message.connect(self.message)
        self.canvas.tool_key.connect(self.set_tool)
        self._show_state()

    # ------------------------------------------------------------ data
    @property
    def copper(self) -> Optional[L.Copper]:
        return self.canvas.copper

    def set_board(self, copper: L.Copper, built):
        self.channels = list(built.setup.si_channels)
        self.canvas.set_copper(copper, built.snap.stackup, built.plane_ids)
        self._fill_layers()
        self._fill_legs()
        self._show_state()
        self._show_selection()

    def clear_board(self, hint: str = "Simulate (F5) lays the schematic out as a board here."):
        self.canvas.clear_board(hint)
        self.channels = []
        self.tbl_legs.setRowCount(0)
        self._show_state()

    def set_tool(self, tool: str):
        self.tool_buttons[tool].setChecked(True)
        self.canvas.set_tool(tool)

    def _fill_layers(self):
        c = self.canvas
        self.cmb_layer.blockSignals(True)
        self.cmb_layer.clear()
        self.cmb_sel_layer.clear()
        for lid in c.signal_ids:
            self.cmb_layer.addItem(c.layer_name(lid), lid)
            self.cmb_sel_layer.addItem(c.layer_name(lid), lid)
        i = self.cmb_layer.findData(c.active_layer)
        self.cmb_layer.setCurrentIndex(max(0, i))
        self.cmb_layer.blockSignals(False)
        while self.layer_boxes.count():
            w = self.layer_boxes.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        for lid, name in c.layers:
            if lid not in c.signal_ids:
                continue
            box = QCheckBox(name)
            box.setChecked(lid not in c.hidden)
            col = c.color(lid).name()
            box.setStyleSheet(f"QCheckBox {{ color: {col}; }}")
            box.setToolTip(f"Show {name}")
            box.toggled.connect(lambda on, lid=lid: self._toggle_layer(lid, on))
            self.layer_boxes.addWidget(box)

    def _toggle_layer(self, lid: int, on: bool):
        (self.canvas.hidden.discard if on else self.canvas.hidden.add)(lid)
        self.canvas.redraw()

    def _layer_picked(self, _i):
        lid = self.cmb_layer.currentData()
        if lid is not None:
            self.canvas.active_layer = lid
            self.canvas.redraw()

    def _edited(self):
        self._fill_legs()
        self._show_state()
        self._show_selection()
        self.edited.emit()

    def _show_state(self):
        c = self.copper
        if c is None:
            self.lbl_state.setText("No board yet: Simulate (F5) lays the schematic out.")
            self.btn_rebuild.setEnabled(False)
            return
        self.btn_rebuild.setEnabled(c.edited)
        if c.edited:
            self.lbl_state.setText("<span style='color:#f5a524'><b>Edited by hand.</b></span> "
                                   "Simulate (F5) solves the copper as it is here.")
        else:
            self.lbl_state.setText("As laid out from the schematic. Double-click a track twice "
                                   "and drag the piece between out to make a bump (its leg "
                                   "longer), then Simulate (F5) to see the effect.")

    def _fill_legs(self):
        c = self.copper
        if c is None:
            self.tbl_legs.setRowCount(0)
            return
        legs = L.legs(c, self.channels)
        self.tbl_legs.setRowCount(len(legs))
        by_ch: Dict[str, List[L.Leg]] = {}
        for leg in legs:
            by_ch.setdefault(leg.channel, []).append(leg)
        for r, leg in enumerate(legs):
            pair = by_ch[leg.channel]
            diff = ""
            tip = ""
            if len(pair) == 2 and leg.label == "P":
                d = pair[0].length_mm - pair[1].length_mm
                diff = f"{d:+.3f} mm"
                per = self.delay_per_mm.get(leg.channel)
                if per:
                    diff += f"\n{abs(d) * per * 1e12:.1f} ps"
                    tip = "The skew at the delay per mm of the last simulation"
            cells = (leg.channel, leg.label or "—", f"{leg.length_mm:.3f} mm", str(leg.vias),
                     diff)
            for k, text in enumerate(cells):
                it = QTableWidgetItem(text)
                if tip:
                    it.setToolTip(tip)
                self.tbl_legs.setItem(r, k, it)
        self.tbl_legs.resizeRowsToContents()

    def _show_selection(self):
        cv = self.canvas
        if cv.copper is None or not cv.sel:
            self.sel_form_host.setVisible(False)
            self.lbl_sel.setText("Nothing selected. Click a track, via or part; Shift+click "
                                 "adds to the selection.")
            return
        tracks, vias = cv.selected_tracks(), cv.selected_vias()
        fps = [k for kind, k in cv.sel if kind == "fp"]
        lines = []
        if tracks:
            nets = sorted({t.net for t in tracks})
            length = sum(L.track_length(t) for t in tracks)
            lines.append(f"{len(tracks)} track piece(s) on {', '.join(nets)}: "
                         f"{length:.3f} mm")
            whole = L.net_length(cv.copper, nets)
            lines.append(f"Net length: {whole:.3f} mm")
        for v in vias:
            lines.append(f"Via {v.id} on {v.net}: drill {v.drill_mm:g} mm, pad "
                         f"{v.diameter_mm:g} mm")
        for ref in fps:
            fp = next((f for f in cv.copper.footprints if f.reference == ref), None)
            if fp is not None:
                lines.append(f"{ref} ({fp.value}): drag it to move its pads; the tracks on "
                             "them follow")
        self.lbl_sel.setText("<br>".join(lines))
        self.sel_form_host.setVisible(bool(tracks) or bool(vias))
        self.spin_sel_width.setEnabled(bool(tracks))
        self.cmb_sel_layer.setEnabled(bool(tracks))
        if tracks:
            self.spin_sel_width.blockSignals(True)
            self.spin_sel_width.setValue(tracks[0].width_mm)
            self.spin_sel_width.blockSignals(False)
            i = self.cmb_sel_layer.findData(tracks[0].layer)
            self.cmb_sel_layer.setCurrentIndex(max(0, i))

    def _sel_width(self, v: float):
        cv = self.canvas
        tracks = cv.selected_tracks()
        if not tracks or all(abs(t.width_mm - v) < 1e-9 for t in tracks):
            return
        before = cv.copper.copy()
        L.set_width(cv.copper, tracks, v)
        cv.commit(before)

    def _sel_layer(self, _i):
        cv = self.canvas
        lid = self.cmb_sel_layer.currentData()
        tracks = cv.selected_tracks()
        if lid is None or not tracks or all(t.layer == lid for t in tracks):
            return
        before = cv.copper.copy()
        L.set_layer(cv.copper, tracks, lid)
        cv.commit(before)
