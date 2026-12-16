"""Редакция текста перед записью в память (журнал, саммари, заметки).

Правила маскировки не дублируются: секреты (``sk-...``, ``token=...``,
``Bearer ...``, поля ``*key*``/``*token*``) берутся из
:mod:`prokop.security.redact`, а персональные данные (e-mail, телефон,
длинные цифры) — из :func:`prokop.learning.redact.redact`. Здесь только
композиция и опциональное усечение по лимиту символов.
"""

from __future__ import annotations

from typing import Optional

from prokop.learning.redact import redact as redact_personal
from prokop.security.redact import make_scrubber

#: Маркер усечения (добавляется в конец, если текст не поместился в лимит).
TRUNCATION_MARKER = "…"

#: Скруббер секретов (шаблоны ``sk-...``/``token=``/``Bearer``/поля-секреты).
_scrub_secrets = make_scrubber()


def redact_for_storage(text: object, *, max_chars: Optional[int] = None) -> str:
    """Замаскировать секреты и ПДн и (опционально) обрезать текст.

    Порядок: сначала ПДн (e-mail/телефон/длинные цифры) вместе с базовой
    маскировкой секретов, затем полный скруббер секретов (``token=...``,
    ``Bearer ...``, ``sk-...``, поля-секреты). Усечение выполняется после
    маскировки, чтобы разрез не оставлял видимую часть секрета.

    ``max_chars`` — максимальная длина результата (включая маркер ``…``).
    ``None`` — без ограничения. Значение ``<= 0`` даёт пустую строку.
    """
    if text is None:
        return ""
    result = redact_personal(str(text))
    result = _scrub_secrets(result)
    if max_chars is None:
        return result
    limit = int(max_chars)
    if limit <= 0:
        return ""
    if len(result) <= limit:
        return result
    if limit == 1:
        return TRUNCATION_MARKER
    return result[: limit - 1].rstrip() + TRUNCATION_MARKER


__all__ = ["TRUNCATION_MARKER", "redact_for_storage"]
