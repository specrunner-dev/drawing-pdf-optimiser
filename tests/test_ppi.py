"""Placed PPI calculation tests."""
from __future__ import annotations

import shutil
import subprocess

import pikepdf
import pytest

from drawing_pdf_optimiser.ppi import placed_min_ppi_by_objnum


def test_placed_ppi_synthetic(synthetic_high_ppi_pdf):
    with pikepdf.open(synthetic_high_ppi_pdf) as pdf:
        m = placed_min_ppi_by_objnum(pdf)
    assert m, "expected at least one placed image"
    ppi = min(m.values())
    assert 148 <= ppi <= 152, f"expected ~150 ppi, got {ppi}"


@pytest.mark.skipif(shutil.which("pdfimages") is None, reason="poppler not installed")
def test_ppi_agrees_with_pdfimages(synthetic_high_ppi_pdf):
    with pikepdf.open(synthetic_high_ppi_pdf) as pdf:
        ours = placed_min_ppi_by_objnum(pdf)
    rows = subprocess.run(
        ["pdfimages", "-list", str(synthetic_high_ppi_pdf)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    poppler: dict[int, float] = {}
    for line in rows[2:]:
        cols = line.split()
        if len(cols) < 8 or cols[2] != "image":
            continue
        interp_i = next(i for i, x in enumerate(cols) if x in ("yes", "no") and i >= 8)
        obj = int(cols[interp_i + 1])
        ppi = min(float(cols[interp_i + 3]), float(cols[interp_i + 4]))
        poppler[obj] = min(ppi, poppler.get(obj, 1e9))
    ours_by_num = {k[0]: v for k, v in ours.items()}
    for obj, p_pop in poppler.items():
        assert obj in ours_by_num
        assert abs(ours_by_num[obj] - p_pop) / p_pop < 0.02, (ours_by_num[obj], p_pop)