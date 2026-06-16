"""Optional local vision helpers for attachment and screenshot evidence."""

from .ocr import VisionOcrResult, ocr_image_bytes, ocr_image_file, ocr_pdf_pages

__all__ = ["VisionOcrResult", "ocr_image_bytes", "ocr_image_file", "ocr_pdf_pages"]
