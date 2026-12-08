"""Console entry for frozen-build PDFium spawn smoke (CI / manual)."""
from __future__ import annotations

import multiprocessing as mp
import os
import sys
from pathlib import Path

from drawing_pdf_optimiser.visual_verify import render_grey_safe


def run_frozen_spawn_smoke() -> None:
    fixture = Path(os.environ.get("DPO_SMOKE_PDF", ""))
    if not fixture.is_file():
        sys.exit(2)
    os.environ.pop("DPO_FROZEN_SPAWN_SMOKE", None)
    os.environ.pop("DPO_INPROCESS_RENDER", None)
    arr = render_grey_safe(str(fixture.resolve()), 0, 100)
    os._exit(0 if arr is not None else 1)


def main() -> None:
    if os.environ.get("DPO_FROZEN_SPAWN_SMOKE") != "1":
        print("Set DPO_FROZEN_SPAWN_SMOKE=1", file=sys.stderr)
        sys.exit(2)
    run_frozen_spawn_smoke()


if __name__ == "__main__":
    mp.freeze_support()
    from drawing_pdf_optimiser.visual_verify import run_frozen_isolated_worker_if_requested

    run_frozen_isolated_worker_if_requested()
    if getattr(sys, "frozen", False):
        mp.set_executable(sys.executable)
    if os.environ.get("DPO_CADCOMP_POOL_SMOKE") == "1" and mp.parent_process() is None:
        from drawing_pdf_optimiser.shipped_smoke import run_cadcomp_pool_smoke_only

        run_cadcomp_pool_smoke_only()
    if mp.parent_process() is None:
        main()