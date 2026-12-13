"""Роутер оркестратора: текст запроса → проект и агент. Без LLM.

Порядок правил (контракт ``openspec/changes/orchestrator`` — dispatch/registry):

1. **явное указание** — ``session_id`` (``ses_…``) с известным проектом, затем
   путь каталога (``D:\\проект``, ``/srv/проект``, ``./проект``, ``~/проект``),
   затем тег ``#project:<alias>`` (машинная форма: так тегируют крон-задачи и
   автозадачи), затем имя проекта (``name`` из реестра или имя каталога);
2. **реестр** — упоминание ``alias`` проекта, иначе ``routing_keywords``
   (substring, регистронезависимо);
3. **``global``** — системный/кросс-проектный запрос (``все проекты``,
   ``по всем проектам``, ``глобальн…``, ``кросс-проект…``);
4. **``cwd``** — каталог вызова: проект, в чей каталог он вложен (самый
   длинный префикс).

Неоднозначность (два проекта в одном правиле, неизвестный тег, ``cwd`` не
принадлежит ни одному проекту) → ``None``: ровно один уточняющий вопрос
задаёт LLM-агент, роутер не угадывает. Скилы в промпт добавляются отдельно
(упоминанием в тексте задачи) — здесь они не выбираются.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from prokop.orchestrator import registry as registry_mod
from prokop.orchestrator.registry import GLOBAL_PROJECT, Project, Snapshot, norm_path
from prokop.orchestrator.tasks import DEFAULT_AGENT

#: Идентификатор сессии opencode в свободном тексте.
SESSION_RX = re.compile(r"\bses_[0-9A-Za-z]+\b")

#: Тег проекта из крон-задач и автозадач.
TAG_RX = re.compile(r"#project:([\w.-]+)", re.IGNORECASE)

#: Похоже на путь: диск Windows, ``~``, ``./``/``../``, абсолютный POSIX.
PATH_RX = re.compile(r"(?:[A-Za-z]:[\\/]|~[\\/]|\.{1,2}[\\/]|(?<![\w])/)[^\s\"'«»]+")

#: Маркеры системного/кросс-проектного запроса.
GLOBAL_MARKERS: tuple[str, ...] = (
    "все проекты",
    "всех проектов",
    "все проектам",
    "по всем проектам",
    "во всех проектах",
    "глобальн",
    "кросс-проект",
    "межпроектн",
    "сводка по проектам",
)

#: Минимальная длина имени проекта для совпадения «по имени».
NAME_MIN_LENGTH = 3


@dataclass(frozen=True)
class Route:
    """Результат маршрутизации: куда и кем идёт задача."""

    project: str
    agent: str
    reason: str
    alias: Optional[str] = None
    session_id: Optional[str] = None

    @property
    def is_global(self) -> bool:
        """Запрос ушёл в виртуальный проект ``global``."""
        return self.project == GLOBAL_PROJECT or self.alias == GLOBAL_PROJECT

    @property
    def is_session(self) -> bool:
        """Нужно продолжать существующую сессию (``--session X --continue``)."""
        return bool(self.session_id)


# --- служебное -------------------------------------------------------------


def _snapshot(source: Any) -> Snapshot:
    """Привести аргумент к снимку реестра (``None`` — читаем файл)."""
    if source is None:
        return registry_mod.load()
    if isinstance(source, Snapshot):
        return source
    if isinstance(source, dict):
        return Snapshot.from_dict(source)
    raise TypeError(f"ожидался снимок реестра, получено {type(source).__name__}")


def _cmp(path: str) -> str:
    """Путь для сравнения: прямые слэши, без хвостового разделителя, нижний регистр."""
    return norm_path(path).replace("\\", "/").rstrip("/").lower()


def _is_under(child: str, parent: str) -> bool:
    """``child`` лежит внутри ``parent`` (или совпадает с ним)."""
    needle = _cmp(parent)
    target = _cmp(child)
    if not needle or not target:
        return False
    return target == needle or target.startswith(needle + "/")


def _has_word(text: str, word: str) -> bool:
    """Слово (алиас, имя, ключ) встречается в тексте целиком, без учёта регистра."""
    value = (word or "").strip()
    if not value:
        return False
    pattern = r"(?<![\w-])" + re.escape(value) + r"(?![\w-])"
    return re.search(pattern, text or "", re.IGNORECASE) is not None


def _dedup(projects: Iterable[Project]) -> list[Project]:
    """Убрать повторы проектов по пути, сохранив порядок."""
    seen: set[str] = set()
    result: list[Project] = []
    for project in projects:
        key = _cmp(project.path) or project.alias
        if key in seen:
            continue
        seen.add(key)
        result.append(project)
    return result


def _agent_for(project: Optional[Project]) -> str:
    """Агент проекта по умолчанию."""
    if project is not None and project.default_agent:
        return project.default_agent
    return DEFAULT_AGENT


def _is_global_project(project: Project) -> bool:
    """Виртуальный ``global`` (путь — корень ФС)."""
    return project.alias == GLOBAL_PROJECT or not project.path.strip("/\\")


# --- правила ---------------------------------------------------------------


def _find_session(text: str) -> Optional[str]:
    """Первое упоминание ``session_id`` в тексте."""
    match = SESSION_RX.search(text or "")
    return match.group(0) if match else None


def _path_candidates(text: str) -> list[str]:
    """Существующие каталоги, упомянутые в тексте путём."""
    found: list[str] = []
    for raw in PATH_RX.findall(text or ""):
        token = raw.rstrip(".,;:!?)»\"'")
        if not token:
            continue
        try:
            candidate = Path(token).expanduser()
            if not candidate.is_dir():
                continue
        except (OSError, ValueError):  # pragma: no cover - экзотические строки
            continue
        value = norm_path(candidate)
        if value and value not in found:
            found.append(value)
    return found


def _project_for_path(path: str, snapshot: Snapshot) -> Optional[Project]:
    """Проект по точному пути, иначе самый длинный объемлющий проект."""
    exact = snapshot.project_by_path(path)
    if exact is not None:
        return exact
    best: Optional[Project] = None
    best_len = -1
    for project in snapshot.projects:
        if _is_global_project(project) or not project.path:
            continue
        if _is_under(path, project.path) and len(project.path) > best_len:
            best, best_len = project, len(project.path)
    return best


def _name_candidates(text: str, snapshot: Snapshot) -> list[Project]:
    """Проекты, чьё имя или имя каталога упомянуто в тексте."""
    hits: list[Project] = []
    for project in snapshot.projects:
        if _is_global_project(project):
            continue
        names = {
            (project.name or "").strip(),
            Path(project.path.rstrip("/\\") or project.path).name,
        }
        for name in names:
            if len(name) >= NAME_MIN_LENGTH and _has_word(text, name):
                hits.append(project)
                break
    return hits


def _tag_aliases(text: str, tag: Optional[str]) -> list[str]:
    """Алиасы из тегов ``#project:<alias>`` и явного аргумента ``tag``."""
    values = [match.lower() for match in TAG_RX.findall(text or "")]
    if tag:
        values.append(str(tag).strip().lower().lstrip("#").removeprefix("project:"))
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


def _route(
    project: Optional[Project],
    *,
    path: str,
    agent: Optional[str],
    reason: str,
    session_id: Optional[str],
    alias: Optional[str] = None,
) -> Route:
    """Собрать ``Route`` из проекта реестра или явного пути."""
    return Route(
        project=project.path if project is not None else path,
        agent=agent or _agent_for(project),
        reason=reason,
        alias=(project.alias if project is not None else alias),
        session_id=session_id,
    )


def _is_global_request(text: str) -> bool:
    """Запрос относится ко всем проектам сразу."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in GLOBAL_MARKERS)


def _project_by_cwd(cwd: str, snapshot: Snapshot) -> Optional[Project]:
    """Проект, в каталог которого вложен ``cwd`` (самый длинный префикс)."""
    target = norm_path(cwd)
    if not target:
        return None
    best: Optional[Project] = None
    best_len = -1
    for project in snapshot.projects:
        if _is_global_project(project) or not project.path:
            continue
        if _is_under(target, project.path) and len(project.path) > best_len:
            best, best_len = project, len(project.path)
    return best


def route(
    text: str,
    cwd: Optional[str] = None,
    *,
    registry: Any = None,
    tag: Optional[str] = None,
) -> Optional[Route]:
    """Определить проект и агента для запроса.

    ``registry`` — снимок реестра (``registry.Snapshot``, его ``dict`` или
    ``None`` — читается ``orchestrator/registry.json``). ``cwd`` — каталог
    вызова; ``None`` означает «сигнала нет» (правило ``cwd`` не применяется).
    ``tag`` — алиас проекта, переданный вызывающим кодом (крон-задача).

    Возвращает ``Route`` либо ``None``, если нужен уточняющий вопрос.
    """
    prompt = (text or "").strip()
    snapshot = _snapshot(registry)
    session_id = _find_session(prompt)

    # 1a. явный session_id с известным проектом.
    if session_id:
        project = snapshot.project_for_session(session_id)
        if project is not None:
            return _route(
                project,
                path=project.path,
                agent=None,
                reason="session",
                session_id=session_id,
            )

    # 1b. явный путь.
    paths = _path_candidates(prompt)
    if len(paths) > 1:
        return None
    if paths:
        project = _project_for_path(paths[0], snapshot)
        return _route(
            project,
            path=paths[0],
            agent=None,
            reason="explicit:path",
            session_id=session_id,
        )

    # 1c. тег `#project:<alias>` — машинная форма явного указания.
    tags = _tag_aliases(prompt, tag)
    if tags:
        found = _dedup(
            [project for project in (snapshot.project_by_alias(a) for a in tags) if project]
        )
        if len(found) > 1:
            return None
        if not found:
            # Явный тег на несуществующий проект: не угадываем, нужен вопрос.
            return None
        project = found[0]
        return _route(
            project,
            path=project.path,
            agent=None,
            reason="tag",
            session_id=session_id,
        )

    # 1d. явное имя проекта (тег уже отработан и не участвует в сравнении).
    named = _dedup(_name_candidates(prompt, snapshot))
    if len(named) > 1:
        return None
    if named:
        return _route(
            named[0],
            path=named[0].path,
            agent=None,
            reason="explicit:name",
            session_id=session_id,
        )

    # 2. реестр: алиас → routing_keywords.
    alias_hits = _dedup(
        [
            project
            for project in snapshot.projects
            if project.alias and _has_word(prompt, project.alias)
        ]
    )
    if len(alias_hits) > 1:
        return None
    if alias_hits:
        project = alias_hits[0]
        return _route(
            project,
            path=project.path,
            agent=None,
            reason="alias",
            session_id=session_id,
        )

    keyword_hits = _dedup(
        [
            project
            for project in snapshot.projects
            if any(_has_word(prompt, keyword) for keyword in project.routing_keywords)
        ]
    )
    if len(keyword_hits) > 1:
        return None
    if keyword_hits:
        project = keyword_hits[0]
        return _route(
            project,
            path=project.path,
            agent=None,
            reason="keyword",
            session_id=session_id,
        )

    # 3. системный/кросс-проектный запрос → global.
    if _is_global_request(prompt):
        return Route(
            project=GLOBAL_PROJECT,
            agent=_agent_for(snapshot.project_by_alias(GLOBAL_PROJECT)),
            reason="global",
            alias=GLOBAL_PROJECT,
            session_id=session_id,
        )

    # 4. каталог вызова.
    if cwd is not None:
        project = _project_by_cwd(str(cwd), snapshot)
        if project is None:
            return None
        return _route(
            project,
            path=project.path,
            agent=None,
            reason="cwd",
            session_id=session_id,
        )

    # Сессия есть, проекта нет — продолжаем её в global.
    if session_id:
        return Route(
            project=GLOBAL_PROJECT,
            agent=DEFAULT_AGENT,
            reason="session:unresolved",
            alias=GLOBAL_PROJECT,
            session_id=session_id,
        )
    return None


def route_with_question(
    text: str,
    cwd: Optional[str] = None,
    *,
    registry: Any = None,
    tag: Optional[str] = None,
) -> tuple[Optional[Route], Optional[str]]:
    """``route`` плюс текст единственного уточняющего вопроса при ``None``."""
    result = route(text, cwd, registry=registry, tag=tag)
    if result is not None:
        return result, None
    snapshot = _snapshot(registry)
    known = ", ".join(sorted(p.alias for p in snapshot.projects if p.alias)) or "реестр пуст"
    question = (
        "В каком проекте выполнить задачу? "
        f"Известные алиасы: {known}. "
        "Можно ответить `#project:<alias>` или путём каталога."
    )
    return None, question


__all__ = [
    "GLOBAL_MARKERS",
    "Route",
    "route",
    "route_with_question",
]
