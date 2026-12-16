"""Гибридный отбор памяти для предзагрузки: FTS, морфология, порог, бюджет.

Кандидатов даёт индекс (:meth:`prokop.memory.store.MemoryStore.candidates`) или
JSONL-фолбэк; отбор — здесь: оценка записи складывается из признака FTS-находки,
пересечения токенов запроса и записи (с учётом русской морфологии), вида записи
и свежести. Ниже порога записи не показываются, выше — попадают в блок
предзагрузки, ограниченный бюджетом символов.

Признак ``fts_hit`` выставляет источник кандидатов: индекс помечает найденное
им, фолбэк по токенам — нет. Модуль не знает о системном промпте: он отдаёт
только части ``{"kind", "key", "text"}``, а впрыск делает вызывающий слой.

Запрос — естественная фраза пользователя. Источник кандидатов
(:meth:`MemoryStore.candidates`) ищет широко — по любому терму (OR), поэтому
фраза из нескольких слов даёт набор для ранжирования; этот модуль отбирает из
него лучшее и держит порог и бюджет.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import render_parts
from prokop.memory.resolver import Record, digest_fingerprint, parse_timestamp
from prokop.memory.store import (
    lexeme,
    normalize_allowed_sources,
    source_allowed,
    tokens_of,
)

log = get_logger("memory.retrieval")

#: Минимальная длина токена, учитываемого при подборе (как в file_provider).
MIN_TOKEN_LENGTH = 3

#: Вес признака «запись пришла из FTS».
FTS_HIT_WEIGHT = 1.0

#: Вес пересечения токенов запроса и записи.
OVERLAP_WEIGHT = 0.6

#: Надбавка за факт перед дайджестом.
FACT_WEIGHT = 0.2

#: Вес свежести (0 — самая старая запись набора, 1 — самая новая).
RECENCY_WEIGHT = 0.1

#: Допустимые режимы отбора: ``legacy`` — гибрид выключен вызывающим слоем.
MODES = ("index", "legacy")

#: Метка времени-заглушки: записи без ``at`` считаются самыми старыми.
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class RetrievalConfig:
    """Настройки отбора памяти."""

    budget_chars: int = 2000
    prefetch_limit: int = 5
    min_score: float = 0.35
    mode: str = "index"


def tokens(text: Any) -> set[str]:
    """Токены текста: нижний регистр, ``ё`` → ``е``, кириллица поддерживается."""
    return set(tokens_of(text, min_length=MIN_TOKEN_LENGTH))


def stems(text: Any) -> set[str]:
    """Основы токенов текста — для устойчивости к русской морфологии."""
    return {lexeme(token) for token in tokens(text)}


def overlap_ratio(query_stems: set[str], text: str) -> float:
    """Доля основ запроса, найденных в тексте записи (0.0–1.0)."""
    if not query_stems:
        return 0.0
    found = query_stems & stems(text)
    return len(found) / len(query_stems)


def score(record: Record, query_stems: set[str], recency: float) -> float:
    """Оценка записи по формуле W2-04."""
    text = f"{record.key_display} {record.value}"
    return (
        (FTS_HIT_WEIGHT if record.fts_hit else 0.0)
        + OVERLAP_WEIGHT * overlap_ratio(query_stems, text)
        + (FACT_WEIGHT if record.kind == "fact" else 0.0)
        + RECENCY_WEIGHT * recency
    )


def rank(
    candidates: Iterable[Mapping[str, Any] | Record],
    query: str,
    cfg: Optional[RetrievalConfig] = None,
    *,
    allowed_sources: Optional[Iterable[Optional[str]]] = None,
) -> list[tuple[float, Record]]:
    """Отранжировать кандидатов: ``(score, запись)``, лучшие первыми.

    Порядок детерминирован: оценка, свежесть, ``id``, текст. Пустой запрос —
    свежие факты (не больше ``prefetch_limit``) с оценкой 0.0.
    """
    config = cfg or RetrievalConfig()
    if config.mode not in MODES:
        log.warning("Неизвестный режим памяти %r: гибридный отбор отключён", config.mode)
        return []
    if config.mode != "index":
        log.debug("Режим памяти %s: гибридный отбор отключён", config.mode)
        return []

    limit = max(int(config.prefetch_limit), 0)
    if limit == 0:
        return []

    records = [Record.from_mapping(item) for item in candidates]
    allowed = normalize_allowed_sources(allowed_sources)
    if allowed is not None:
        records = [r for r in records if source_allowed(r.source, allowed)]
    query_tokens = tokens(query)
    if not query_tokens:
        return [(0.0, record) for record in _recent_facts(records, limit)]

    query_stems = {lexeme(token) for token in query_tokens}
    weights = _recency_weights(records)

    scored: dict[tuple[str, str], tuple[float, float, Record]] = {}
    for record, recency in zip(records, weights):
        value = score(record, query_stems, recency)
        if value + 1e-9 < config.min_score:
            continue
        identity = _identity(record)
        current = scored.get(identity)
        if current is None or (value, recency) > (current[0], current[1]):
            scored[identity] = (value, recency, record)

    ordered = sorted(
        scored.values(),
        key=lambda item: (-item[0], -item[1], -(item[2].id or 0), item[2].value),
    )
    return [(value, record) for value, _recency, record in ordered[:limit]]


def select_parts(
    candidates: Iterable[Mapping[str, Any] | Record],
    query: str,
    cfg: Optional[RetrievalConfig] = None,
    *,
    allowed_sources: Optional[Iterable[Optional[str]]] = None,
) -> list[dict[str, Any]]:
    """Отобрать части предзагрузки: порог, дедупликация, лимит, порядок.

    Пустой запрос — свежие факты (не больше ``prefetch_limit``). Возвращаются
    части ``{"kind", "key", "text"}`` плюс ``score`` (для логов и shadow-режима;
    :func:`prokop.memory.provider.render_parts` лишний ключ игнорирует).
    """
    return [
        _part(record, value)
        for value, record in rank(
            candidates, query, cfg, allowed_sources=allowed_sources
        )
    ]


def render_block(
    parts: list[dict[str, Any]], *, budget_chars: Optional[int] = None
) -> str:
    """Отрендерить части и уложиться в бюджет: обрезка по границе строки.

    Усечение — по последнему переводу строки (иначе по последнему пробелу),
    с многоточием: строка никогда не рвётся посередине.
    """
    budget = RetrievalConfig().budget_chars if budget_chars is None else int(budget_chars)
    if budget <= 0:
        return ""
    text = render_parts(parts)
    if len(text) <= budget:
        return text

    cut = text[: budget - 1]
    newline = cut.rfind("\n")
    if newline > 0:
        cut = cut[:newline]
    else:
        space = cut.rfind(" ")
        if space > 0:
            cut = cut[:space]
    return cut.rstrip() + "…"


def _recent_facts(records: list[Record], limit: int) -> list[Record]:
    """Свежие факты без повторов ключа (для пустого запроса)."""
    latest: dict[str, Record] = {}
    for record in records:
        if record.kind != "fact" or not record.key:
            continue
        current = latest.get(record.key)
        if current is None or _stamp(record) > _stamp(current):
            latest[record.key] = record
    ordered = sorted(latest.values(), key=_stamp, reverse=True)
    return ordered[:limit]


def _stamp(record: Record) -> tuple[datetime, int]:
    return (parse_timestamp(record.at) or _EPOCH, record.id or 0)


def _recency_weights(records: list[Record]) -> list[float]:
    """Свежесть каждой записи в наборе: 0 — старая, 1 — самая новая."""
    stamps = [parse_timestamp(record.at) for record in records]
    known = [stamp for stamp in stamps if stamp is not None]
    if len(known) < 2:
        return [0.0] * len(records)
    oldest, newest = min(known), max(known)
    span = (newest - oldest).total_seconds()
    if span <= 0:
        return [0.0] * len(records)
    return [
        0.0 if stamp is None else max(0.0, min(1.0, (stamp - oldest).total_seconds() / span))
        for stamp in stamps
    ]


def _identity(record: Record) -> tuple[str, str]:
    """Ключ дедупликации: факт — нормализованный ключ, дайджест — отпечаток."""
    if record.kind == "fact" and record.key:
        return ("fact", record.key)
    return ("digest", digest_fingerprint(record.value))


def _part(record: Record, value: Optional[float] = None) -> dict[str, Any]:
    """Структурная часть предзагрузки; факты несут настоящий ключ."""
    if record.kind == "fact":
        part: dict[str, Any] = {
            "kind": "fact",
            "key": record.key_display or record.key,
            "text": record.value,
        }
    else:
        part = {"kind": "digest", "key": None, "text": record.value}
    if value is not None:
        part["score"] = round(value, 4)
    return part
