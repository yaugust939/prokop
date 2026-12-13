"""Стык SERV_PRACTICA: карточки практик → кандидаты в навыки (только чтение).

Источник — каталог PRACTICA (``03_Каталог_практик``): YAML-карточки практик и,
если он есть, витрина ``marts.db``. Модуль **ничего не пишет** в источник:

* карточки читаются как текст и разбираются как YAML;
* ``marts.db`` открывается SQLite в режиме ``mode=ro`` (``PRAGMA query_only``)
  и только через белый список ``SELECT``; mtime и хеш файла не меняются;
* весь текст будущего кандидата проходит :func:`prokop.learning.redact.redact`.

Правила отбора карточки:

* ``status`` — только ``validated`` или ``validating``;
* ``sensitive: true`` — пропуск (персональные практики не переносим);
* ``evidence`` обязателен (карточка без доказательства — гипотеза, не практика).

Кандидат имеет ``kind: "practice"`` и ``source: {type: "practica", path,
practice_id}``; публикация — по-прежнему только ``prokop skills promote <id>``.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote

import yaml

from prokop.learning.candidate import (
    DEFAULT_MAX_PER_DAY,
    CandidateError,
    save_candidate,
)
from prokop.learning.redact import redact
from prokop.logging_setup import get_logger
from prokop.timeutil import now

log = get_logger("learning.practices")

#: Каталог карточек практик внутри корня PRACTICA.
CATALOG_DIRNAME = "03_Каталог_практик"

#: Допустимые статусы карточки для переноса в кандидаты.
ALLOWED_STATUSES = ("validated", "validating")

#: Имя витрины (read-only).
MARTS_FILENAME = "marts.db"

#: Где искать витрину относительно корня PRACTICA (первое существующее).
MARTS_CANDIDATES = (
    MARTS_FILENAME,
    "04_Прототип/marts.db",
    "08_Журналы/marts.db",
)

#: Белый список SQL: только чтение, только эти запросы выполняются.
SQL_TABLES = "SELECT name FROM sqlite_master WHERE type='table'"
SQL_PRACTICE_USAGE = (
    "SELECT practice_id, COUNT(*) AS n FROM practice_usage GROUP BY practice_id"
)

_ID_SAFE_RE = re.compile(r"[^\w\-]+", re.UNICODE)


# --- чтение карточек -------------------------------------------------------


def catalog_dir(practices_dir: Path) -> Path:
    """Каталог карточек практик."""
    return Path(practices_dir) / CATALOG_DIRNAME


def _iter_cards(data: Any) -> Iterable[dict[str, Any]]:
    """Карточки из разобранного YAML: список, одна карточка или конверт."""
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                yield item
        return
    if not isinstance(data, dict):
        return
    if data.get("id"):
        yield data
        return
    for key in ("practices", "cards", "items"):
        nested = data.get(key)
        if isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    yield item


def load_cards(practices_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Прочитать карточки: ``[(путь, карточка)]``; битые файлы пропускаются."""
    base = catalog_dir(practices_dir)
    if not base.exists():
        return []
    cards: list[tuple[Path, dict[str, Any]]] = []
    paths = sorted(base.rglob("*.yaml")) + sorted(base.rglob("*.yml"))
    for path in paths:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            log.warning("Карточка практик %s пропущена: %s", path, exc)
            continue
        for card in _iter_cards(data):
            cards.append((path, card))
    return cards


def eligible(card: dict[str, Any]) -> bool:
    """Годится ли карточка в кандидаты (статус, sensitive, evidence)."""
    if card.get("sensitive"):
        return False
    if str(card.get("status") or "").strip() not in ALLOWED_STATUSES:
        return False
    evidence = card.get("evidence")
    return isinstance(evidence, dict) and bool(evidence)


def card_id(card: dict[str, Any]) -> str:
    """Идентификатор практики из карточки."""
    return str(card.get("id") or "").strip()


# --- read-only витрина ------------------------------------------------------


def find_marts(practices_dir: Path) -> Optional[Path]:
    """Первая существующая витрина ``marts.db`` (или ``None``)."""
    base = Path(practices_dir)
    for relative in MARTS_CANDIDATES:
        candidate = base / relative
        if candidate.is_file():
            return candidate
    return None


def _open_readonly(path: Path) -> sqlite3.Connection:
    """Открыть SQLite строго на чтение по URI (``mode=ro``)."""
    uri = f"file:{quote(Path(path).as_posix())}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def read_marts_counts(marts_path: Optional[Path]) -> dict[str, int]:
    """Число применений практик из ``practice_usage`` (только SELECT).

    Витрина может отсутствовать или не иметь таблицы: это не ошибка —
    возвращается пустой словарь. Сама база не изменяется: соединение
    read-only, выполняются только запросы из белого списка.
    """
    if marts_path is None or not Path(marts_path).is_file():
        return {}
    try:
        connection = _open_readonly(Path(marts_path))
    except sqlite3.Error as exc:
        log.warning("Витрина %s не открыта на чтение: %s", marts_path, exc)
        return {}
    try:
        tables = {str(row[0]) for row in connection.execute(SQL_TABLES)}
        if "practice_usage" not in tables:
            return {}
        rows = connection.execute(SQL_PRACTICE_USAGE).fetchall()
    except sqlite3.Error as exc:
        log.warning("Витрина %s не прочитана: %s", marts_path, exc)
        return {}
    finally:
        connection.close()
    counts: dict[str, int] = {}
    for practice_id, count in rows:
        try:
            counts[str(practice_id)] = int(count)
        except (TypeError, ValueError):
            continue
    return counts


# --- карточка → кандидат ----------------------------------------------------


def _practice_key(practice_id: str) -> str:
    """Ключ дедупликации практики (стабилен при переносе файла)."""
    return hashlib.sha256(f"practice\n{practice_id}".encode("utf-8")).hexdigest()


def _skill_name(practice_id: str, key: str) -> str:
    slug = _ID_SAFE_RE.sub("-", practice_id).strip("-_") or "practice"
    suffix = key[:6]
    return f"practice-{slug[: 64 - len('practice-') - len(suffix) - 1]}-{suffix}"


def _evidence_lines(evidence: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for label, key in (
        ("эпизодов", "n_episodes"),
        ("применено", "n_applied"),
        ("контроль", "n_control"),
        ("метрика", "metric"),
        ("базовая", "baseline"),
        ("с практикой", "with_practice"),
        ("лифт", "lift"),
        ("метод", "method"),
        ("период", "period"),
    ):
        value = evidence.get(key)
        if value not in (None, ""):
            lines.append(f"- {label}: {value}")
    return lines


def _steps(card: dict[str, Any]) -> list[str]:
    action = card.get("action")
    if not isinstance(action, dict):
        return []
    raw = action.get("steps")
    if not isinstance(raw, list):
        return []
    return [str(step).strip() for step in raw if str(step).strip()]


def _card_body(card: dict[str, Any], practice_id: str, status: str) -> str:
    """Текст навыка из карточки практики (детерминированный)."""
    steps = _steps(card)
    step_lines = "\n".join(f"{index}. {step}" for index, step in enumerate(steps, 1)) or (
        "1. Шаги в карточке не описаны — сверьтесь с источником."
    )
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    evidence_lines = "\n".join(_evidence_lines(evidence)) or "- доказательство в карточке"
    guardrails = card.get("guardrails")
    guard_lines = (
        "\n".join(f"- {item}" for item in guardrails)
        if isinstance(guardrails, list) and guardrails
        else "- ограничения в карточке не заданы"
    )
    context = card.get("context") if isinstance(card.get("context"), dict) else {}
    context_line = ", ".join(
        f"{key}: {value}"
        for key, value in context.items()
        if value not in (None, "")
    ) or "—"
    return (
        f"# Навык {card.get('name') or practice_id}\n\n"
        f"Практика из каталога SERV_PRACTICA (status: {status}).\n\n"
        "## Утверждение\n\n"
        f"{str(card.get('statement') or '').strip() or '—'}\n\n"
        "## Когда применять\n\n"
        f"{context_line}\n\n"
        "## Порядок действий\n\n"
        f"{step_lines}\n\n"
        "## Доказательство\n\n"
        f"{evidence_lines}\n\n"
        "## Ограничения\n\n"
        f"{guard_lines}\n\n"
        f"Источник: practice_id `{practice_id}`.\n"
    )


def candidate_from_card(
    card: dict[str, Any],
    *,
    path: Path,
    marts_counts: Optional[dict[str, int]] = None,
    created: Optional[str] = None,
) -> dict[str, Any]:
    """Собрать кандидата ``kind: "practice"`` из карточки (без записи)."""
    practice_id = card_id(card)
    if not practice_id:
        raise CandidateError("карточка практики без id")
    status = str(card.get("status") or "").strip()
    key = _practice_key(practice_id)
    identifier = f"LC-{key[:12]}"
    name = _skill_name(practice_id, key)
    timestamp = created or now().isoformat()
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    signals = {
        "source": "practica",
        "n_episodes": evidence.get("n_episodes"),
        "lift": evidence.get("lift"),
        "marts_uses": (marts_counts or {}).get(practice_id, 0),
    }
    description = (
        f"Практика {card.get('name') or practice_id}: "
        f"{str(card.get('statement') or '').strip()}"
    )[:1024]
    return {
        "id": identifier,
        "kind": "practice",
        "name": name,
        "category": str(card.get("domain") or "") or None,
        "description": redact(description),
        "body": redact(_card_body(card, practice_id, status)),
        "signals": signals,
        "source": {
            "type": "practica",
            "path": str(path),
            "practice_id": practice_id,
            "status": status,
        },
        "status": "new",
        "seen_count": 1,
        "created": timestamp,
        "updated": timestamp,
    }


def import_practices(
    home: Path,
    *,
    practices_dir: Optional[Path | str] = None,
    path: Optional[Path | str] = None,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
) -> dict[str, Any]:
    """Импортировать карточки практик как кандидатов (только чтение источника).

    ``path`` — явный корень PRACTICA (флаг ``--path``); ``practices_dir`` —
    значение из конфигурации. Нет каталога — ноль кандидатов и код 0.
    """
    source = Path(path) if path else (Path(practices_dir) if practices_dir else None)
    report: dict[str, Any] = {
        "source": str(source) if source is not None else None,
        "catalog": str(catalog_dir(source)) if source is not None else None,
        "cards": 0,
        "skipped": 0,
        "saved": 0,
        "created": 0,
        "candidates": [],
    }
    if source is None:
        report["reason"] = "каталог практик не задан (learning.practices_dir или --path)"
        return report
    if not catalog_dir(source).exists():
        report["reason"] = f"каталога нет: {catalog_dir(source)}"
        return report

    cards = load_cards(source)
    report["cards"] = len(cards)
    marts_counts = read_marts_counts(find_marts(source))
    report["marts"] = bool(marts_counts)

    seen: set[str] = set()
    for file_path, card in cards:
        if not eligible(card):
            report["skipped"] += 1
            continue
        practice_id = card_id(card)
        if not practice_id or practice_id in seen:
            report["skipped"] += 1
            continue
        seen.add(practice_id)
        try:
            candidate = candidate_from_card(card, path=file_path, marts_counts=marts_counts)
            stored, created = save_candidate(home, candidate, max_per_day=max_per_day)
        except CandidateError as exc:
            log.warning("Практика %s не стала кандидатом: %s", practice_id, exc)
            report["skipped"] += 1
            continue
        report["saved"] += 1
        if created:
            report["created"] += 1
        report["candidates"].append(stored)
    return report
