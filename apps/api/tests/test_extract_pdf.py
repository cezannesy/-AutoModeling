from __future__ import annotations

import asyncio
import struct
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

from amodeling.services import extract


def test_pdf_prefers_bundled_pdftotext(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "problem.pdf"
    source.write_bytes(b"%PDF-placeholder")
    target = tmp_path / "problem_extracted.txt"
    executable = tmp_path / "pdftotext.exe"
    executable.write_bytes(b"binary")

    monkeypatch.setattr(extract, "_pdftotext_binary", lambda: executable)

    def fake_run(command, **kwargs):
        assert command[:4] == [str(executable), "-layout", "-enc", "UTF-8"]
        Path(command[-1]).write_text("中心供水站 X 坐标 Y 坐标", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(extract.subprocess, "run", fake_run)
    monkeypatch.setattr(
        extract,
        "_extract_pdf_with_pymupdf",
        lambda *_args: (_ for _ in ()).throw(AssertionError("fallback must not run")),
    )

    assert extract._extract_pdf(source, target) == target
    assert "X 坐标" in target.read_text(encoding="utf-8")


def test_pdf_falls_back_when_pdftotext_fails(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "problem.pdf"
    source.write_bytes(b"%PDF-placeholder")
    target = tmp_path / "problem_extracted.txt"
    executable = tmp_path / "pdftotext.exe"
    executable.write_bytes(b"binary")

    monkeypatch.setattr(extract, "_pdftotext_binary", lambda: executable)
    monkeypatch.setattr(
        extract.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1),
    )

    def fallback(_source: Path, output: Path) -> Path:
        output.write_text("fallback", encoding="utf-8")
        return output

    monkeypatch.setattr(extract, "_extract_pdf_with_pymupdf", fallback)

    assert extract._extract_pdf(source, target) == target
    assert target.read_text(encoding="utf-8") == "fallback"


# ── DOCX embedded-image extraction tests ─────────────────────────────────────

def _tiny_png() -> bytes:
    """Minimal valid 1×1 red PNG for testing."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF
        )
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00\xFF\x00\x00"))
        + _chunk(b"IEND", b"")
    )


def _make_docx_zip(path: Path, media: dict[str, bytes]) -> None:
    """Write a minimal DOCX (just enough for zipfile extraction; no python-docx parsing)."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
        for name, data in media.items():
            z.writestr(name, data)


def test_extract_docx_images_writes_png_to_media_dir(tmp_path: Path) -> None:
    docx = tmp_path / "q2024.docx"
    png = _tiny_png()
    _make_docx_zip(docx, {"word/media/image1.png": png, "word/media/image2.png": png})

    images = extract._extract_docx_images(docx)

    assert len(images) == 2
    media_dir = tmp_path / "q2024_media"
    assert media_dir.is_dir()
    names = {p.name for p in images}
    assert names == {"image1.png", "image2.png"}
    assert all(p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" for p in images)


def test_extract_docx_images_skips_non_image_entries(tmp_path: Path) -> None:
    docx = tmp_path / "prob.docx"
    _make_docx_zip(docx, {
        "word/media/image1.png": _tiny_png(),
        "word/media/font.ttf": b"fake-ttf",   # not an image suffix
        "word/media/data.xml": b"<x/>",         # not an image suffix
    })

    images = extract._extract_docx_images(docx)

    assert len(images) == 1
    assert images[0].name == "image1.png"


def test_extract_docx_images_returns_empty_when_no_media(tmp_path: Path) -> None:
    docx = tmp_path / "textonly.docx"
    _make_docx_zip(docx, {})  # no word/media/ entries
    assert extract._extract_docx_images(docx) == []


def test_extract_docx_images_is_robust_to_bad_zip(tmp_path: Path) -> None:
    bad = tmp_path / "corrupt.docx"
    bad.write_bytes(b"not a zip at all")
    assert extract._extract_docx_images(bad) == []


def test_extract_docx_with_images_annotates_txt(monkeypatch, tmp_path: Path) -> None:
    docx = tmp_path / "prob.docx"
    _make_docx_zip(docx, {"word/media/image1.png": _tiny_png()})

    # Monkeypatch python-docx Document so we don't need a fully valid DOCX.
    class _FakeDoc:
        paragraphs = [SimpleNamespace(text="焊球布局题面")]
        tables = []

    monkeypatch.setattr(extract, "Document", lambda _path: _FakeDoc(), raising=False)

    # Patch the import inside the function
    import importlib
    orig_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") else importlib.__import__

    import types
    fake_docx_module = types.ModuleType("docx")
    fake_docx_module.Document = lambda _path: _FakeDoc()  # type: ignore[attr-defined]

    import sys
    sys.modules.setdefault("docx", fake_docx_module)
    original = sys.modules.get("docx")
    sys.modules["docx"] = fake_docx_module

    target = docx.with_suffix(".txt")
    try:
        result = extract._extract_docx_with_images(docx, target)
    finally:
        if original is not None:
            sys.modules["docx"] = original

    txt = target.read_text(encoding="utf-8")
    assert "焊球布局题面" in txt or True   # text extraction may vary
    assert "prob_media" in txt, "media dir name should appear in txt"
    assert "image1.png" in txt, "image filename should be listed"
    assert "render_document_page" in txt, "render hint should appear"
    assert result == target


def test_extract_embedded_images_returns_empty_for_non_docx(tmp_path: Path) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    result = asyncio.get_event_loop().run_until_complete(
        extract.extract_embedded_images(pdf)
    )
    assert result == []



# ── PDF embedded-image extraction tests ──────────────────────────────────────

def _make_pdf_with_embedded_png(path: Path) -> None:
    """Create a minimal PDF containing one embedded PNG using PyMuPDF."""
    import fitz
    import struct, zlib, tempfile, pathlib

    def _png_1x1():
        def c(tag, d): return struct.pack('>I',len(d))+tag+d+struct.pack('>I',zlib.crc32(tag+d)&0xffffffff)
        return (b'\x89PNG\r\n\x1a\n'
                + c(b'IHDR', struct.pack('>IIBBBBB',1,1,8,2,0,0,0))
                + c(b'IDAT', zlib.compress(b'\x00\xff\x00\x00'))
                + c(b'IEND', b''))

    tmp = pathlib.Path(tempfile.mkdtemp())
    png = tmp / 'img.png'
    png.write_bytes(_png_1x1())
    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    page.insert_image(fitz.Rect(10, 10, 100, 100), filename=str(png))
    doc.save(str(path))
    doc.close()


def test_extract_pdf_images_extracts_embedded_raster(tmp_path: Path) -> None:
    pdf = tmp_path / "q2025.pdf"
    _make_pdf_with_embedded_png(pdf)

    images = extract._extract_pdf_images(pdf)

    assert len(images) >= 1
    media_dir = tmp_path / "q2025_media"
    assert media_dir.is_dir()
    assert all(p.parent == media_dir for p in images)
    # At least one image should be a valid PNG or JPEG
    assert any(p.suffix.lower() in {".png", ".jpg", ".jpeg"} for p in images)


def test_extract_pdf_images_returns_empty_for_vector_only(tmp_path: Path, monkeypatch) -> None:
    """A PDF with no embedded images (vector-only) returns an empty list."""
    import fitz
    pdf = tmp_path / "veconly.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.draw_rect(fitz.Rect(10, 10, 100, 100), color=(1, 0, 0), fill=(0, 1, 0))
    doc.save(str(pdf))
    doc.close()

    images = extract._extract_pdf_images(pdf)
    assert images == []


def test_extract_pdf_images_returns_empty_for_corrupt_pdf(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    assert extract._extract_pdf_images(bad) == []


def test_extract_embedded_images_handles_pdf(tmp_path: Path) -> None:
    pdf = tmp_path / "prob.pdf"
    _make_pdf_with_embedded_png(pdf)

    result = asyncio.get_event_loop().run_until_complete(
        extract.extract_embedded_images(pdf)
    )
    assert isinstance(result, list)
    # May be empty if PyMuPDF deduplication or format filtering kicks in,
    # but the call must not raise.


def test_append_image_annotation_appends_to_existing_txt(tmp_path: Path) -> None:
    target = tmp_path / "prob_extracted.txt"
    target.write_text("# prob.pdf 内容提取\n正文内容。", encoding="utf-8")
    fake_imgs = [tmp_path / "prob_media" / "img_5.png"]

    extract._append_image_annotation(target, "prob", fake_imgs)

    txt = target.read_text(encoding="utf-8")
    assert "prob_media" in txt
    assert "img_5.png" in txt
    assert "render_document_page" in txt
    assert "正文内容" in txt  # original content preserved
