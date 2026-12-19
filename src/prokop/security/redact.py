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

import os
import re
from typing import Any, Callable, Iterable, Mapping, Optional

#: Чем заменяется скрытое значение.
MASK = "***"

#: Части имени ключа, значение которого скрывается целиком.
SECRET_KEY_PARTS = frozenset(
    {"token", "key", "secret", "password", "authorization", "apikey"}
)

#: Диагностические поля, которые не являются секретами, хотя содержат «key»/«token».
NON_SECRET_KEYS = frozenset(
    {
        "key_id",
        "keyid",
        "key_ids",
        "keyids",
        "api_key_id",
        "apikey_id",
        "token_id",
        "tokens_in",
        "tokens_out",
        "tokens_count",
        "max_tokens",
    }
)

# Сначала поглощаем всё значение в кавычках, включая пробелы. Обрыв
# кавычки при усечении команды скрывает остаток строки.
_VALUE = r"""(?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'(?:[^'\\]|\\.)*(?:'|\\?\Z)|[^\s"']\S*)"""

#: Замены для значений секретов внутри текста (флаги, переменные, токены).
_SECRET_REPLACERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?is)(?<![\w-])(--?[\w-]*(?:token|key|secret|password)[\w-]*(?:\s+|=)\s*)"
            + _VALUE
        ),
        r"\1***",
    ),
    (
        re.compile(
            r"(?is)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD)[A-Z0-9_]*=)" + _VALUE
        ),
        r"\1***",
    ),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)"), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"\bghp_[A-Za-z0-9]{10,}"), "ghp-***"),
)

#: Граница camelCase: ``apiKey`` → ``api_Key`` перед разбором на части.
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

#: Заголовок Authorization целиком (сохраняем слово Bearer/Basic, значение — ``***``).
_AUTHORIZATION_RE = re.compile(
    r"""(?ix)(\bauthorization\b\s*[:=]\s*["']?(?:bearer\s+|basic\s+)?)([^"'\r\n,;}]+)"""
)

#: ``sk-***`` после mask_text приводим к полному ``***``.
_SK_MASKED_RE = re.compile(r"\bsk-\*{3}")

#: Поля с именами *key*/*token*/*secret*/*password* в тексте (в т.ч. JSON).
#: Имя поля сопоставляется целиком и проверяется :func:`is_secret_key` в
#: обработчике: диагностические поля (``key_id``, ``tokens_in``) не трогаются,
#: а кавычки JSON сохраняются, чтобы строка оставалась валидным JSON.
_SECRET_FIELD_RE = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_.-])(?P<prefix>(?P<q>["']?)(?P<name>[A-Za-z0-9_.-]+)(?P=q)\s*[:=]\s*)
    (?:
        "(?P<dq>[^"\\]*(?:\\.[^"\\]*)*)"
      | '(?P<sq>[^'\\]*(?:\\.[^'\\]*)*)'
      | (?P<bare>[^\s"',;}\]]+)
    )
    """
)


def _mask_secret_field(match: "re.Match[str]") -> str:
    """Заменить значение секретного поля, сохранив кавычки префикса/JSON."""
    name = match.group("name")
    if not is_secret_key(name):
        return match.group(0)
    prefix = match.group("prefix")
    quote = match.group("q") or ""
    if match.group("dq") is not None:
        return f'{prefix}"{MASK}"'
    if match.group("sq") is not None:
        return f"{prefix}'{MASK}'"
    if quote == '"':
        return f'{prefix}"{MASK}"'
    if quote == "'":
        return f"{prefix}'{MASK}'"
    if match.group("bare") == MASK:
        return match.group(0)
    return prefix + MASK


def _secret_values(secrets: Any) -> list[str]:
    """Развернуть аргумент ``secrets`` в список непустых строк (длинные первыми)."""
    if secrets is None:
        return []
    if isinstance(secrets, (str, bytes)):
        items: Iterable[Any] = [secrets]
    else:
        try:
            items = list(secrets)
        except TypeError:
            items = [secrets]
    values: list[str] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, (bytes, bytearray)):
            text = item.decode("utf-8", errors="ignore")
        else:
            text = str(item)
        if text:
            values.append(text)
    return sorted(set(values), key=len, reverse=True)


def make_scrubber(secrets: Iterable[str] = ()) -> Callable[[Any], str]:
    """Собрать функцию редакции для известных значений секретов и шаблонов.

    Возвращаемая функция принимает текст (или любое значение, приводимое к
    строке) и возвращает строку, где:

    - значения из ``secrets`` заменены на ``***``;
    - шаблоны ``sk-...``, ``Bearer ...``, ``Authorization: ...``,
      ``ghp_...``, флаги/присваивания ``--token``/``KEY=`` и поля с именами
      ``*key*``, ``*token*``, ``*secret*``, ``*password*`` замаскированы.

    Пустой ``secrets`` допустим: шаблоны всё равно применяются.
    """
    values = _secret_values(secrets)

    def scrub(text: Any) -> str:
        if text is None:
            return ""
        result = mask_text(str(text))
        result = _SK_MASKED_RE.sub(MASK, result)
        result = _AUTHORIZATION_RE.sub(r"\1" + MASK, result)
        result = _SECRET_FIELD_RE.sub(_mask_secret_field, result)
        for secret in values:
            result = result.replace(secret, MASK)
        return result

    return scrub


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
    normalized = key.strip().lower().replace("-", "_")
    if normalized in NON_SECRET_KEYS:
        return False
    return any(part in SECRET_KEY_PARTS for part in _key_parts(key))


def env_secret_values(
    env: Optional[Mapping[str, Any]] = None,
    names: Optional[Iterable[str]] = None,
) -> list[str]:
    """Значения секретов из окружения: явные имена + эвристика по суффиксу.

    ``names`` — явно настроенные имена переменных (например, из
    ``providers.<имя>.keys`` или ``profile.env_vars``); они берутся независимо
    от того, как называется переменная. Дополнительно собираются значения
    переменных с суффиксами ``KEY``/``TOKEN``/``SECRET``/``PASSWORD``.
    """
    source: Mapping[str, Any] = os.environ if env is None else env
    values: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        text = str(name or "").strip()
        if text.lower().startswith("env:"):
            text = text[4:].strip()
        if not text:
            return
        value = source.get(text)
        if value and isinstance(value, (str, bytes, bytearray)):
            value_text = (
                value.decode("utf-8", "ignore")
                if isinstance(value, (bytes, bytearray))
                else str(value)
            )
            if value_text and value_text not in seen:
                seen.add(value_text)
                values.append(value_text)

    if names is not None:
        for name in names:
            _add(name)
    for name, value in source.items():
        if not isinstance(value, (str, bytes, bytearray)):
            continue
        value_text = (
            value.decode("utf-8", "ignore")
            if isinstance(value, (bytes, bytearray))
            else str(value)
        )
        if len(value_text) < 6 or value_text in seen:
            continue
        upper = str(name).upper()
        if upper.endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            seen.add(value_text)
            values.append(value_text)
    return sorted(values, key=len, reverse=True)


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
    "NON_SECRET_KEYS",
    "SECRET_KEY_PARTS",
    "env_secret_values",
    "is_secret_key",
    "make_scrubber",
    "mask_payload",
    "mask_text",
]
