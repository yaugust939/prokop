"""Тесты стыка SERV_PRACTICA (T4): карточки практик → кандидаты в навыки.

Источник — временный каталог, повторяющий раскладку PRACTICA. Живой каталог
не используется: тесты проверяют только чтение, отбор, скраббер и read-only
витрину ``marts.db``.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from pathlib import Path

import yaml

from prokop.cli import commands
from prokop.config import Config
from prokop.learning.candidate import candidates_dir, list_candidates, skills_root
from prokop.learning.practices import (
    catalog_dir,
    eligible,
    import_practices,
    load_cards,
    read_marts_counts,
)

EVIDENCE = {
    "n_episodes": 20,
    "n_applied": 12,
    "n_control": 8,
    "metric": "tasks_closed_day",
    "baseline": 1.0,
    "with_practice": 1.4,
    "lift": 0.4,
    "method": "ab_alternating_weeks",
    "period": "2026-09-01..2026-11-01",
}


def card(practice_id: str = "invoice-same-day", **overrides) -> dict:
    base = {
        "id": practice_id,
        "name": "Счёт в день запроса",
        "domain": "finance",
        "status": "validated",
        "statement": "Счёт в день запроса повышает долю оплат в срок.",
        "context": {"activity_type": "banking", "time_of_day": "morning"},
        "action": {"steps": ["открыть карточку", "выставить счёт", "сохранить PDF"]},
        "evidence": dict(EVIDENCE),
        "metric_refs": ["invoice_to_payment"],
        "guardrails": ["не выставлять счёт без реквизитов"],
        "owner": "hermes",
    }
    base.update(overrides)
    return base


def write_cards(root: Path, cards: list[dict], *, name: str = "cards.yaml") -> Path:
    directory = catalog_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(yaml.safe_dump(cards, allow_unicode=True), encoding="utf-8")
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- отбор карточек --------------------------------------------------------


def test_validated_card_becomes_practice_candidate(home):
    practices = home / "PRACTICA"
    write_cards(practices, [card()])

    report = import_practices(home, path=practices)

    assert report["cards"] == 1
    assert report["saved"] == 1
    assert report["created"] == 1
    items = list_candidates(home)
    assert len(items) == 1
    candidate = items[0]
    assert candidate["kind"] == "practice"
    assert candidate["source"]["type"] == "practica"
    assert candidate["source"]["practice_id"] == "invoice-same-day"
    assert candidate["source"]["path"].endswith("cards.yaml")
    assert candidate["category"] == "finance"
    # До promote навыков в профиле нет.
    root = skills_root(home)
    assert (list(root.rglob("SKILL.md")) if root.exists() else []) == []


def test_proposed_or_evidence_less_cards_skipped(home):
    practices = home / "PRACTICA"
    write_cards(
        practices,
        [
            card("proposed-one", status="proposed"),
            card("no-evidence", evidence=None),
            card("hypothesis-one", status="hypothesis"),
        ],
    )

    report = import_practices(home, path=practices)

    assert report["cards"] == 3
    assert report["saved"] == 0
    assert report["created"] == 0
    assert report["skipped"] == 3
    assert list_candidates(home) == []


def test_sensitive_card_skipped(home):
    practices = home / "PRACTICA"
    write_cards(practices, [card("private-one", sensitive=True)])

    report = import_practices(home, path=practices)

    assert report["saved"] == 0
    assert list_candidates(home) == []
    assert eligible(card(sensitive=True)) is False


def test_missing_catalog_gives_zero_and_no_error(home):
    report = import_practices(home, path=home / "нет-такого")
    assert report["saved"] == 0
    assert report["created"] == 0
    assert candidates_dir(home).exists() is False

    # Каталог не задан вовсе — тоже ноль, без исключения.
    empty = import_practices(home, practices_dir=None)
    assert empty["saved"] == 0
    assert empty["reason"]


def test_import_twice_increments_seen_count(home):
    practices = home / "PRACTICA"
    write_cards(practices, [card()])

    import_practices(home, path=practices)
    import_practices(home, path=practices)

    items = list_candidates(home)
    assert len(items) == 1
    assert items[0]["seen_count"] == 2


def test_practice_text_is_redacted(home):
    practices = home / "PRACTICA"
    write_cards(
        practices,
        [
            card(
                "contact-practice",
                statement="Писать на a.b@example.com и звонить +7 (999) 123-45-67.",
            )
        ],
    )

    import_practices(home, path=practices)
    candidate = list_candidates(home)[0]
    assert "a.b@example.com" not in candidate["description"]
    assert "123-45-67" not in candidate["body"]
    assert "[EMAIL]" in candidate["description"]
    assert "[PHONE]" in candidate["body"]


def test_load_cards_accepts_single_dict_and_envelope(home):
    practices = home / "PRACTICA"
    write_cards(practices, {"practices": [card("enveloped")]}, name="envelope.yaml")
    write_cards(practices, card("single"), name="single.yaml")

    ids = {str(item.get("id")) for _path, item in load_cards(practices)}
    assert ids == {"enveloped", "single"}


# --- marts.db: только чтение ----------------------------------------------


def make_marts(path: Path, rows: list[tuple[str, int]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "CREATE TABLE practice_usage (practice_id TEXT, ts TEXT)"
        )
        for practice_id, count in rows:
            for index in range(count):
                connection.execute(
                    "INSERT INTO practice_usage (practice_id, ts) VALUES (?, ?)",
                    (practice_id, f"2026-11-{index % 28 + 1:02d}"),
                )
        connection.commit()
    finally:
        connection.close()
    return path


def test_marts_db_read_only_unchanged(home):
    practices = home / "PRACTICA"
    write_cards(practices, [card()])
    marts = make_marts(practices / "marts.db", [("invoice-same-day", 2)])
    before_hash = sha256(marts)
    before_mtime = marts.stat().st_mtime_ns

    report = import_practices(home, path=practices)

    assert report["marts"] is True
    assert sha256(marts) == before_hash
    assert marts.stat().st_mtime_ns == before_mtime
    # Read-only соединение не создаёт журналов рядом с витриной.
    assert sorted(p.name for p in practices.glob("marts.db*")) == ["marts.db"]
    candidate = list_candidates(home)[0]
    assert candidate["signals"]["marts_uses"] == 2


def test_marts_without_usage_table_is_not_an_error(home):
    marts = home / "PRACTICA" / "marts.db"
    marts.parent.mkdir(parents=True)
    connection = sqlite3.connect(str(marts))
    connection.execute("CREATE TABLE other (x INTEGER)")
    connection.commit()
    connection.close()

    assert read_marts_counts(marts) == {}
    assert read_marts_counts(None) == {}


# --- CLI: skills candidates --import-practices -----------------------------


def make_ctx(tmp_path: Path) -> commands.Context:
    return commands.Context(
        home=tmp_path / "home",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: Config(),
    )


def test_cli_candidates_import_practices(tmp_path):
    from prokop.cli.main import EXIT_OK, main

    practices = tmp_path / "PRACTICA"
    write_cards(practices, [card()])
    ctx = make_ctx(tmp_path)

    code = main(
        ["--json", "skills", "candidates", "--import-practices", "--path", str(practices)],
        context=ctx,
    )
    assert code == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["count"] == 1
    assert payload["candidates"][0]["kind"] == "practice"
    assert payload["imported"]["created"] == 1
    home = tmp_path / "home"
    root = skills_root(home)
    assert (list(root.rglob("SKILL.md")) if root.exists() else []) == []
