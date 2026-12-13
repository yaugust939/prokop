"""Тесты роутера: текст запроса → проект и агент, без LLM.

Порядок правил из контракта: явный путь/имя (и ``session_id``) → алиас/тег →
``global`` → ``cwd``; неоднозначность даёт ``None`` (нужен один вопрос).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from prokop.orchestrator import registry as reg
from prokop.orchestrator.registry import GLOBAL_PROJECT, Project, Session, Snapshot
from prokop.orchestrator.router import Route, route, route_with_question
from prokop.orchestrator.tasks import DEFAULT_AGENT


@pytest.fixture()
def layout(tmp_path) -> dict[str, Path]:
    """Каталоги проектов на диске: нужны для правила ``cwd`` и явного пути."""
    kladez = tmp_path / "OBS_API_Kladez"
    ranxigs = tmp_path / "SERV_NAUCHRUK"
    nested = kladez / "src" / "api"
    for path in (kladez, ranxigs, nested):
        path.mkdir(parents=True)
    return {"kladez": kladez, "ranxigs": ranxigs, "nested": nested, "root": tmp_path}


@pytest.fixture()
def snapshot(layout) -> Snapshot:
    """Снимок реестра: два реальных проекта и виртуальный ``global``."""
    kladez = reg.norm_path(layout["kladez"])
    ranxigs = reg.norm_path(layout["ranxigs"])
    projects = [
        Project(
            path=kladez,
            alias="kladez",
            name="OBS_API_Kladez",
            project_id="p1",
            routing_keywords=("витрина", "gibdd"),
        ),
        Project(
            path=ranxigs,
            alias="ranxigs",
            name="SERV_NAUCHRUK",
            project_id="p2",
            routing_keywords=("вак-статья",),
        ),
        Project(path=reg.norm_path("/"), alias=GLOBAL_PROJECT, name=GLOBAL_PROJECT, project_id="global"),
    ]
    sessions = [
        Session(
            id="ses_alpha0001",
            project_id="p1",
            alias="kladez",
            directory=kladez,
            title="прогон тестов",
        )
    ]
    return Snapshot(
        projects=projects,
        sessions=sessions,
        aliases={"kladez": kladez, "ranxigs": ranxigs, GLOBAL_PROJECT: reg.norm_path("/")},
    )


# --- 1. явный путь ---------------------------------------------------------


def test_explicit_path_wins(snapshot, layout):
    """Путь каталога в тексте → этот проект (правило выше алиасов)."""
    prompt = f"выполни в {layout['kladez']} перечисли файлы"
    result = route(prompt, registry=snapshot)

    assert result is not None
    assert result.project == reg.norm_path(layout["kladez"])
    assert result.reason == "explicit:path"
    assert result.alias == "kladez"
    assert result.agent == DEFAULT_AGENT


def test_explicit_nested_path_maps_to_project(snapshot, layout):
    """Вложенный каталог → корень проекта, а не сам подкаталог."""
    result = route(f"проверь {layout['nested']}", registry=snapshot)
    assert result is not None
    assert result.project == reg.norm_path(layout["kladez"])
    assert result.reason == "explicit:path"


# --- 2. алиас и тег --------------------------------------------------------


def test_alias_from_registry(snapshot, layout):
    """Упоминание алиаса → проект без явного пути."""
    result = route("ranxigs прибери входящие", registry=snapshot)
    assert result is not None
    assert result.project == reg.norm_path(layout["ranxigs"])
    assert result.reason == "alias"
    assert result.alias == "ranxigs"


def test_project_tag_from_cron(snapshot, layout):
    """Тег ``#project:<alias>`` из крон-задачи → этот проект."""
    result = route("#project:ranxigs проверь git status", registry=snapshot)
    assert result is not None
    assert result.project == reg.norm_path(layout["ranxigs"])
    assert result.reason == "tag"

    # тег, переданный вызывающим кодом (крон), равнозначен инлайн-тегу
    passed = route("проверь git status", registry=snapshot, tag="ranxigs")
    assert passed is not None and passed.project == result.project and passed.reason == "tag"

    unknown = route("#project:нетакого перечисли файлы", registry=snapshot)
    assert unknown is None


def test_tag_beats_project_name_in_text(snapshot, layout):
    """Тег сильнее упоминания другого проекта: ``#project:x`` — машинное указание."""
    result = route(
        "#project:ranxigs проверь git status, OBS_API_Kladez не трогай",
        registry=snapshot,
    )
    assert result is not None
    assert result.project == reg.norm_path(layout["ranxigs"])
    assert result.reason == "tag"


def test_routing_keywords_match(snapshot, layout):
    """Ключевое слово проекта («вак-статья») выбирает проект без алиаса."""
    result = route("нужна вак-статья по безопасности", registry=snapshot)
    assert result is not None
    assert result.project == reg.norm_path(layout["ranxigs"])
    assert result.reason == "keyword"


# --- 3. global -------------------------------------------------------------


def test_global_request(snapshot):
    """Системный/кросс-проектный запрос → виртуальный проект ``global``."""
    result = route("сводка по всем проектам за день", registry=snapshot)
    assert result is not None
    assert result.project == GLOBAL_PROJECT
    assert result.reason == "global"
    assert result.is_global
    assert result.agent == DEFAULT_AGENT


# --- 4. cwd ----------------------------------------------------------------


def test_cwd_of_call(snapshot, layout):
    """Каталог вызова внутри проекта → этот проект."""
    result = route("перечисли файлы", str(layout["nested"]), registry=snapshot)
    assert result is not None
    assert result.project == reg.norm_path(layout["kladez"])
    assert result.reason == "cwd"

    # cwd вне известных проектов — не угадываем
    assert route("перечисли файлы", str(layout["root"] / "чужой"), registry=snapshot) is None


# --- сессия ----------------------------------------------------------------


def test_session_continue(snapshot, layout):
    """``продолжи сессию ses_…`` → проект сессии и её id (``--session --continue``)."""
    result = route("продолжи сессию ses_alpha0001", registry=snapshot)
    assert result is not None
    assert result.session_id == "ses_alpha0001"
    assert result.project == reg.norm_path(layout["kladez"])
    assert result.reason == "session"
    assert result.is_session

    unknown = route("продолжи сессию ses_unknown42", registry=snapshot)
    assert unknown is not None
    assert unknown.session_id == "ses_unknown42"
    assert unknown.project == GLOBAL_PROJECT
    assert unknown.reason == "session:unresolved"


# --- 6. неоднозначность ----------------------------------------------------


def test_ambiguous_request_asks_question(snapshot):
    """Два проекта в одном правиле → ``None`` и один уточняющий вопрос."""
    assert route("kladez и ranxigs — сравни отчёты", registry=snapshot) is None
    assert route("непонятно что сделать", registry=snapshot) is None

    result, question = route_with_question("kladez и ranxigs — сравни", registry=snapshot)
    assert result is None
    assert question and "kladez" in question and "ranxigs" in question


# --- прочее ----------------------------------------------------------------


def test_route_accepts_snapshot_dict(snapshot, layout):
    """Роутер принимает сериализованный снимок (из файла/MCP-инструмента)."""
    result = route("kladez перечисли файлы", registry=snapshot.to_dict())
    assert isinstance(result, Route)
    assert result.project == reg.norm_path(layout["kladez"])


def test_router_has_no_llm_and_no_personal_paths():
    """Роутер детерминирован: ни сети, ни личных путей в модуле."""
    source = Path(__import__("prokop.orchestrator.router", fromlist=["__file__"]).__file__)
    text = source.read_text(encoding="utf-8")
    for forbidden in ("httpx", "requests", "openai", "anthropic"):
        assert forbidden not in text, forbidden
    assert "C:\\Users" not in text and "C:/Users" not in text
