from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess

from ..config import settings

# Image suffixes that render_document_page accepts and that are meaningful for
# the multimodal model to inspect. EMF/WMF are Windows metafiles — we include
# them in the extraction so they are at least present in the workspace, but
# the vision tool may not render them; PNG/JPG/JPEG/WEBP always work.
_DOCX_IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif",
     ".emf", ".wmf"}
)


async def extract_uploaded(path: Path) -> Path | None:
    suffix = path.suffix.lower()
    if suffix not in {".pdf", ".docx", ".txt", ".md"}:
        return None
    target = path.with_name(path.stem + "_extracted.txt")
    if suffix in {".txt", ".md"}:
        target.write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        return target
    if suffix == ".pdf":
        txt = await asyncio.to_thread(_extract_pdf, path, target)
        # Extract embedded raster images from the PDF (best-effort; vector
        # graphics are not stored as images and cannot be extracted here — use
        # render_document_page to see those as part of the full-page render).
        imgs = await asyncio.to_thread(_extract_pdf_images, path)
        if imgs:
            _append_image_annotation(target, path.stem, imgs)
        return txt
    # DOCX: extract text AND embedded images in one thread call so the .txt
    # annotation can list the image files before returning.
    return await asyncio.to_thread(_extract_docx_with_images, path, target)

async def extract_embedded_images(path: Path) -> list[Path]:
    """Return the list of image files extracted (or already present) from *path*.

    DOCX figures live in ``word/media/`` inside the ZIP.  Text extraction alone
    drops every diagram: ``ocr_document_page`` only recovers glyphs, never
    geometry, relative positions or coordinates.  ``render_document_page``
    cannot open a DOCX either (PDF and image files only), so without this step
    a figure-bearing problem statement reaches the agents with its visual
    semantics lost and the analyst can only refuse to invent them.

    Writing the images next to the upload lets any step call
    ``render_document_page`` on the individual PNG/JPG and lets the multimodal
    model see the actual diagram.  Best-effort — a malformed or image-free
    document must never fail an upload.
    """
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return await asyncio.to_thread(_extract_docx_images, path)
    if suffix == ".pdf":
        return await asyncio.to_thread(_extract_pdf_images, path)
    return []


# ── DOCX helpers ──────────────────────────────────────────────────────────────

def _extract_docx_images(path: Path) -> list[Path]:
    """Extract ``word/media/*`` images from a DOCX into a sibling ``<stem>_media/`` dir.

    Returns the list of written image paths (may be empty if no media or on error).
    Idempotent: re-running overwrites existing files with the same content.
    """
    import zipfile

    out_dir = path.parent / f"{path.stem}_media"
    written: list[Path] = []
    try:
        with zipfile.ZipFile(path) as archive:
            media = [
                n for n in archive.namelist()
                if n.lower().startswith("word/media/")
                and Path(n).suffix.lower() in _DOCX_IMAGE_SUFFIXES
            ]
            if not media:
                return []
            out_dir.mkdir(parents=True, exist_ok=True)
            for member in sorted(media):
                dest = out_dir / Path(member).name
                dest.write_bytes(archive.read(member))
                written.append(dest)
    except Exception:
        pass
    return written


def _extract_docx_with_images(path: Path, target: Path) -> Path:
    """Extract text + embedded images from a DOCX; annotate the .txt with image paths."""
    from docx import Document  # type: ignore[import-untyped]

    # Extract images first so the annotation below can reference them.
    image_paths = _extract_docx_images(path)

    document = Document(path)
    parts = [f"# {path.name} 内容提取"]
    parts.extend(paragraph.text for paragraph in document.paragraphs if paragraph.text.strip())
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))

    if image_paths:
        media_dir_name = f"{path.stem}_media"
        parts.append(
            f"\n## 嵌入图像（已提取至 {media_dir_name}/，用 render_document_page 逐张读取）"
        )
        parts.append(
            "这些图像文件已保存到工作区，render_document_page 可直接打开每个文件，"
            "多模态模型会看到原始图像内容（几何形状、坐标、标注等），而非只有文字。"
        )
        for img in image_paths:
            parts.append(f"- {media_dir_name}/{img.name}")

    target.write_text("\n".join(parts), encoding="utf-8")
    return target


def _extract_docx(path: Path, target: Path) -> Path:
    """Text-only DOCX extraction (kept for backward compat; upload path uses _extract_docx_with_images)."""
    from docx import Document  # type: ignore[import-untyped]

    document = Document(path)
    parts = [f"# {path.name} 内容提取"]
    parts.extend(paragraph.text for paragraph in document.paragraphs if paragraph.text.strip())
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    target.write_text("\n".join(parts), encoding="utf-8")
    return target


# ── PDF helpers ───────────────────────────────────────────────────────────────

def _extract_pdf(path: Path, target: Path) -> Path:
    # Competition PDFs sometimes contain custom-encoded fonts without a usable
    # ToUnicode map. Prefer a system Poppler ``pdftotext`` when available and
    # retain PyMuPDF as the Python fallback.
    executable = _pdftotext_binary()
    if executable is not None:
        try:
            completed = subprocess.run(
                [str(executable), "-layout", "-enc", "UTF-8", str(path), str(target)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=120,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if completed.returncode == 0 and target.is_file() and target.stat().st_size:
                return target
        except (OSError, subprocess.SubprocessError):
            pass

    return _extract_pdf_with_pymupdf(path, target)


def _pdftotext_binary() -> Path | None:
    candidates: list[Path] = []
    located = shutil.which("pdftotext")
    if located:
        candidates.append(Path(located))
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _extract_pdf_with_pymupdf(path: Path, target: Path) -> Path:
    import fitz  # type: ignore[import-untyped]

    parts = [f"# {path.name} 内容提取"]
    with fitz.open(path) as document:
        for index, page in enumerate(document, 1):
            parts.append(f"\n## 第 {index} 页\n\n{page.get_text('text')}")
    target.write_text("\n".join(parts), encoding="utf-8")
    return target


def _extract_pdf_images(path: Path) -> list[Path]:
    """Extract embedded raster images from a PDF into a sibling ``<stem>_media/`` dir.

    Only embedded raster images are captured.  Vector graphics drawn directly in
    the PDF content stream are not image objects and cannot be extracted this
    way — use ``render_document_page`` to see the full page rendering instead.
    Deduplicates by xref so the same image embedded on multiple pages is written
    once.  Best-effort: a malformed or image-free PDF returns an empty list.
    """
    import fitz  # type: ignore[import-untyped]

    _RASTER_EXTS = {"png", "jpg", "jpeg", "bmp", "tiff", "gif", "webp"}
    out_dir = path.parent / f"{path.stem}_media"
    written: list[Path] = []
    seen_xrefs: set[int] = set()
    try:
        with fitz.open(str(path)) as doc:
            for page in doc:
                for img_info in page.get_images(full=True):
                    xref: int = img_info[0]
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    try:
                        base = doc.extract_image(xref)
                    except Exception:
                        continue
                    ext: str = base.get("ext", "png").lower()
                    if ext not in _RASTER_EXTS:
                        continue
                    out_dir.mkdir(parents=True, exist_ok=True)
                    dest = out_dir / f"img_{xref}.{ext}"
                    dest.write_bytes(base["image"])
                    written.append(dest)
    except Exception:
        pass
    return written


def _append_image_annotation(target: Path, stem: str, image_paths: list[Path]) -> None:
    """Append an image-file catalogue to an existing extracted-text file."""
    if not image_paths:
        return
    media_dir_name = f"{stem}_media"
    lines = [
        f"\n## 嵌入图像（已提取至 {media_dir_name}/，用 render_document_page 逐张读取）",
        "这些图像文件已保存到工作区，render_document_page 可直接打开每个文件，"
        "多模态模型会看到原始图像内容（几何形状、坐标、标注等），而非只有文字。",
    ]
    for img in image_paths:
        lines.append(f"- {media_dir_name}/{img.name}")
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    target.write_text(existing + "\n".join(lines), encoding="utf-8")
