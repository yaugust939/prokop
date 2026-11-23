"""Редакция секретов в сохраняемых полях прогона.

Маскируются два класса значений:

1. Точные значения переменных окружения, перечисленных в `config.yaml` →
   `secrets_env` (например `DEEPSEEK_API_KEY`).
2. Типовые шаблоны ключей в свободном тексте: `Bearer <token>`, `sk-…`,
   `ghp_…`, `api_key=…`.

Применяется до записи в `results.jsonl` и любые производные файлы прогона,
чтобы значения ключей не попадали в `results/` и `runs/`.
"""

from __future__ import annotations

import os
import re

MASK = "***"

DEFAULT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{4,}", re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-" + MASK),
    (re.compile(r"\bghp_[A-Za-z0-9]{6,}"), "ghp_" + MASK),
    (re.compile(r"(api[_-]?key\s*[=:]\s*)[^\s&\"',;]+", re.IGNORECASE), r"\1" + MASK),
)


def collect_secrets(env_names, environ=None) -> list[str]:
    """Значения переменных окружения, которые нужно маскировать."""
    environ = os.environ if environ is None else environ
    values: list[str] = []
    for name in env_names or []:
        value = environ.get(str(name))
        if value:
            values.append(str(value))
    return values


def redact_text(text: str, secrets=None) -> str:
    """Заменить секреты и ключеподобные подстроки в строке на `***`."""
    if not isinstance(text, str) or not text:
        return text
    result = text
    for secret in secrets or []:
        if secret:
            result = result.replace(str(secret), MASK)
    for pattern, replacement in DEFAULT_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_obj(obj, secrets=None):
    """Рекурсивно применить `redact_text` к строкам списков и словарей."""
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, list):
        return [redact_obj(item, secrets) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item, secrets) for item in obj)
    if isinstance(obj, dict):
        return {key: redact_obj(value, secrets) for key, value in obj.items()}
    return obj
