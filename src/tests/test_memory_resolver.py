"""Тесты разрешения записей памяти: актуальность, дедупликация, TTL."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from prokop.memory.resolver import (
    Record,
    digest_fingerprint,
    parse_timestamp,
    resolve,
)

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def fact(key: str, value: str, at: str = "2026-12-01T10:00:00", **extra) -> dict:
    return {"kind": "fact", "key": key, "value": value, "at": at, **extra}


def digest(value: str, at: str = "2026-12-01T10:00:00") -> dict:
    return {"kind": "turn", "value": value, "at": at}


def test_resolve_drops_superseded_facts():
    """Запись с ``superseded_by`` устарела и в выдачу не попадает."""
    records = [
        fact("город", "Москва", superseded_by=2, id=1),
        fact("город", "Тверь", id=2),
    ]
    resolved = resolve(records, now=NOW)
    assert [record.value for record in resolved] == ["Тверь"]


def test_resolve_keeps_freshest_fact_by_at_then_id():
    """По ключу остаётся свежий факт: сначала ``at``, при равенстве — ``id``."""
    records = [
        fact("ключ", "старое", at="2026-11-01T10:00:00", id=1),
        fact("ключ", "среднее", at="2026-12-01T10:00:00", id=2),
        fact("ключ", "свежее", at="2026-12-01T10:00:00", id=3),
    ]
    resolved = resolve(records, now=NOW)
    assert [record.value for record in resolved] == ["свежее"]


def test_resolve_merges_keys_by_normalization():
    """Ключи сравниваются нормализованно: ``Проект`` и ``ПРОЕКТ`` — один факт."""
    records = [
        fact("Проект", "старое", at="2026-11-01T10:00:00"),
        fact("ПРОЕКТ", "новое", at="2026-12-01T10:00:00"),
    ]
    resolved = resolve(records, now=NOW)
    assert len(resolved) == 1
    assert resolved[0].value == "новое"
    assert resolved[0].key == "проект"
    assert resolved[0].key_display == "ПРОЕКТ"


def test_resolve_dedupes_digests_by_normalized_text():
    """Дайджесты схлопываются по ``sha256(normalize_key(value))``, остаётся свежий."""
    records = [
        {"kind": "turn", "value": "запрос:  пол  | ответ: ок", "at": "2026-12-01T10:00:00"},
        {"kind": "turn", "value": "Запрос: пол | ответ: ок", "at": "2026-12-02T10:00:00"},
    ]
    resolved = resolve(records, now=NOW)
    assert len(resolved) == 1
    assert resolved[0].at == "2026-12-02T10:00:00"


def test_resolve_ttl_disabled_by_default():
    """TTL выключен по умолчанию: старый дайджест остаётся."""
    resolved = resolve([digest("давний ход", at="2020-01-01T00:00:00")], now=NOW)
    assert len(resolved) == 1


def test_resolve_ttl_drops_old_digests_only():
    """TTL режет дайджесты по ``at``; факты от TTL не зависят."""
    records = [
        digest("старый ход", at=(NOW - timedelta(days=40)).isoformat()),
        digest("свежий ход", at=(NOW - timedelta(days=1)).isoformat()),
        fact("договор", "условия", at=(NOW - timedelta(days=400)).isoformat()),
    ]
    resolved = resolve(records, now=NOW, digest_ttl_days=30)
    assert [record.value for record in resolved] == ["условия", "свежий ход"]


def test_resolve_drops_explicit_expiry():
    """Явный ``expires_at`` действует всегда, независимо от TTL."""
    records = [
        fact("старое", "значение", expires_at="2020-01-01T00:00:00+00:00"),
        fact("новое", "значение", at="2026-12-01T10:00:00"),
    ]
    resolved = resolve(records, now=NOW)
    assert [record.key for record in resolved] == ["новое"]


def test_resolve_order_is_deterministic():
    """Сначала факты (свежие первыми), затем дайджесты (свежие первыми)."""
    records = [
        fact("а", "первый", at="2026-11-01T10:00:00"),
        digest("ход 1", at="2026-10-01T10:00:00"),
        fact("б", "второй", at="2026-12-01T10:00:00"),
        digest("ход 2", at="2026-12-05T10:00:00"),
    ]
    order = [(record.kind, record.value) for record in resolve(records, now=NOW)]
    assert order == [
        ("fact", "второй"),
        ("fact", "первый"),
        ("turn", "ход 2"),
        ("turn", "ход 1"),
    ]
    # Повтор над тем же набором даёт тот же порядок.
    again = [(record.kind, record.value) for record in resolve(records, now=NOW)]
    assert again == order


def test_record_from_legacy_mapping_without_kind():
    """Legacy-запись без ``kind``: с ключом — факт, без ключа — дайджест."""
    legacy_fact = Record.from_mapping({"key": "город", "value": "Тверь"})
    assert legacy_fact.kind == "fact"
    assert legacy_fact.key == "город"
    assert Record.from_mapping({"value": "ход"}).kind == "digest"


def test_digest_fingerprint_normalizes_case_and_spaces():
    assert digest_fingerprint("Запрос:  пол") == digest_fingerprint("запрос: пол")
    assert digest_fingerprint("одно") != digest_fingerprint("другое")


def test_parse_timestamp_handles_naive_and_broken():
    naive = parse_timestamp("2026-12-01T10:00:00")
    assert naive is not None and naive.tzinfo is not None
    assert parse_timestamp("не дата") is None
    assert parse_timestamp(None) is None
