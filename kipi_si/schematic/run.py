"""Solve a built schematic's channels with the board engine (:func:`kipi_si.si.solver.
solve_channel`), one at a time, as the SI panel does for a board."""

from __future__ import annotations

from typing import Callable, Dict, Optional, Sequence, Union

from kipi_si.core.progress import NULL, ProgressReporter
from kipi_si.schematic.build import Built
from kipi_si.si.board import SIBoard
from kipi_si.si.solver import ChannelResult, SIError, solve_channel


def solve(built: Built, names: Optional[Sequence[str]] = None,
          progress: ProgressReporter = NULL,
          on_result: Optional[Callable[[str, Union[ChannelResult, str]], None]] = None
          ) -> Dict[str, Union[ChannelResult, str]]:
    """Solve ``names`` (default: every channel). Each channel's result, or the reason it
    could not be solved, is returned by name and passed to ``on_result`` as it is done."""
    board = SIBoard(built.snap, built.setup.ac.loss_tangent, built.setup.si.etch_mm)
    wanted = list(names) if names is not None else [c.name for c in built.setup.si_channels]
    out: Dict[str, Union[ChannelResult, str]] = {}
    for name in wanted:
        progress.check_cancel()
        try:
            result: Union[ChannelResult, str] = solve_channel(
                built.snap, built.setup, name, progress, board)
        except (SIError, ValueError) as e:
            result = str(e)
        out[name] = result
        if on_result is not None:
            on_result(name, result)
    return out
