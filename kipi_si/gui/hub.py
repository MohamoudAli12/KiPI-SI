"""The start screen of KiPI-SI on its own: a Schematic and a Board, and the files of each
opened lately.

The start screen stays open while you work, so you can open as many schematic and board
windows as you like, all in this one process. Closing it while any of them is open only
hides it; KiPI-SI quits when its last window closes. Starting KiPI-SI again, or Start screen
in a board or schematic window, brings it back.

The KiCad plugin has no start screen: KiCad's button opens the board in the PCB editor.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, List, Optional

from qtpy.QtCore import QEvent, QSize, Qt
from qtpy.QtGui import QPixmap
from qtpy.QtWidgets import (QApplication, QGridLayout, QHBoxLayout, QLabel, QListWidget,
                            QListWidgetItem, QMessageBox, QPushButton, QSizePolicy,
                            QToolButton, QVBoxLayout, QWidget)

from kipi_si import __version__

log = logging.getLogger(__name__)

_hub: Optional["Hub"] = None
#: Makes a board window's InstalledTool (KiCad's part models, ...): set by the entry point,
#: which alone knows the sources (see tests/core/test_layering.py).
board_tool: Optional[Callable[[], object]] = None
#: The board and schematic windows opened here (or by the entry point), kept alive by this
#: list until they are closed and have nothing left running.
_windows: List[QWidget] = []


def current() -> Optional["Hub"]:
    """The start screen, if it has been made."""
    return _hub


def show_hub() -> "Hub":
    """Show the start screen above other windows, making it the first time."""
    global _hub
    from kipi_si.gui.identity import tag_window
    from kipi_si.gui.single_instance import bring_to_front
    if _hub is None:
        _hub = Hub()
        tag_window(_hub)
    _hub.refresh()
    bring_to_front(_hub)
    return _hub


def _busy(win) -> bool:
    """Whether ``win`` (a board window) still has a background task running."""
    for name in ("_task", "_model_task"):
        task = getattr(win, name, None)
        try:
            if task is not None and task.isRunning():
                return True
        except RuntimeError:            # its C++ object is gone
            pass
    return False


def keep(win) -> None:
    """Keep ``win`` alive, and let go of the windows closed since that have finished."""
    def alive(w):
        try:
            return w.isVisible() or _busy(w)
        except RuntimeError:
            return False
    _windows[:] = [w for w in _windows if alive(w)]
    _windows.append(win)


def windows() -> List[QWidget]:
    """The board and schematic windows that are open."""
    out = []
    for w in _windows:
        try:
            if w.isVisible():
                out.append(w)
        except RuntimeError:
            pass
    return out


def busy() -> bool:
    """Whether any board window still has a background task running (see gui/app.py)."""
    return any(_busy(w) for w in _windows)


def open_board(path: Optional[str] = None, source=None):
    """A new board window: empty, as KiPI-SI on its own starts; reading the board file
    ``path`` once it shows; or showing ``source``'s board."""
    from kipi_si.gui.identity import tag_window
    from kipi_si.gui.main_window import MainWindow
    from kipi_si.gui.single_instance import bring_to_front
    win = MainWindow(source=source, tool=board_tool() if board_tool is not None else None)
    bring_to_front(win)     # shows it
    tag_window(win)
    keep(win)
    if path:
        win.when_ready(lambda: win.open_path(path))
    return win


def open_schematic(path: Optional[str] = None, parent: Optional[QWidget] = None):
    """A new schematic window, empty or with the schematic file ``path``; None (said in a
    message) if ``path`` cannot be read."""
    from kipi_si.gui.identity import tag_window
    from kipi_si.gui.single_instance import bring_to_front
    from kipi_si.schematic.gui import open_window
    try:
        win = open_window(path)
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning("Cannot open schematic %s: %s", path, e)
        QMessageBox.warning(parent, "KiPI-SI", f"Cannot open {path}:\n{e}")
        return None
    bring_to_front(win)
    tag_window(win)
    keep(win)
    return win


def _big_button(text: str, tip: str, icon: str, parent: QWidget) -> QToolButton:
    from kipi_si.gui import icons
    b = QToolButton(parent)
    b.setText(text)
    b.setToolTip(tip)
    b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
    b.setIconSize(QSize(40, 40))
    b.setMinimumSize(QSize(240, 120))
    b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    font = b.font()
    font.setPointSizeF(font.pointSizeF() * 1.3)
    font.setBold(True)
    b.setFont(font)
    icons.attach(b, icon)
    return b


class Hub(QWidget):
    """The start screen."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        from kipi_si.gui import about, icons
        self.setWindowTitle("KiPI-SI")

        title = QLabel(f"<b style='font-size:16pt'>KiPI-SI</b>&nbsp;&nbsp;"
                       f"<span>{__version__}</span>", self)
        head = QHBoxLayout()
        icon = about.icon_path()
        if icon is not None:
            logo = QLabel(self)
            logo.setPixmap(QPixmap(str(icon)).scaled(40, 40, Qt.KeepAspectRatio,
                                                     Qt.SmoothTransformation))
            head.addWidget(logo)
        head.addWidget(title)
        head.addStretch(1)

        self.btn_schematic = _big_button(
            "Schematic", "Draw a channel (drivers, lines, vias, receivers), lay it out and "
            "simulate it", "schematic", self)
        self.btn_schematic.clicked.connect(lambda: open_schematic(parent=self))
        self.btn_board = _big_button(
            "Board", "Open a board (KiCad, Altium, or a saved snapshot) for power and signal "
            "integrity", "board", self)
        self.btn_board.clicked.connect(lambda: open_board())

        self.list_schematics = QListWidget(self)
        self.list_schematics.itemClicked.connect(
            lambda item: self._open_recent(item, open_schematic))
        self.list_boards = QListWidget(self)
        self.list_boards.itemClicked.connect(lambda item: self._open_recent(item, open_board))

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.addWidget(self.btn_schematic, 0, 0)
        grid.addWidget(self.btn_board, 0, 1)
        grid.addWidget(QLabel("Recent schematics", self), 1, 0)
        grid.addWidget(QLabel("Recent boards", self), 1, 1)
        grid.addWidget(self.list_schematics, 2, 0)
        grid.addWidget(self.list_boards, 2, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_help = QPushButton("Help", self)
        icons.attach(self.btn_help, "help")
        self.btn_help.setToolTip("Open the KiPI-SI user guide in your browser")
        self.btn_help.clicked.connect(self._help)
        foot.addWidget(self.btn_help)
        self.btn_about = QPushButton("About", self)
        icons.attach(self.btn_about, "info")
        self.btn_about.setToolTip("Version, author and project links")
        self.btn_about.clicked.connect(lambda: about.AboutDialog(self).exec())
        foot.addWidget(self.btn_about)
        self.btn_deps: Optional[QPushButton] = None
        if about.launcher_command() is not None:
            self.btn_deps = QPushButton("Manage dependencies…", self)
            self.btn_deps.setToolTip("Close KiPI-SI and open its setup, to add or remove "
                                     "PARDISO or reinstall KiPI-SI's packages; KiPI-SI starts "
                                     "again afterwards")
            self.btn_deps.clicked.connect(self._manage_dependencies)
            foot.addWidget(self.btn_deps)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)
        lay.addLayout(head)
        lay.addLayout(grid, 1)
        lay.addLayout(foot)
        self.resize(620, 480)
        self.refresh()

    # ------------------------------------------------------------ recent files
    def refresh(self) -> None:
        """List the recent files again (another window may have opened or saved one)."""
        from kipi_si.gui import recent
        self._fill(self.list_schematics, recent.schematics(), "No recent schematics")
        self._fill(self.list_boards, recent.boards(), "No recent boards")

    @staticmethod
    def _fill(widget: QListWidget, paths: List[str], empty: str) -> None:
        widget.clear()
        for p in paths:
            item = QListWidgetItem(Path(p).name, widget)
            item.setToolTip(p)
            item.setData(Qt.UserRole, p)
        if not paths:
            item = QListWidgetItem(empty, widget)
            item.setFlags(Qt.NoItemFlags)

    def _open_recent(self, item: QListWidgetItem, opener) -> None:
        path = item.data(Qt.UserRole)
        if path:
            if opener is open_schematic:
                open_schematic(path, parent=self)
            else:
                opener(path)

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self.refresh()
        super().changeEvent(event)

    # ------------------------------------------------------------ footer
    def _help(self):
        from kipi_si.gui.help import open_help
        open_help(self)

    def _manage_dependencies(self):
        from kipi_si.gui.about import start_setup
        if start_setup(self):
            QApplication.instance().closeAllWindows()

    # ------------------------------------------------------------ close
    def closeEvent(self, event):
        """With other windows open, only hide: KiPI-SI quits when its last window closes."""
        if windows():
            event.ignore()
            self.hide()
            return
        super().closeEvent(event)
