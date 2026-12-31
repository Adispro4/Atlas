"""``research.py`` at the time of the test, which ``Simulation.set_clock()`` writes to ``sim/clock``."""

from __future__ import annotations

import runpy
import sys
from datetime import datetime
from pathlib import Path

import time_machine


_ROOT = Path(__file__).resolve().parents[2]


if __name__ == "__main__":
    sys.path[0] = str(_ROOT)
    now = datetime.fromisoformat((Path.cwd() / "sim" / "clock").read_text(encoding="utf-8"))
    with time_machine.travel(now):
        runpy.run_path(str(_ROOT / "research.py"), run_name="__main__")
