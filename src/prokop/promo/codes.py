"""Формат промокодов: ``PRK-<канал>-<4 знака>``.

Алфавит без похожих знаков (``0/O/1/I``), регистр и дефисы при вводе не
важны. Канал — префикс атрибуции (``OWN``/``ART``/``PTR``/``SPK`` или
собственный префикс партнёра), поэтому код выдаётся с каналом, а не
случайной строкой.
"""

from __future__ import annotations

import re
import secrets
from typing import Callable, Iterable, Optional

#: Алфавит кода без 0/O/1/I.
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

#: Длина случайной части кода.
TOKEN_LENGTH = 4

#: Известные каналы кампании.
CHANNELS = ("OWN", "ART", "PTR", "SPK")

#: Полный формат: префикс, канал 2–8 знаков, случайные 4 знака.
CODE_RE = re.compile(r"^PRK-[A-Z0-9]{2,8}-[2-9A-HJ-NP-Z]{4}$")

_TOKEN_RE = re.compile(r"[^A-Z0-9]")


def normalize_code(raw: str) -> str:
    """Привести ввод к канону: ``prk art 7k2q`` → ``PRK-ART-7K2Q``.

    Регистр, пробелы и дефисы не важны. Строка, не похожая на код, просто
    очищается и не проходит :func:`is_valid_code`.
    """
    cleaned = _TOKEN_RE.sub("", (raw or "").strip().upper())
    if cleaned.startswith("PRK") and len(cleaned) > 3 + TOKEN_LENGTH:
        rest = cleaned[3:]
        channel, token = rest[:-TOKEN_LENGTH], rest[-TOKEN_LENGTH:]
        if channel:
            return f"PRK-{channel}-{token}"
    if cleaned.startswith("PRK") and "-" not in cleaned:
        return cleaned
    return cleaned


def is_valid_code(code: str) -> bool:
    """Проверить канонический код по формату и алфавиту."""
    return bool(CODE_RE.match((code or "").strip().upper()))


def channel_of(code: str) -> Optional[str]:
    """Канал из канонического кода (``PRK-ART-7K2Q`` → ``ART``)."""
    normalized = normalize_code(code)
    if not is_valid_code(normalized):
        return None
    return normalized.split("-")[1]


def generate_code(
    channel: str,
    *,
    token_source: Callable[[Iterable[str]], str] = secrets.choice,
) -> str:
    """Сгенерировать код канала (случайная часть — 4 знака алфавита)."""
    channel_clean = _TOKEN_RE.sub("", (channel or "OWN").strip().upper()) or "OWN"
    token = "".join(token_source(ALPHABET) for _ in range(TOKEN_LENGTH))
    return f"PRK-{channel_clean}-{token}"
