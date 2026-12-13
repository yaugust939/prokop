"""Скраббер содержимого кандидатов: секреты, почта, телефон, длинные цифры.

Кандидат в навык уходит на диск профиля и потенциально — в индекс навыков,
поэтому перед записью текст прогоняется через маскировку. Базовая маскировка
секретов уже есть в gateway (``mask_secrets``); здесь она дополняется
персональными данными, которые в навыке не нужны.
"""

from __future__ import annotations

import re

from prokop.gateway.response import mask_secrets

EMAIL_MASK = "[EMAIL]"
PHONE_MASK = "[PHONE]"
DIGITS_MASK = "[DIGITS]"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

#: Кандидат в телефон: цифры, пробелы, дефисы и скобки (длину проверяем отдельно).
_PHONE_CANDIDATE_RE = re.compile(r"(?<![\w])\+?\d[\d\s\-()]{8,18}\d(?![\w])")

#: Длинные числовые последовательности: счета, карты, штрихкоды.
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{12,}(?!\d)")

#: Допустимая длина номера в цифрах (РФ — 11, международный — до 15).
PHONE_MIN_DIGITS = 10
PHONE_MAX_DIGITS = 15


def _mask_phone(match: "re.Match[str]") -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if PHONE_MIN_DIGITS <= len(digits) <= PHONE_MAX_DIGITS:
        return PHONE_MASK
    return match.group(0)


def redact(text: str) -> str:
    """Замаскировать секреты и персональные данные в тексте."""
    if not text:
        return text or ""
    result = mask_secrets(text)
    result = _EMAIL_RE.sub(EMAIL_MASK, result)
    result = _PHONE_CANDIDATE_RE.sub(_mask_phone, result)
    result = _LONG_DIGITS_RE.sub(DIGITS_MASK, result)
    return result
