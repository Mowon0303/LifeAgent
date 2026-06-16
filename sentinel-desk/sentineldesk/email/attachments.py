from __future__ import annotations

import html
import importlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sentineldesk.vision.ocr import VisionOcrResult, ocr_image_file, ocr_pdf_pages


TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".ics", ".log"}
HTML_SUFFIXES = {".html", ".htm"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}


@dataclass(frozen=True)
class ParsedAttachment:
    name: str
    text: str
    content_type: str
    warnings: tuple[str, ...] = ()
    metadata: dict[str, str] = field(default_factory=dict)


def parse_attachment_file(path: str | Path, *, base_dir: str | Path | None = None) -> ParsedAttachment:
    source = Path(path)
    if not source.is_absolute() and base_dir is not None:
        source = Path(base_dir) / source
    suffix = source.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return ParsedAttachment(source.name, _read_text(source), f"text/{suffix.lstrip('.') or 'plain'}")
    if suffix in HTML_SUFFIXES:
        text = _html_to_text(_read_text(source))
        return ParsedAttachment(source.name, text, "text/html", metadata={"modality": "html"})
    if suffix == ".pdf":
        return _parse_pdf(source)
    if suffix in IMAGE_SUFFIXES:
        return _parse_image(source)
    return ParsedAttachment(source.name, "", "application/octet-stream", ("unsupported_attachment_type",))


def parse_attachment_files(paths: list[str] | tuple[str, ...], *, base_dir: str | Path | None = None) -> list[ParsedAttachment]:
    return [parse_attachment_file(path, base_dir=base_dir) for path in paths]


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _html_to_text(value: str) -> str:
    without_scripts = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    without_tags = re.sub(r"(?s)<[^>]+>", " ", without_scripts)
    return re.sub(r"\s+", " ", html.unescape(without_tags)).strip()


def _parse_pdf(path: Path) -> ParsedAttachment:
    parser = _load_pdf_parser()
    if parser is None:
        ocr = ocr_pdf_pages(path)
        warnings = ("pdf_parser_unavailable", *ocr.warnings)
        return ParsedAttachment(path.name, ocr.text, "application/pdf", warnings, _ocr_metadata(ocr, modality="scanned_pdf_ocr"))
    try:
        reader = parser(str(path))
        pages = getattr(reader, "pages", [])
        text = "\n".join((page.extract_text() or "") for page in pages)
    except Exception:
        ocr = ocr_pdf_pages(path)
        warnings = ("pdf_parse_failed", *ocr.warnings)
        return ParsedAttachment(path.name, ocr.text, "application/pdf", warnings, _ocr_metadata(ocr, modality="scanned_pdf_ocr"))
    if text.strip():
        return ParsedAttachment(path.name, text, "application/pdf", metadata={"modality": "pdf_text", "parser": "pdf_text"})
    ocr = ocr_pdf_pages(path)
    warnings = ("pdf_text_empty", *ocr.warnings)
    return ParsedAttachment(path.name, ocr.text, "application/pdf", warnings, _ocr_metadata(ocr, modality="scanned_pdf_ocr"))


def _parse_image(path: Path) -> ParsedAttachment:
    ocr = ocr_image_file(path)
    content_type = f"image/{path.suffix.lower().lstrip('.') or 'unknown'}"
    return ParsedAttachment(path.name, ocr.text, content_type, ocr.warnings, _ocr_metadata(ocr, modality="image_ocr"))


def _ocr_metadata(result: VisionOcrResult, *, modality: str) -> dict[str, str]:
    metadata = result.metadata(modality=modality)
    metadata["trust_label"] = "visual_derived_needs_review"
    return metadata


def _load_pdf_parser() -> Any | None:
    for module_name in ("pypdf", "PyPDF2"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        reader = getattr(module, "PdfReader", None)
        if reader is not None:
            return reader
    return None
