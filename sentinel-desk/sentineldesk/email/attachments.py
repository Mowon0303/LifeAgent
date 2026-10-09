from __future__ import annotations

import codecs
import html
import importlib
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".ics", ".log"}
HTML_SUFFIXES = {".html", ".htm"}
TEXT_CONTENT_TYPES = {"text/plain", "text/csv", "text/tab-separated-values", "text/calendar", "text/markdown", "application/json"}

# Chinese mail routinely declares gb2312 while using characters only GBK/GB18030
# define; decoding with the declared codec turns those into replacement marks.
# gb18030 is a strict superset of both, so widen to it.
_CHARSET_ALIASES = {"gb2312": "gb18030", "gbk": "gb18030", "x-gbk": "gb18030", "cp936": "gb18030", "ks_c_5601-1987": "cp949"}


@dataclass(frozen=True)
class ParsedAttachment:
    name: str
    text: str
    content_type: str
    warnings: tuple[str, ...] = ()


def parse_attachment_file(path: str | Path, *, base_dir: str | Path | None = None) -> ParsedAttachment:
    source = Path(path)
    if not source.is_absolute() and base_dir is not None:
        source = Path(base_dir) / source
    suffix = source.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return ParsedAttachment(source.name, _read_text(source), f"text/{suffix.lstrip('.') or 'plain'}")
    if suffix in HTML_SUFFIXES:
        text = _html_to_text(_read_text(source))
        return ParsedAttachment(source.name, text, "text/html")
    if suffix == ".pdf":
        return _parse_pdf(source)
    return ParsedAttachment(source.name, "", "application/octet-stream", ("unsupported_attachment_type",))


def parse_attachment_files(paths: list[str] | tuple[str, ...], *, base_dir: str | Path | None = None) -> list[ParsedAttachment]:
    return [parse_attachment_file(path, base_dir=base_dir) for path in paths]


def parse_attachment_bytes(name: str, data: bytes, *, content_type: str = "", charset: str | None = None) -> ParsedAttachment:
    """Parse an attachment that is already in memory (a MIME part fetched over
    IMAP) with the same type rules as an attachment file on disk."""
    suffix = Path(name).suffix.lower()
    content_type = content_type.lower()
    if suffix in HTML_SUFFIXES or content_type == "text/html":
        return ParsedAttachment(name, _html_to_text(decode_mime_text(data, charset)), "text/html")
    if suffix in TEXT_SUFFIXES or content_type in TEXT_CONTENT_TYPES:
        return ParsedAttachment(name, decode_mime_text(data, charset), content_type or f"text/{suffix.lstrip('.') or 'plain'}")
    if suffix == ".pdf" or content_type == "application/pdf":
        return _parse_pdf_source(name, io.BytesIO(data))
    return ParsedAttachment(name, "", content_type or "application/octet-stream", ("unsupported_attachment_type",))


def decode_mime_text(data: bytes, charset: str | None = None) -> str:
    """Decode MIME text bytes. Uses the declared charset (widened per
    ``_CHARSET_ALIASES``); with none declared, tries UTF-8 then GB18030, which
    covers unlabelled Chinese mail."""
    if charset:
        name = _CHARSET_ALIASES.get(charset.strip().lower(), charset.strip().lower())
        try:
            codecs.lookup(name)
        except LookupError:
            name = ""
        if name:
            return data.decode(name, errors="replace")
    for name in ("utf-8", "gb18030"):
        try:
            return data.decode(name)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _html_to_text(value: str) -> str:
    without_scripts = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    without_tags = re.sub(r"(?s)<[^>]+>", " ", without_scripts)
    return re.sub(r"\s+", " ", html.unescape(without_tags)).strip()


def _parse_pdf(path: Path) -> ParsedAttachment:
    return _parse_pdf_source(path.name, str(path))


def _parse_pdf_source(name: str, source: Any) -> ParsedAttachment:
    parser = _load_pdf_parser()
    if parser is None:
        return ParsedAttachment(name, "", "application/pdf", ("pdf_parser_unavailable",))
    try:
        reader = parser(source)
        pages = getattr(reader, "pages", [])
        text = "\n".join((page.extract_text() or "") for page in pages)
    except Exception:
        return ParsedAttachment(name, "", "application/pdf", ("pdf_parse_failed",))
    return ParsedAttachment(name, text, "application/pdf")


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
