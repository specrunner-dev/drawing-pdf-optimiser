"""Console smoke: optimise a permission-locked PDF inside the frozen spawn bundle."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pikepdf

from drawing_pdf_optimiser import __version__
from drawing_pdf_optimiser.errors import format_kept_original_result, user_message
from drawing_pdf_optimiser.pipeline import optimise
from drawing_pdf_optimiser.run_log import log_failure
from drawing_pdf_optimiser.visual_verify import (
    validated_smoke_pdf_in_path,
    validated_smoke_pdf_out_path,
)

_SPAWN_SMOKE_EXE_STEM = "DrawingPDFOptimiserSpawnSmoke"


def _executable_stem() -> str:
    normalized = sys.executable.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1]
    if name.lower().endswith(".exe"):
        return name[:-4]
    return Path(name).stem


def is_spawn_smoke_frozen_executable() -> bool:
    """True only in the PyInstaller SpawnSmoke console bundle, not the shipped GUI exe."""
    return (
        getattr(sys, "frozen", False)
        and _executable_stem() == _SPAWN_SMOKE_EXE_STEM
    )


def frozen_optimise_smoke_requested() -> bool:
    return "--dpo-frozen-optimise-smoke" in sys.argv[1:]


def can_run_frozen_optimise_smoke() -> bool:
    return is_spawn_smoke_frozen_executable() and frozen_optimise_smoke_requested()


def _parse_smoke_out_arg() -> str | None:
    for arg in sys.argv[1:]:
        if arg.startswith("--dpo-smoke-out="):
            return arg.split("=", 1)[1]
    return None


def _parse_smoke_pdf_arg() -> str | None:
    for arg in sys.argv[1:]:
        if arg.startswith("--dpo-smoke-pdf="):
            return arg.split("=", 1)[1]
    return None


def run_frozen_optimise_smoke() -> None:
    if not can_run_frozen_optimise_smoke():
        print("Frozen optimise smoke is only available in the SpawnSmoke build", file=sys.stderr)
        os._exit(2)

    raw_pdf = _parse_smoke_pdf_arg()
    raw_out = _parse_smoke_out_arg()
    if not raw_pdf or not raw_out:
        print("Missing --dpo-smoke-pdf= or --dpo-smoke-out=", file=sys.stderr)
        os._exit(2)

    try:
        pdf = str(validated_smoke_pdf_in_path(raw_pdf))
        out = str(validated_smoke_pdf_out_path(raw_out))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        os._exit(2)

    name = Path(pdf).name
    try:
        r = optimise(
            pdf,
            out,
            preset="good",
            verify=True,
            continue_on_locked=lambda _name: True,
            overwrite=True,
        )
    except Exception as exc:
        log_failure(
            getattr(exc, "dpo_step", "starting the run"),
            exc,
            file_name=name,
            version=__version__,
        )
        print(f"{name}: {user_message(exc)}", file=sys.stderr)
        os._exit(1)
    name = Path(r.in_path).name
    if not r.success:
        line = format_kept_original_result(name, r)
        print(line, file=sys.stderr)
        reason = line.split(": ", 1)[-1].strip()
        if len(reason) < 24:
            print("failure line missing a plain reason", file=sys.stderr)
        os._exit(1)

    out_path = Path(out)
    if not out_path.is_file():
        print("Optimise reported success but no output file was written", file=sys.stderr)
        os._exit(1)

    size_in = Path(pdf).stat().st_size
    size_out = out_path.stat().st_size
    if size_out > size_in:
        print(
            f"Output is larger than the input ({size_out} vs {size_in} bytes)",
            file=sys.stderr,
        )
        os._exit(1)

    with pikepdf.open(out_path) as saved:
        if not saved.is_encrypted:
            print("Output is not encrypted", file=sys.stderr)
            os._exit(1)
        if saved.allow.extract:
            print("Output no longer blocks copying text", file=sys.stderr)
            os._exit(1)
        if saved.allow.modify_other:
            print("Output no longer blocks editing", file=sys.stderr)
            os._exit(1)

    print(
        f"{name}: ok version={__version__} {size_in} -> {size_out} bytes encrypted",
        flush=True,
    )
    os._exit(0)