#!/usr/bin/env python3
"""Run Good/Better/Best on public benchmark sets and compare to pinned targets (±1%)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from drawing_pdf_optimiser import optimise  # noqa: E402
from drawing_pdf_optimiser.verify_checks import verify_output  # noqa: E402

TARGETS_PATH = ROOT / "docs" / "benchmark-targets.json"
TOLERANCE = 0.01


def find_pdf(name: str) -> Path | None:
    for sub in ("revit", "autocad"):
        p = ROOT / "bench" / sub / name
        if p.is_file():
            return p
    return None


def main() -> int:
    if not TARGETS_PATH.is_file():
        print("missing docs/benchmark-targets.json")
        return 1
    expected = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
    report: dict = {"sets": {}, "failures": []}
    rc = 0
    for name, targets in expected.items():
        src = find_pdf(name)
        if src is None:
            report["sets"][name] = {"skipped": "not downloaded"}
            continue
        orig = src.stat().st_size
        report["sets"][name] = {"original_bytes": orig, "presets": {}}
        for preset, exp in targets.items():
            out = src.with_name(f"_acceptance_{preset}.pdf")
            if out.exists():
                out.unlink()
            t0 = time.monotonic()
            r = optimise(str(src), str(out), preset=preset)
            elapsed = time.monotonic() - t0
            got = r.bytes_out if r.success else None
            row = {
                "expected": exp,
                "got": got,
                "seconds": round(elapsed, 1),
                "success": r.success,
                "verify_ok": r.verify_ok,
                "fallback_pages": r.fallback_pages,
            }
            if got is not None:
                row["pct_diff"] = round(abs(got - exp) / exp, 4)
                if abs(got - exp) / exp > TOLERANCE:
                    rc = 1
                    report["failures"].append(f"{name} {preset}: {got} vs {exp}")
                v = verify_output(str(src), str(out))
                row["verify"] = v.ok
                if not v.ok:
                    rc = 1
            else:
                rc = 1
                report["failures"].append(f"{name} {preset}: {r.message}")
            report["sets"][name]["presets"][preset] = row
            if out.exists():
                out.unlink()
    out_path = ROOT / "bench" / "acceptance_report.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())