"""OCR-контур PROKOP: конфигурация и движок DeepSeek OCR API."""

from prokop.ocr.config import OcrConfig, ocr_config_from_dict
from prokop.ocr.engine import (
    CONTENT_TYPES,
    DeepSeekOcrEngine,
    OcrResult,
    guess_content_type,
    strip_layout_tokens,
    truncate_pages,
)

__all__ = [
    "CONTENT_TYPES",
    "DeepSeekOcrEngine",
    "OcrConfig",
    "OcrResult",
    "guess_content_type",
    "ocr_config_from_dict",
    "strip_layout_tokens",
    "truncate_pages",
]
