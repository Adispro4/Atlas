"""Runs ``research.py`` for the preview of the builder, and ends when the dashboard does.

    python preview_process.py <process ID of the dashboard> <script> <arguments of the script>

The draft comes on the standard input. Unlike a job (``job_process.py``), nobody waits
for the answer once the dashboard is gone, so the process then ends itself.
"""

from __future__ import annotations

import os
import runpy
import sys
import threading
import time
from pathlib import Path


_CHECK_SECONDS = 0.5
_SYNCHRONIZE = 0x00100000


def _end_with(parent: int) -> None:
    """Wait until the process *parent* has ended, then end this one at once."""
    if sys.platform == "win32":
        import _winapi

        # Windows keeps the number of a parent that is gone, so the parent itself is waited for.
        try:
            handle = _winapi.OpenProcess(_SYNCHRONIZE, False, parent)
        except OSError:
            os._exit(1)  # it is gone already
        _winapi.WaitForSingleObject(handle, _winapi.INFINITE)
    else:
        while os.getppid() == parent:
            time.sleep(_CHECK_SECONDS)
    os._exit(1)


def main(argv: list[str]) -> None:
    """Run the script as ``python script arguments`` would."""
    parent, script, *arguments = argv
    threading.Thread(target=_end_with, args=(int(parent),), daemon=True).start()
    # Python put the folder of this file first on the path, where names such as "store" would hide others.
    sys.path[0] = str(Path(script).parent)
    sys.argv = [script, *arguments]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main(sys.argv[1:])
