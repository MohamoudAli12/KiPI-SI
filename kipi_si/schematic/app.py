"""Open the schematic editor on its own, from a terminal or the standalone launcher's
Python:

    python -m kipi_si.schematic                 # a new, empty schematic
    python -m kipi_si.schematic link.kipi-sch.json

The same as ``python -m kipi_si --schematic`` (or with the file): KiPI-SI's own start, so
the Start screen, single instance and logging are KiPI-SI's.
"""

from __future__ import annotations

import argparse
from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m kipi_si.schematic",
                                 description="KiPI-SI schematic editor (experimental)")
    ap.add_argument("file", nargs="?", help="a schematic file to open")
    args = ap.parse_args(argv)
    from kipi_si.__main__ import SCHEMATIC_EXTENSION, main as kipi_si_main
    if args.file:
        if not args.file.lower().endswith(SCHEMATIC_EXTENSION):
            ap.error(f"the file must be a schematic (*{SCHEMATIC_EXTENSION})")
        return kipi_si_main([args.file])
    return kipi_si_main(["--schematic"])
