"""Masked image and flat-mask dropping."""
from __future__ import annotations

import os
import tempfile

import pikepdf
import pytest

from drawing_pdf_optimiser.images import mask_constant_value, run_image_step
from PIL import Image


def test_mask_constant_flat():
    assert mask_constant_value(Image.new("L", (10, 10), 255)) == 255
    assert mask_constant_value(Image.new("L", (10, 10), 0)) == 0
    im = Image.new("L", (10, 10), 200)
    im.putpixel((0, 0), 201)
    assert mask_constant_value(im) is None


def test_image_step_drops_flat_mask(synthetic_masked_flat_pdf):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out.pdf")
        stats = run_image_step(
            str(synthetic_masked_flat_pdf), out, 100.0, drop_flat_masks=True
        )
        assert stats["masks_dropped"] >= 1
        with pikepdf.open(out) as pdf:
            for o in pdf.objects:
                if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image:
                    if o.get("/SMask") is None and o.get("/Filter") == pikepdf.Name.DCTDecode:
                        return
        pytest.fail("expected base image without SMask after flat drop")

def test_image_step_does_not_report_dropped_masks_when_keeping(synthetic_masked_flat_pdf):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out.pdf")
        stats = run_image_step(
            str(synthetic_masked_flat_pdf), out, 100.0, drop_flat_masks=False
        )
        assert stats["masks_dropped"] == 0
        with pikepdf.open(out) as pdf:
            assert any(
                isinstance(o, pikepdf.Stream)
                and o.get("/Subtype") == pikepdf.Name.Image
                and o.get("/SMask") is not None
                for o in pdf.objects
            )
