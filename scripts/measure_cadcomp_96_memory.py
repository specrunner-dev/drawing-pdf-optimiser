#!/usr/bin/env python3
"""Dev-only RSS probe: duplicates a tiny fixture to 96 pages; not representative of production drawing sets."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pikepdf
import psutil

from drawing_pdf_optimiser import cadcomp


def main() -> None:
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/two_page_lines.pdf"
    dupe = Path("/tmp/dpo_96page_good.pdf")
    with pikepdf.open(fixture) as src:
        pdf = pikepdf.new()
        for i in range(96):
            pdf.pages.append(src.pages[i % len(src.pages)])
        pdf.save(dupe)

    peak = {"per_worker": 0.0, "total": 0.0}
    stop = threading.Event()

    def poll() -> None:
        proc = psutil.Process()
        while not stop.is_set():
            kids = proc.children(recursive=True)
            if kids:
                avg = sum(c.memory_info().rss for c in kids) / len(kids) / (1024**2)
                peak["per_worker"] = max(peak["per_worker"], avg)
            total = proc.memory_info().rss / (1024**2) + sum(
                c.memory_info().rss for c in kids
            ) / (1024**2)
            peak["total"] = max(peak["total"], total)
            time.sleep(0.02)

    cadcomp.choose_cadcomp_workers = lambda **_: 6  # type: ignore[method-assign]
    t = threading.Thread(target=poll, daemon=True)
    t.start()
    t0 = time.perf_counter()
    stats = cadcomp.run_cadcomp(
        str(dupe), "/tmp/dpo_96page_out.pdf", preset="good", dots=True
    )
    stop.set()
    t.join(timeout=1)
    print(
        f"elapsed_s={time.perf_counter() - t0:.2f} parse_s={stats.get('parse_s')} "
        f"per_worker_peak_mib={peak['per_worker']:.1f} "
        f"total_peak_mib={peak['total']:.1f}"
    )


if __name__ == "__main__":
    main()