"""Кандидаты в навыки: сбор, дедупликация и публикация (M-3).

Кандидат — это черновик навыка, выведенный из сложного хода. Он лежит в
``<профиль>/learning/candidates/<id>.json`` и **не** попадает в
``<профиль>/skills`` до явной команды ``prokop skills promote <id>``.
Автопубликация запрещена решением владельца: навык меняет поведение агента,
поэтому публикуется только человеком.

Правила:

* идентификатор — ``sha256(kind + нормализованная последовательность
  инструментов + причина)``; повтор инкрементит ``seen_count`` и не плодит файл;
* суточный лимит (``learning.max_candidates_per_day``) хранится в
  ``<профиль>/learning/state.json`` как ``{date, created}`` и сбрасывается по дате;
* ``promote`` валидирует имя/категорию/фронтматтер, пишет ``SKILL.md`` с
  ``metadata.prokop: {origin: agent, candidate_id}``, сеет метрики и
  пересобирает индекс навыков (``generation + 1``);
* ошибки публикации (нет кандидата, имя занято) — :class:`CandidateError`,
  файлы при этом не меняются.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from prokop.learning.redact import redact
from prokop.learning.signals import Signals, analyze_messages, normalize_sequence
from prokop.logging_setup import get_logger
from prokop.skills import metrics as skill_metrics
from prokop.skills.access import validate_category, validate_name
from prokop.skills.discovery import SkillStore, discover_skills
from prokop.skills.index import SkillsIndex
from prokop.skills.model import SKILL_FILENAME, SkillError, parse_skill_file
from prokop.timeutil import now

log = get_logger("learning.candidate")

LEARNING_DIRNAME = "learning"
CANDIDATES_DIRNAME = "candidates"
STATE_FILENAME = "state.json"

#: Суточный лимит кандидатов по умолчанию.
DEFAULT_MAX_PER_DAY = 3

#: Виды кандидатов: ход агента и практика из каталога практик.
KINDS = ("turn", "practice")

#: Статусы кандидата.
STATUSES = ("new", "promoted", "rejected")

#: Длина хвоста sha256 в идентификаторе.
ID_HASH_LENGTH = 12

_ID_RE = re.compile(r"^LC-[0-9a-f]{12}$")

#: Слаг имени навыка: только безопасные символы.
_NAME_UNSAFE_RE = re.compile(r"[^\w\-]+", re.UNICODE)


class CandidateError(Exception):
    """Ошибка работы с кандидатом (пользовательская, код возврата 1)."""


# --- пути -----------------------------------------------------------------


def learning_dir(home: Path) -> Path:
    """Каталог learning loop в профиле."""
    return Path(home) / LEARNING_DIRNAME


def candidates_dir(home: Path) -> Path:
    """Каталог кандидатов в навыки."""
    return learning_dir(home) / CANDIDATES_DIRNAME


def state_path(home: Path) -> Path:
    """Файл суточного счётчика кандидатов."""
    return learning_dir(home) / STATE_FILENAME


def skills_root(home: Path) -> Path:
    """Корень навыков профиля (совпадает с CLI и инструментами навыков)."""
    return Path(home) / "skills"


# --- служебное чтение и запись --------------------------------------------


def _today() -> str:
    return now().date().isoformat()


def _read_json(path: Path) -> Optional[Any]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Атомарная запись JSON: временный файл рядом + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# --- идентификатор и содержимое кандидата ----------------------------------


def candidate_key(kind: str, tools: Iterable[str], reason: str) -> str:
    """Ключ дедупликации: sha256 от вида, последовательности инструментов и причины."""
    material = "\n".join(
        [
            str(kind or "").strip().lower(),
            "→".join(normalize_sequence(tools)),
            str(reason or "").strip(),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def candidate_id(kind: str, tools: Iterable[str], reason: str) -> str:
    """Идентификатор кандидата вида ``LC-<12 hex>``."""
    return f"LC-{candidate_key(kind, tools, reason)[:ID_HASH_LENGTH]}"


def skill_name(kind: str, tools: Iterable[str], key: str) -> str:
    """Детерминированное имя будущего навыка (слаг ≤ 64 символов)."""
    sequence = normalize_sequence(tools)
    parts = [str(kind or "turn").strip().lower(), *sequence[:3]]
    slug = "-".join(part for part in parts if part)
    slug = _NAME_UNSAFE_RE.sub("-", slug).strip("-_") or "turn"
    suffix = key[:6]
    return f"{slug[: 64 - len(suffix) - 1]}-{suffix}"


def _skill_body(name: str, kind: str, reason: str, tools: list[str], created: str) -> str:
    steps = "\n".join(
        f"{index}. `{tool}` — шаг проверенной работы." for index, tool in enumerate(tools, 1)
    ) or "1. Шагов не зафиксировано: ход был коротким по инструментам."
    return (
        f"# Навык {name}\n\n"
        f"Выведен из {'хода агента' if kind == 'turn' else 'практики'} {created} "
        f"по сигналам: {reason or '—'}.\n\n"
        "## Когда применять\n\n"
        "Когда задача повторяет тот же маршрут работы: те же инструменты в том же "
        "порядке и с тем же типом препятствия (ошибка и её исправление).\n\n"
        "## Порядок действий\n\n"
        f"{steps}\n\n"
        "## Проверка\n\n"
        "- Результат проверен командой, а не «на глаз».\n"
        "- Ошибки инструментов исправлены до финального ответа.\n"
    )


def build_candidate(
    signals: Signals,
    *,
    kind: str = "turn",
    practices_dir: Optional[str] = None,
    created: Optional[str] = None,
) -> dict[str, Any]:
    """Собрать кандидата из признаков хода (без записи на диск)."""
    kind = str(kind or "turn").strip().lower()
    if kind not in KINDS:
        raise CandidateError(f"неизвестный вид кандидата: {kind}")
    if not signals.significant:
        raise CandidateError("ход не значим: признаков меньше порога")

    sequence = list(signals.tools)
    reason = signals.reason
    key = candidate_key(kind, sequence, reason)
    identifier = f"LC-{key[:ID_HASH_LENGTH]}"
    name = skill_name(kind, sequence, key)
    timestamp = created or now().isoformat()
    source: dict[str, Any] = {
        "kind": kind,
        "tools": sequence,
        "reason": reason,
        "date": _today(),
    }
    if practices_dir:
        source["practices_dir"] = str(practices_dir)
    return {
        "id": identifier,
        "kind": kind,
        "name": name,
        "description": redact(
            f"Навык агента, выведенный из хода: {', '.join(sequence) or '—'}; "
            f"сигналы: {reason or '—'}."
        )[:1024],
        "body": redact(_skill_body(name, kind, reason, sequence, _today())),
        "signals": signals.as_dict(),
        "source": source,
        "status": "new",
        "seen_count": 1,
        "created": timestamp,
        "updated": timestamp,
    }


# --- суточный счётчик ------------------------------------------------------


def read_state(home: Path) -> dict[str, Any]:
    """Состояние суточного лимита: ``{date, created}`` сбросом по дате."""
    data = _read_json(state_path(home))
    today = _today()
    if not isinstance(data, dict) or data.get("date") != today:
        return {"date": today, "created": 0}
    try:
        created = int(data.get("created", 0))
    except (TypeError, ValueError):
        created = 0
    return {"date": today, "created": max(0, created)}


def candidates_today(home: Path) -> int:
    """Сколько кандидатов создано сегодня (для ``turn --json`` и CLI)."""
    return read_state(home)["created"]


# --- сохранение ------------------------------------------------------------


def save_candidate(
    home: Path,
    candidate: dict[str, Any],
    *,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
) -> tuple[dict[str, Any], bool]:
    """Сохранить кандидата с дедупликацией и суточным лимитом.

    Возвращает пару ``(кандидат, создан_ли_файл)``. Повтор с тем же ключом
    инкрементит ``seen_count`` у существующего файла; превышение лимита
    ничего не пишет.
    """
    identifier = str(candidate.get("id") or "")
    if not _ID_RE.match(identifier):
        raise CandidateError(f"неверный идентификатор кандидата: {identifier!r}")

    directory = candidates_dir(home)
    path = directory / f"{identifier}.json"

    if path.exists():
        existing = _read_json(path)
        if not isinstance(existing, dict):
            existing = dict(candidate)
        else:
            existing["seen_count"] = int(existing.get("seen_count", 1)) + 1
            existing["updated"] = now().isoformat()
        _atomic_write_json(path, existing)
        return existing, False

    state = read_state(home)
    limit = max(0, int(max_per_day))
    if state["created"] >= limit:
        return candidate, False

    _atomic_write_json(path, candidate)
    state["created"] += 1
    _atomic_write_json(state_path(home), state)
    return candidate, True


def collect_turn_candidate(
    home: Path,
    messages: Iterable[Any],
    *,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
    api_calls: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Собрать кандидата из сообщений хода; ``None`` — ход не значим."""
    signals = analyze_messages(messages, api_calls=api_calls)
    if not signals.significant:
        return None
    candidate, _created = save_candidate(
        home, build_candidate(signals), max_per_day=max_per_day
    )
    return candidate


# --- чтение ----------------------------------------------------------------


def _normalize_id(value: Any) -> str:
    text = str(value or "").strip()
    if text[:3].lower() == "lc-":
        text = "LC-" + text[3:]
    if not _ID_RE.match(text):
        raise CandidateError(f"неверный идентификатор кандидата: {value!r}")
    return text


def load_candidate(home: Path, candidate_id_value: Any) -> dict[str, Any]:
    """Прочитать кандидата по идентификатору (``CandidateError``, если нет)."""
    identifier = _normalize_id(candidate_id_value)
    path = candidates_dir(home) / f"{identifier}.json"
    data = _read_json(path)
    if not isinstance(data, dict):
        raise CandidateError(f"кандидат не найден: {identifier}")
    return data


def list_candidates(home: Path) -> list[dict[str, Any]]:
    """Все кандидаты профиля (свежие первыми)."""
    directory = candidates_dir(home)
    if not directory.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        data = _read_json(path)
        if isinstance(data, dict) and data.get("id"):
            items.append(data)
    return sorted(
        items,
        key=lambda item: (str(item.get("updated") or ""), str(item.get("id") or "")),
        reverse=True,
    )


# --- метрики и публикация ---------------------------------------------------


def seed_metrics(home: Path, name: str, identifier: str) -> dict[str, Any]:
    """Посеять метрики нового навыка в ``<skills_root>/.metrics.json``.

    Единственный источник счётчиков — :mod:`prokop.skills.metrics`: публикация
    обязана завести запись той же формы, что и обычное создание навыка, иначе
    куратор увидел бы навык как legacy.
    """
    return skill_metrics.seed(skills_root(home), name, candidate_id=identifier)


def _skill_text(candidate: dict[str, Any]) -> str:
    """Собрать ``SKILL.md`` кандидата с метаданными происхождения."""
    meta = {
        "name": candidate["name"],
        "description": candidate.get("description") or candidate["name"],
        "version": "0.1.0",
        "author": "prokop",
        "metadata": {
            "prokop": {
                "origin": "agent",
                "candidate_id": candidate["id"],
            }
        },
    }
    frontmatter = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
    body = str(candidate.get("body") or "").strip()
    return f"---\n{frontmatter}---\n\n{body}\n"


def _skill_target(home: Path, name: str, category: Optional[str]) -> Path:
    base = skills_root(home)
    if category:
        base = base / category
    return base / name


def _occupied_names(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {
        skill.name
        for skill in discover_skills([SkillStore(root, provenance="agent")])
    }


def _rollback_promotion(
    root: Path,
    target: Path,
    name: str,
    *,
    published: bool,
    index: SkillsIndex,
) -> None:
    """Откатить частичную публикацию: имя не должно остаться «занятым»."""
    if published and target.exists():
        shutil.rmtree(target, ignore_errors=True)
    try:
        skill_metrics.forget(root, name)
    except Exception as exc:  # noqa: BLE001 — откат best-effort
        log.warning("Откат метрик %s не удался: %s", name, exc)
    if published:
        try:
            index.invalidate()
            index.build(discover_skills([SkillStore(root, provenance="agent")]))
        except Exception as exc:  # noqa: BLE001 — индекс пересоберётся позже
            log.warning("Откат индекса навыков не удался: %s", exc)


def promote_candidate(home: Path, candidate_id_value: Any) -> dict[str, Any]:
    """Опубликовать кандидата как навык профиля.

    Порядок: проверки (статус, имя, категория, фронтматтер, занятость имени) →
    запись ``SKILL.md`` в скрытый staging-каталог → атомарное перемещение на
    место навыка → метрики → пересборка индекса (``generation + 1``) → отметка
    кандидата ``promoted``. При сбое на любом шаге опубликованный навык и его
    метрики откатываются, поэтому имя не остаётся «занятым» без индекса.
    """
    candidate = load_candidate(home, candidate_id_value)
    identifier = str(candidate.get("id"))
    status = str(candidate.get("status") or "new")
    if status != "new":
        raise CandidateError(f"кандидат {identifier} уже обработан: {status}")

    try:
        name = validate_name(candidate.get("name") or "")
        category = validate_category(candidate.get("category"))
    except SkillError as exc:
        raise CandidateError(f"кандидат {identifier}: {exc}") from exc

    content = _skill_text(candidate)
    try:
        parse_skill_file(content)
    except SkillError as exc:
        raise CandidateError(f"кандидат {identifier}: неверный навык: {exc}") from exc

    root = skills_root(home)
    target = _skill_target(home, name, category)
    if target.exists() or name in _occupied_names(root):
        raise CandidateError(f"имя занято: {name}")

    # Скрытый staging рядом с целью: сканер и проверка занятости его не видят.
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.parent / f".{name}.promote.tmp"
    if staged.exists():
        shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir()
    (staged / SKILL_FILENAME).write_text(content, encoding="utf-8")

    index = SkillsIndex(home=root)
    published = False
    entry: dict[str, Any] = {}
    try:
        os.replace(staged, target)
        published = True
        entry = seed_metrics(home, name, identifier)
        index.load_snapshot()
        index.invalidate()
        index.build(discover_skills([SkillStore(root, provenance="agent")]))

        candidate["status"] = "promoted"
        candidate["updated"] = now().isoformat()
        candidate["promoted"] = {
            "skill": name,
            "category": category or "",
            "generation": index.generation,
            "path": str(target / SKILL_FILENAME),
        }
        _atomic_write_json(candidates_dir(home) / f"{identifier}.json", candidate)
    except Exception as exc:  # noqa: BLE001 — публикация атомарна с откатом
        _rollback_promotion(root, target, name, published=published, index=index)
        raise CandidateError(f"публикация {identifier} не завершена: {exc}") from exc
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)

    return {
        "candidate_id": identifier,
        "name": name,
        "category": category or "",
        "path": str(target / SKILL_FILENAME),
        "generation": index.generation,
        "metrics": entry,
    }
