"""Cadcomp pool shutdown, timeouts, and content size caps."""
from __future__ import annotations

import time
from pathlib import Path

import pikepdf
import pytest

import drawing_pdf_optimiser.cadcomp as cadcomp_mod
import drawing_pdf_optimiser.content_limits as content_limits
import drawing_pdf_optimiser.visual_verify as vv
from drawing_pdf_optimiser.cadcomp import (
    register_active_cadcomp_pool,
    run_cadcomp,
    terminate_active_cadcomp_pool,
)
from drawing_pdf_optimiser.content_limits import (
    PAGE_CONTENT_TOO_LARGE,
    PageContentTooLarge,
)
from drawing_pdf_optimiser.errors import CadcompPageTimeout
from drawing_pdf_optimiser.fastparse import _page_bytes
from drawing_pdf_optimiser.visual_verify import _MAX_TEXT_ALL_FILE_BYTES, _load_text_all_payload


@pytest.mark.needs_spawn
def test_over_cap_page_aborts_cadcomp_in_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import zlib

    monkeypatch.setenv("DPO_MAX_DECOMPRESSED_PAGE_CONTENT_BYTES", "64")
    monkeypatch.setattr(cadcomp_mod, "choose_cadcomp_workers", lambda **_: 1)
    inflated = b"0 " * 50_000
    compressed = zlib.compress(inflated)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    stream = pdf.make_stream(compressed)
    stream.Filter = pikepdf.Name.FlateDecode
    page.obj.Contents = stream
    src = tmp_path / "huge.pdf"
    out = tmp_path / "out.pdf"
    pdf.save(src)
    pdf.close()
    with pytest.raises(PageContentTooLarge, match=PAGE_CONTENT_TOO_LARGE):
        run_cadcomp(str(src), str(out))
    assert not out.exists()


def test_over_cap_page_aborts_cadcomp_inprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import zlib

    cap = 64
    monkeypatch.setattr(content_limits, "MAX_DECOMPRESSED_PAGE_CONTENT_BYTES", cap)
    monkeypatch.setattr(
        "drawing_pdf_optimiser.fastparse.MAX_DECOMPRESSED_PAGE_CONTENT_BYTES",
        cap,
    )
    monkeypatch.setattr(cadcomp_mod, "choose_cadcomp_workers", lambda **_: 0)
    inflated = b"0 " * 50_000
    compressed = zlib.compress(inflated)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    stream = pdf.make_stream(compressed)
    stream.Filter = pikepdf.Name.FlateDecode
    page.obj.Contents = stream
    src = tmp_path / "huge.pdf"
    out = tmp_path / "out.pdf"
    pdf.save(src)
    pdf.close()
    with pytest.raises(PageContentTooLarge, match=PAGE_CONTENT_TOO_LARGE):
        run_cadcomp(str(src), str(out))
    assert not out.exists()


def test_page_content_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import drawing_pdf_optimiser.fastparse as fp
    import zlib

    cap = 64
    monkeypatch.setattr(fp, "MAX_DECOMPRESSED_PAGE_CONTENT_BYTES", cap)
    monkeypatch.setattr(content_limits, "MAX_DECOMPRESSED_PAGE_CONTENT_BYTES", cap)
    inflated = b"0 " * 50_000
    compressed = zlib.compress(inflated)
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    stream = pdf.make_stream(compressed)
    stream.Filter = pikepdf.Name.FlateDecode
    page.obj.Contents = stream
    with pytest.raises(PageContentTooLarge):
        _page_bytes(page)
    pdf.close()


def test_deflate_bomb_aborts_before_full_allocation(monkeypatch: pytest.MonkeyPatch):
    import zlib

    from drawing_pdf_optimiser.content_limits import read_stream_bytes_bounded

    cap = 512
    huge = b"x" * 200_000
    comp = zlib.compress(huge)
    pdf = pikepdf.new()
    stream = pdf.make_stream(comp)
    stream.Filter = pikepdf.Name.FlateDecode
    budget = [cap]
    with pytest.raises(PageContentTooLarge):
        read_stream_bytes_bounded(stream, budget=budget)
    pdf.close()


def test_cadcomp_page_timeout(monkeypatch: pytest.MonkeyPatch, synthetic_vector_pdf, tmp_path: Path):
    out = tmp_path / "out.pdf"

    def _timeout_pool(pool, func, tasks, **kwargs):
        time.sleep(0.05)
        cadcomp_mod._terminate_cadcomp_pool(pool)
        raise CadcompPageTimeout(
            "Compressing linework took too long on one page. The original was not changed."
        )

    monkeypatch.setattr(cadcomp_mod, "choose_cadcomp_workers", lambda **_: 1)
    monkeypatch.setattr(cadcomp_mod, "_pool_apply_all", _timeout_pool)
    with pytest.raises(CadcompPageTimeout):
        run_cadcomp(str(synthetic_vector_pdf), str(out))
    terminate_active_cadcomp_pool()
    assert not out.exists()


def test_terminate_active_cadcomp_pool(monkeypatch: pytest.MonkeyPatch):
    import multiprocessing as mp

    terminated = {"n": 0}
    pool = mp.get_context("spawn").Pool(1)
    register_active_cadcomp_pool(pool)
    monkeypatch.setattr(
        cadcomp_mod,
        "_terminate_cadcomp_pool",
        lambda p: terminated.__setitem__("n", terminated["n"] + 1),
    )
    terminate_active_cadcomp_pool()
    assert terminated["n"] == 1


def test_text_all_payload_cap(tmp_path: Path):
    big = tmp_path / "big.json"
    big.write_bytes(b"[" + b'"x"' + b"," + b"x" * (_MAX_TEXT_ALL_FILE_BYTES) + b"]")
    with pytest.raises(RuntimeError, match="too large"):
        _load_text_all_payload(big)


def test_text_all_payload_must_be_str_list(tmp_path: Path):
    path = tmp_path / "bad.json"
    path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="bad text payload"):
        _load_text_all_payload(path)