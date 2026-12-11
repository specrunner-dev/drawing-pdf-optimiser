"""PyInstaller entry: worker/smoke paths without importing Tk."""
from __future__ import annotations

import multiprocessing as mp
import os
import sys
from pathlib import Path

_SPAWN_SMOKE_EXE_STEM = "drawingpdfoptimiserspawnsmoke"


def _is_spawn_smoke_executable() -> bool:
    name = sys.executable.replace("\\", "/").rsplit("/", 1)[-1]
    stem = name[:-4] if name.lower().endswith(".exe") else Path(name).stem
    return stem.lower() == _SPAWN_SMOKE_EXE_STEM


def _apply_smoke_cli_args() -> None:
    for arg in sys.argv[1:]:
        if arg.startswith("--dpo-smoke-pdf="):
            os.environ["DPO_SMOKE_PDF"] = arg.split("=", 1)[1]
        elif arg.startswith("--dpo-smoke-evidence="):
            os.environ["DPO_SMOKE_EVIDENCE"] = arg.split("=", 1)[1]
        elif arg.startswith("--dpo-smoke-out="):
            os.environ["DPO_SMOKE_OUT"] = arg.split("=", 1)[1]


if __name__ == "__main__":
    mp.freeze_support()
    if getattr(sys, "frozen", False):
        mp.set_executable(sys.executable)
    from drawing_pdf_optimiser.visual_verify import run_frozen_isolated_worker_if_requested

    run_frozen_isolated_worker_if_requested()
    _apply_smoke_cli_args()
    if os.environ.get("DPO_FROZEN_SPAWN_SMOKE") == "1" and mp.parent_process() is None:
        from drawing_pdf_optimiser.spawn_smoke import run_frozen_spawn_smoke

        run_frozen_spawn_smoke()
    if (
        os.environ.get("DPO_CADCOMP_POOL_SMOKE") == "1"
        or "--dpo-cadcomp-pool-smoke" in sys.argv
    ) and mp.parent_process() is None:
        from drawing_pdf_optimiser.shipped_smoke import run_cadcomp_pool_smoke_only

        run_cadcomp_pool_smoke_only()
    if mp.parent_process() is None:
        from drawing_pdf_optimiser.frozen_optimise_smoke import (
            can_run_frozen_optimise_smoke,
            run_frozen_optimise_smoke,
        )

        if can_run_frozen_optimise_smoke():
            run_frozen_optimise_smoke()
    if (
        os.environ.get("DPO_SHIPPED_EXE_SMOKE") == "1"
        or "--dpo-shipped-exe-smoke" in sys.argv
    ) and mp.parent_process() is None:
        os.environ.setdefault("DPO_SHIPPED_EXE_SMOKE", "1")
        from drawing_pdf_optimiser.shipped_smoke import run_shipped_exe_smoke

        run_shipped_exe_smoke()
    if mp.parent_process() is None and _is_spawn_smoke_executable():
        print(
            "DrawingPDFOptimiserSpawnSmoke needs a smoke flag to run (see CI).",
            file=sys.stderr,
        )
        sys.exit(2)
    if mp.parent_process() is None:
        from drawing_pdf_optimiser.gui import main

        main()