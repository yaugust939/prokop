"""Тесты интеграции computer_use с реестром и наборами."""

from __future__ import annotations

from prokop.tools.registry import Tool, ToolRegistry, get_registry, reset_registry
from prokop.tools.toolsets import (
    DEFAULT_TOOLSETS,
    Toolset,
    get_tool_definitions,
    resolve_toolset,
)

#: Точный состав набора `gui`: наследование `core` (включая набор `skills`) + computer_use.
GUI_COMPOSITION = {"skills_list", "skill_view", "skill_manage", "computer_use"}


def test_gui_toolset_resolves_to_exact_composition():
    """Строгая проверка состава: равенство множества, лишний инструмент ломает тест."""
    names = resolve_toolset("gui")
    assert set(names) == GUI_COMPOSITION
    assert len(names) == len(GUI_COMPOSITION), "в наборе есть дубли"


def test_gui_toolset_rejects_injected_tool():
    """Негатив: инъекция постороннего инструмента в набор ловится проверкой на равенство."""
    gui = DEFAULT_TOOLSETS["gui"]
    mutated = Toolset(
        name=gui.name,
        description=gui.description,
        tools=[*gui.tools, "rm_rf"],
        includes=list(gui.includes),
    )
    table = {**DEFAULT_TOOLSETS, "gui": mutated}

    names = resolve_toolset("gui", table=table)
    assert "rm_rf" in names
    assert set(names) != GUI_COMPOSITION, "проверка на равенство должна ловить лишний инструмент"


def test_gui_toolset_includes_core_composition():
    # gui наследует core без цикла: состав ядра целиком входит в gui
    assert set(resolve_toolset("core")) <= set(resolve_toolset("gui"))


def test_disabling_skills_subtracts_only_its_delta():
    """Отключение набора, включённого в `core`: вычитается только его дельта.

    Своего состава у `core` нет (только `includes=["skills"]`), поэтому после
    вычитания `skills` ядро пусто — поведение зафиксировано здесь. Инструменты
    других наборов при этом не затрагиваются.
    """
    registry = ToolRegistry()
    for name in ("skills_list", "skill_view", "skill_manage"):
        registry.register(
            Tool(name=name, toolset="skills", schema={"description": name}, handler=lambda **_: "{}")
        )

    assert get_tool_definitions(["core"], ["skills"], registry=registry) == []

    enabled = get_tool_definitions(["core"], [], registry=registry)
    assert {schema["function"]["name"] for schema in enabled} == set(resolve_toolset("skills"))


def test_computer_use_registered_in_gui_toolset():
    import importlib

    import prokop.computer.tool as t

    reset_registry()
    try:
        # перезапускаем регистрацию после сброса реестра
        importlib.reload(t)
        reg = get_registry()
        tool = reg.get("computer_use")
        assert tool is not None
        assert tool.toolset == "gui"
        # инструмент в схеме набора gui
        names = resolve_toolset("gui")
        assert "computer_use" in names
    finally:
        reset_registry()


def test_computer_use_hidden_when_backend_missing():
    import importlib

    import prokop.computer.tool as t

    reset_registry()
    try:
        importlib.reload(t)
        reg = get_registry()
        tool = reg.get("computer_use")
        assert tool is not None
        # имитируем отсутствие бэкенда на уровне check_fn
        tool.check_fn = lambda: False
        assert tool.is_available() is False
        schemas = get_tool_definitions(["gui"])
        assert schemas == []  # схема не попадает в итоговый список
    finally:
        reset_registry()
