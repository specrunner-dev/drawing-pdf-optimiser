"""CLI: optimise PDFs and print before/after sizes and fallback pages."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .errors import format_kept_original_result, user_message
from .pipeline import linework_skip_user_line, optimise, result_fallback_reason_lines
from .presets import PRESETS
from .run_log import log_failure


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Shrink architectural drawing-set PDFs on your PC.",
    )
    ap.add_argument("pdf", nargs="+", help="PDF files to optimise")
    ap.add_argument(
        "-p",
        "--preset",
        choices=tuple(PRESETS),
        default="good",
        help="Good, Better, or Best",
    )
    args = ap.parse_args(argv)
    rc = 0
    for path in args.pdf:
        try:
            r = optimise(path, preset=args.preset)
        except Exception as exc:
            log_failure(
                "starting the run", exc, file_name=Path(path).name, preset=args.preset
            )
            print(f"{Path(path).name}: {user_message(exc)}", file=sys.stderr)
            rc = 1
            continue
        name = Path(r.in_path).name
        if r.success and r.bytes_out is not None and r.percent_saved is not None:
            mib_in = r.bytes_in / 1_048_576
            mib_out = r.bytes_out / 1_048_576
            print(
                f"{name}: {mib_in:.2f} MiB -> {mib_out:.2f} MiB "
                f"({r.percent_saved:.1f}% saved) in {r.seconds:.1f} s"
            )
            print(f"  -> {r.out_path}")
            if r.fallback_pages:
                pages = ", ".join(map(str, r.fallback_pages))
                print(f"  Left as original on pages: {pages}")
                for reason_line in result_fallback_reason_lines(r):
                    print(reason_line)
            skip_line = linework_skip_user_line(r.details.get("cadcomp") or {})
            if skip_line:
                print(f"  {skip_line}")
        else:
            print(format_kept_original_result(name, r), file=sys.stderr)
            if r.fallback_pages:
                pages = ", ".join(map(str, r.fallback_pages))
                print(
                    f"  These pages did not match the original closely enough: {pages}",
                    file=sys.stderr,
                )
                for reason_line in result_fallback_reason_lines(r):
                    print(reason_line, file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    import multiprocessing as mp

    mp.freeze_support()
    from .visual_verify import run_frozen_isolated_worker_if_requested

    run_frozen_isolated_worker_if_requested()
    if getattr(sys, "frozen", False):
        mp.set_executable(sys.executable)
    raise SystemExit(main())