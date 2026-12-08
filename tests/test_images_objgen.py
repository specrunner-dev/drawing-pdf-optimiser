"""Image step resolves XObjects by (object number, generation)."""
from __future__ import annotations

import collections

import pikepdf
import pytest
from PIL import Image

from drawing_pdf_optimiser import images as images_mod
from drawing_pdf_optimiser.images import run_image_step
from drawing_pdf_optimiser.presets import PRESETS
from tests.conftest import _make_page_with_image


def test_image_step_resolves_generation_one_xobject(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "gen1_src.pdf"
    pil = Image.new("RGB", (600, 400), color=(80, 120, 200))
    pdf = pikepdf.new()
    _make_page_with_image(pdf, pil, (1 * 72) / 600)
    pdf.save(src)
    pdf.close()

    with pikepdf.open(src) as pdf:
        img = next(
            o
            for o in pdf.objects
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == pikepdf.Name.Image
        )
        objgen = (img.objgen[0], img.objgen[1] + 1)
        stale = (img.objgen[0], 0)

    real_open = pikepdf.open

    class _PdfProxy:
        def __init__(self, inner: pikepdf.Pdf) -> None:
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def _live_image(self) -> pikepdf.Stream:
            return next(
                o
                for o in self._inner.objects
                if isinstance(o, pikepdf.Stream)
                and o.get("/Subtype") == pikepdf.Name.Image
                and o.objgen[0] == objgen[0]
            )

        def get_object(self, ref, *args):
            if isinstance(ref, int) and not args:
                ref = (ref, 0)
            if isinstance(ref, tuple) and ref == objgen:
                return self._live_image()
            if ref == stale and objgen[1] != 0:
                raise KeyError("generation 0 is stale")
            return self._inner.get_object(ref, *args)

        def close(self) -> None:
            self._inner.close()

    def open_proxy(path, *a, **k):
        return _PdfProxy(real_open(path, *a, **k))

    monkeypatch.setattr(pikepdf, "open", open_proxy)
    monkeypatch.setattr(
        images_mod,
        "placed_min_ppi_by_objnum",
        lambda _pdf: {objgen: 600.0},
    )
    monkeypatch.setattr(
        images_mod,
        "classify_and_maybe_drop_masks",
        lambda _pdf, _mp, drop=False: (
            collections.Counter(),
            collections.Counter(),
            [],
            [],
            [],
        ),
    )

    out = tmp_path / "gen1_out.pdf"
    target = PRESETS["best"].image_target_ppi
    assert target is not None
    stats = run_image_step(str(src), str(out), target, drop_flat_masks=True)
    assert stats["resampled"] >= 1
    assert out.is_file()