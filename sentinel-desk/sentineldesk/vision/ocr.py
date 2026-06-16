from __future__ import annotations

import importlib
from io import BytesIO
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class VisionOcrResult:
    text: str
    confidence: float = 0.0
    warnings: tuple[str, ...] = ()
    page_count: int = 0
    parser: str = "local_ocr"

    def metadata(self, *, modality: str) -> dict[str, str]:
        payload = {
            "modality": modality,
            "parser": self.parser,
            "ocr_confidence": f"{self.confidence:.2f}",
            "page_count": str(self.page_count),
        }
        if self.warnings:
            payload["parser_warnings"] = ",".join(self.warnings)
        return payload


def ocr_image_file(path: str | Path) -> VisionOcrResult:
    pil_image = _load_pil_image()
    pytesseract = _load_module("pytesseract")
    if pil_image is None or pytesseract is None:
        return VisionOcrResult("", warnings=("vision_ocr_unavailable",), page_count=1)
    try:
        with pil_image.open(path) as image:
            text = str(pytesseract.image_to_string(image) or "").strip()
            confidence = _tesseract_confidence(pytesseract, image)
    except Exception:
        return VisionOcrResult("", warnings=("vision_ocr_failed",), page_count=1)
    warnings = () if text else ("vision_ocr_empty",)
    return VisionOcrResult(text, confidence=confidence, warnings=warnings, page_count=1)


def ocr_image_bytes(payload: bytes) -> VisionOcrResult:
    pil_image = _load_pil_image()
    pytesseract = _load_module("pytesseract")
    if pil_image is None or pytesseract is None:
        return VisionOcrResult("", warnings=("vision_ocr_unavailable",), page_count=1)
    try:
        with pil_image.open(BytesIO(payload)) as image:
            text = str(pytesseract.image_to_string(image) or "").strip()
            confidence = _tesseract_confidence(pytesseract, image)
    except Exception:
        return VisionOcrResult("", warnings=("vision_ocr_failed",), page_count=1)
    warnings = () if text else ("vision_ocr_empty",)
    return VisionOcrResult(text, confidence=confidence, warnings=warnings, page_count=1)


def ocr_pdf_pages(path: str | Path, *, max_pages: int = 5) -> VisionOcrResult:
    pdfium = _load_module("pypdfium2")
    pil_image = _load_pil_image()
    pytesseract = _load_module("pytesseract")
    if pdfium is None or pil_image is None or pytesseract is None:
        return VisionOcrResult("", warnings=("vision_pdf_ocr_unavailable",), page_count=0, parser="local_pdf_ocr")
    texts: list[str] = []
    confidences: list[float] = []
    page_count = 0
    try:
        document = pdfium.PdfDocument(str(path))
        total_pages = min(len(document), max_pages)
        for page_index in range(total_pages):
            page_count += 1
            page = document[page_index]
            bitmap = page.render(scale=2)
            image = bitmap.to_pil()
            text = str(pytesseract.image_to_string(image) or "").strip()
            if text:
                texts.append(text)
            confidence = _tesseract_confidence(pytesseract, image)
            if confidence:
                confidences.append(confidence)
    except Exception:
        return VisionOcrResult("", warnings=("vision_pdf_ocr_failed",), page_count=page_count, parser="local_pdf_ocr")
    combined = "\n".join(texts).strip()
    warnings = () if combined else ("vision_pdf_ocr_empty",)
    confidence = sum(confidences) / len(confidences) if confidences else 0.0
    return VisionOcrResult(combined, confidence=confidence, warnings=warnings, page_count=page_count, parser="local_pdf_ocr")


def _load_module(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def _load_pil_image() -> Any | None:
    pil = _load_module("PIL.Image")
    return pil


def _tesseract_confidence(pytesseract: Any, image: Any) -> float:
    try:
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    except Exception:
        return 0.0
    values: list[float] = []
    for value in data.get("conf", []) if isinstance(data, dict) else []:
        try:
            score = float(value)
        except (TypeError, ValueError):
            continue
        if score >= 0:
            values.append(score / 100.0)
    if not values:
        return 0.0
    return sum(values) / len(values)
