"""Shared fixtures: tiny synthetic PDFs."""
from __future__ import annotations

import io
import os
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _inprocess_pdfium_render(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Use in-process PDFium unless a test is marked needs_spawn."""
    if request.node.get_closest_marker("needs_spawn"):
        monkeypatch.delenv("DPO_INPROCESS_RENDER", raising=False)
    else:
        monkeypatch.setenv("DPO_INPROCESS_RENDER", "1")


@pytest.fixture(autouse=True)
def _private_log_dir(monkeypatch: pytest.MonkeyPatch, tmp_path_factory):
    """Keep test runs out of the real per-user log folder."""
    monkeypatch.setenv("DPO_LOG_DIR", str(tmp_path_factory.mktemp("dpo-log")))


@pytest.fixture(scope="session")
def fixtures_dir(tmp_path_factory) -> Path:
    d = FIXTURES
    d.mkdir(parents=True, exist_ok=True)
    return d


def _make_page_with_image(pdf: pikepdf.Pdf, pil: Image.Image, cm_scale: float) -> None:
    """One page: image drawn with cm [scale 0 0 scale x y] Do."""
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=90)
    img = pikepdf.Stream(pdf, buf.getvalue())
    img.Type = pikepdf.Name.XObject
    img.Subtype = pikepdf.Name.Image
    img.Width = pil.width
    img.Height = pil.height
    img.ColorSpace = pikepdf.Name.DeviceRGB
    img.BitsPerComponent = 8
    img.Filter = pikepdf.Name.DCTDecode
    img = pdf.make_indirect(img)
    resources = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": img})}
    )
    # Place 6 inch wide on page (432 pt) for 600px -> 100 ppi if scale maps pixels to pts
    s = cm_scale
    content = f"q {s * pil.width} 0 0 {s * pil.height} 50 50 cm /Im0 Do Q\n".encode()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream(content)


@pytest.fixture
def synthetic_high_ppi_pdf(fixtures_dir: Path) -> Path:
    path = fixtures_dir / "high_ppi_image.pdf"
    if path.exists():
        return path
    pil = Image.new("RGB", (600, 400), color=(80, 120, 200))
    pdf = pikepdf.new()
    # 600 px over 4 inches on page -> 150 ppi placed (600/(4*72)*72)... 
    # width pts = scale * width = 4*72 = 288, scale = 288/600
    scale = (4 * 72) / 600
    _make_page_with_image(pdf, pil, scale)
    pdf.save(path)
    pdf.close()
    return path


@pytest.fixture
def synthetic_masked_flat_pdf(fixtures_dir: Path) -> Path:
    path = fixtures_dir / "masked_flat.pdf"
    if path.exists():
        return path
    pil = Image.new("RGB", (200, 200), color=(200, 50, 50))
    pdf = pikepdf.new()
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=85)
    img = pikepdf.Stream(pdf, buf.getvalue())
    img.Type = pikepdf.Name.XObject
    img.Subtype = pikepdf.Name.Image
    img.Width, img.Height = 200, 200
    img.ColorSpace = pikepdf.Name.DeviceRGB
    img.BitsPerComponent = 8
    img.Filter = pikepdf.Name.DCTDecode
    mask_pil = Image.new("L", (200, 200), 254)
    mask_data = bytes(__import__("deflate").zlib_compress(mask_pil.tobytes(), 12))
    smask = pikepdf.Stream(pdf, mask_data)
    smask.Type = pikepdf.Name.XObject
    smask.Subtype = pikepdf.Name.Image
    smask.Width, smask.Height = 200, 200
    smask.ColorSpace = pikepdf.Name.DeviceGray
    smask.BitsPerComponent = 8
    smask.Filter = pikepdf.Name.FlateDecode
    smask = pdf.make_indirect(smask)
    img.SMask = smask
    img = pdf.make_indirect(img)
    scale = 2.0  # 400 pt wide
    resources = pikepdf.Dictionary({"/XObject": pikepdf.Dictionary({"/Im0": img})})
    content = f"q {scale * 200} 0 0 {scale * 200} 72 72 cm /Im0 Do Q\n".encode()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.obj.Resources = resources
    page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    pdf.close()
    return path


@pytest.fixture
def synthetic_vector_pdf(fixtures_dir: Path) -> Path:
    path = fixtures_dir / "two_page_lines.pdf"
    if path.exists():
        return path
    pdf = pikepdf.new()
    stream = b"0.5 w 100 100 m 500 100 l S 100 200 m 100 600 l S\n"
    for _ in range(2):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Contents = pdf.make_stream(stream)
    pdf.save(path)
    pdf.close()
    return path

@pytest.fixture
def compressible_pdf(tmp_path: Path) -> Path:
    """A small drawing-like PDF with plenty of repeated linework, so a run succeeds."""
    path = tmp_path / "compressible.pdf"
    pdf = pikepdf.new()
    lines = []
    for i in range(400):
        x = 20 + (i % 40) * 14.123456789
        y = 20 + (i // 40) * 70.987654321
        lines.append(f"0.5 w {x:.9f} {y:.9f} m {x + 10.123456789:.9f} {y + 0.000123456:.9f} l S")
    data = "\n".join(lines).encode()
    for _ in range(3):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj.Contents = pdf.make_stream(data)
    pdf.save(path, compress_streams=False)
    pdf.close()
    return path
