"""Маскировка секретов — единая точка для журнала, логов и payload'ов.

Секреты не должны попадать в журнал решений, отчёты и результаты инструментов.
Модуль даёт две операции:

- :func:`mask_text` — затереть значения известных форм секретов в строке
  (флаги ``--token``, присваивания ``KEY=``, ``Bearer``, префиксы ``sk-``/``ghp_``);
- :func:`mask_payload` — рекурсивно обойти структуру и целиком скрыть значения
  ключей, имя которых указывает на секрет (``token``, ``key``, ``secret``,
  ``password``, ``authorization``, ``api_key``).

Маскировка — только для записи и показа: исходное значение в вызывающий код не
возвращается, а запуск команды идёт по необработанному тексту.
"""

from __future__ import annotations

import re
from typing import Any

#: Чем заменяется скрытое значение.
MASK = "***"

#: Части имени ключа, значение которого скрывается целиком.
SECRET_KEY_PARTS = frozenset(
    {"token", "key", "secret", "password", "authorization", "apikey"}
)

#: Замены для значений секретов внутри текста (флаги, переменные, токены).
_SECRET_REPLACERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(--?[\w-]*(?:token|key|secret|password)[\w-]*(?:\s+|=)\s*)(\S+)"
        ),
        r"\1***",
    ),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD)[A-Z0-9_]*=)(\S+)"),
        r"\1***",
    ),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)"), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"\bghp_[A-Za-z0-9]{10,}"), "ghp-***"),
)

#: Граница camelCase: ``apiKey`` → ``api_Key`` перед разбором на части.
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def mask_text(text: str) -> str:
    """Скрыть значения секретов в тексте (для журнала и показа, не для запуска)."""
    masked = text or ""
    for pattern, replacement in _SECRET_REPLACERS:
        masked = pattern.sub(replacement, masked)
    return masked


def _key_parts(key: str) -> list[str]:
    """Разобрать имя ключа на части: ``X-Api-Key`` → ``['x','api','key']``."""
    text = _CAMEL_BOUNDARY.sub("_", key).lower().replace("-", "_").replace(" ", "_")
    return [part for part in text.split("_") if part]


def is_secret_key(key: Any) -> bool:
    """Указывает ли имя ключа на секрет (тогда значение скрывается целиком)."""
    if not isinstance(key, str):
        return False
    return any(part in SECRET_KEY_PARTS for part in _key_parts(key))


def mask_payload(obj: Any) -> Any:
    """Рекурсивно скрыть секреты в структуре: ключи-секреты и значения в тексте.

    Словари и последовательности обходятся на любую глубину; значения
    ключей-секретов заменяются целиком, строки очищаются :func:`mask_text`,
    остальные значения (числа, флаги, ``None``) возвращаются как есть.
    """
    if isinstance(obj, dict):
        return {
            key: MASK if is_secret_key(key) else mask_payload(value)
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [mask_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(mask_payload(item) for item in obj)
    if isinstance(obj, str):
        return mask_text(obj)
    return obj


__all__ = [
    "MASK",
    "SECRET_KEY_PARTS",
    "is_secret_key",
    "mask_payload",
    "mask_text",
]
