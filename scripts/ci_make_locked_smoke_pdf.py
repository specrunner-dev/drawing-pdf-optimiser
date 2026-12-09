"""Build an owner-restricted AES PDF for the frozen Windows optimise smoke (CI only)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pikepdf

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPO_ROOT / "tests" / "fixtures" / "two_page_lines.pdf"


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: ci_make_locked_smoke_pdf.py OUTPUT.pdf", file=sys.stderr)
        return 2
    out = Path(sys.argv[1])
    source = Path(os.environ.get("DPO_CI_LOCKED_SOURCE", DEFAULT_SOURCE))
    if not source.is_file():
        print(f"source PDF not found: {source}", file=sys.stderr)
        return 2
    plain = out.with_suffix(".plain.pdf")
    with pikepdf.open(source) as pdf:
        with pdf.open_metadata() as meta:
            meta["dc:title"] = "CI locked smoke"
            meta["pdf:PDFVersion"] = "1.4"
        pdf.save(plain, min_version="1.4")
    with pikepdf.open(plain) as pdf:
        if pdf.pages:
            page = pdf.pages[0]
            head = pdf.make_stream(b"q\n")
            tail = pdf.make_stream(b"Q\n")
            existing = page.obj.get("/Contents", None)
            if existing is None:
                streams: list = [head, tail]
            elif isinstance(existing, pikepdf.Array):
                streams = [head, *list(existing), tail]
            else:
                streams = [head, existing, tail]
            page.obj.Contents = pikepdf.Array(streams)
            page.obj.Resources = pikepdf.Dictionary(
                {
                    "/ProcSet": pikepdf.Array([pikepdf.Name.PDF]),
                }
            )
        pdf.save(
            out,
            encryption=pikepdf.Encryption(
                user="",
                owner="ci-owner-secret",
                R=6,
                allow=pikepdf.Permissions(extract=False, modify_other=False),
            ),
        )
    plain.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())