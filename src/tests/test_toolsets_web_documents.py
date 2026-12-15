"""Тесты проводки наборов ``web``/``documents`` в тулбелт и ``ConfigError``.

Проверяются: дефолтный тулбелт ровно ``["skills_list","skill_view",
"skill_manage"]``; авторитетный ``web.enabled`` (включён — добавляет
``web_search``/``web_fetch`` перед ``subagents``; выключен — не даёт веб даже
при ``all``/явном списке); ``toolsets.disabled:[web]`` сильнее флага;
``documents`` — обычный тулсет (``[core, documents]`` → ``document_create``);
``delegate`` остаётся последним; реестр регистраторов и импорт модулей
инструментов без reportlab/docx; ``ConfigError`` из ``build_toolbelt``/
``build_turn_tools`` пробрасывается; шаблон профиля бенча новых инструментов
не получает. Сеть не используется.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from prokop.cli import commands
from prokop.config import Config, ConfigError
from prokop.tools.registry import reset_registry
from prokop.tools.toolsets import (
    DEFAULT_TOOLSETS,
    TOOL_REGISTRARS,
    build_toolbelt,
    discover_tools,
)

REPO = Path(__file__).resolve().parents[2]


def _names(schemas):
    return [schema["function"]["name"] for schema in schemas]


def test_default_toolbelt_is_exactly_core_skills():
    _, schemas = build_toolbelt(Config())
    assert _names(schemas) == ["skills_list", "skill_view", "skill_manage"]


def test_registry_contains_web_and_documents_registrars():
    modules = [module for module, _func in TOOL_REGISTRARS]
    assert "prokop.web.tools" in modules
    assert "prokop.documents.tool" in modules
    # web/documents идут после command и до subagents (delegate последним).
    assert modules.index("prokop.tools.command") < modules.index("prokop.web.tools")
    assert modules.index("prokop.documents.tool") < modules.index("prokop.subagents.tool")
    assert set(DEFAULT_TOOLSETS) >= {"web", "documents"}
    assert DEFAULT_TOOLSETS["web"].tools == ["web_search", "web_fetch"]
    assert DEFAULT_TOOLSETS["documents"].tools == ["document_create"]


def test_web_enabled_true_appends_web_after_core():
    config = Config.from_dict({"web": {"enabled": True, "provider": "ddg"}})
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == [
        "skills_list",
        "skill_view",
        "skill_manage",
        "web_search",
        "web_fetch",
    ]


@pytest.mark.parametrize(
    "toolsets",
    [
        {},
        {"enabled": ["all"]},
        {"enabled": ["core", "web"]},
        {"enabled": ["web"]},
        {"enabled": ["*"]},
    ],
)
def test_web_disabled_is_authoritative_even_for_all(toolsets):
    config = Config.from_dict(
        {"web": {"enabled": False}, "toolsets": toolsets}
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert "web_search" not in names
    assert "web_fetch" not in names


def test_web_disabled_explicit_toolsets_web_no_tools():
    config = Config.from_dict({"toolsets": {"enabled": ["web"]}})
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert names == []


def test_toolsets_disabled_web_wins_over_enabled_flag():
    config = Config.from_dict(
        {
            "web": {"enabled": True, "provider": "ddg"},
            "toolsets": {"enabled": ["core"], "disabled": ["web"]},
        }
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert names == ["skills_list", "skill_view", "skill_manage"]


def test_documents_is_ordinary_toolset():
    config = Config.from_dict({"toolsets": {"enabled": ["core", "documents"]}})
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == [
        "skills_list",
        "skill_view",
        "skill_manage",
        "document_create",
    ]
    # Без явного включения набора документа нет (даже при web.enabled).
    config = Config.from_dict({"web": {"enabled": True, "provider": "ddg"}})
    _, schemas = build_toolbelt(config)
    assert "document_create" not in _names(schemas)


def test_documents_available_through_all_alias():
    config = Config.from_dict({"toolsets": {"enabled": ["all"]}})
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert "document_create" in names
    assert "web_search" not in names
    assert "web_fetch" not in names


def test_subagents_stays_last_with_web_and_documents():
    config = Config.from_dict(
        {
            "web": {"enabled": True, "provider": "ddg"},
            "subagents": {"enabled": True},
            "toolsets": {"enabled": ["core", "documents"]},
        }
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert "web_search" in names and "web_fetch" in names
    assert "document_create" in names
    assert names.count("delegate") == 1
    assert names[-1] == "delegate"
    assert names.index("document_create") < len(names) - 1


def test_subagents_stays_last_with_all_alias():
    config = Config.from_dict(
        {
            "web": {"enabled": True, "provider": "ddg"},
            "subagents": {"enabled": True},
            "toolsets": {"enabled": ["all"]},
        }
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert names.count("delegate") == 1
    assert names[-1] == "delegate"
    assert "web_search" in names and "document_create" in names


def test_build_toolbelt_propagates_web_config_error():
    config = Config()
    config.web = {"provider": "brave"}  # нет api_key_env
    with pytest.raises(ConfigError) as excinfo:
        build_toolbelt(config)
    assert "web.api_key_env" in str(excinfo.value)

    config = Config()
    config.web = {"provider": "brave", "api_key": "sk-secret"}
    with pytest.raises(ConfigError) as excinfo:
        build_toolbelt(config)
    assert "web.api_key" in str(excinfo.value)


def test_build_turn_tools_propagates_config_error_and_returns_registry():
    config = Config()
    config.web = {"provider": "searxng"}  # нет base_url
    with pytest.raises(ConfigError) as excinfo:
        commands.build_turn_tools(config)
    assert "web.base_url" in str(excinfo.value)
    with pytest.raises(ConfigError):
        commands._turn_request(config, "привет")

    registry, schemas = commands.build_turn_tools(Config())
    assert registry is not None
    assert _names(schemas) == ["skills_list", "skill_view", "skill_manage"]


def test_discover_tools_registers_web_and_documents_without_heavy_imports():
    reset_registry()
    try:
        reg = discover_tools()
        names = reg.names()
        assert "web_search" in names and "web_fetch" in names
        assert "document_create" in names
    finally:
        reset_registry()


def test_import_toolsets_and_discover_no_reportlab_or_docx():
    src = Path(__file__).resolve().parents[1]
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "from prokop.tools.toolsets import discover_tools\n"
        "discover_tools()\n"
        "print(int('reportlab' in sys.modules), int('docx' in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(src),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0 0"


def test_bench_profile_template_has_no_new_tools():
    template = REPO / "bench" / "profile" / "config.template.yaml"
    data = yaml.safe_load(template.read_text(encoding="utf-8")) or {}
    config = Config.from_dict(data)
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert {"skills_list", "skill_view", "skill_manage", "run_command"} <= set(names)
    assert "web_search" not in names
    assert "web_fetch" not in names
    assert "document_create" not in names
    # Набор coding включает core + run_command, порядок стабилен.
    assert names == [
        "skills_list",
        "skill_view",
        "skill_manage",
        "run_command",
    ]
