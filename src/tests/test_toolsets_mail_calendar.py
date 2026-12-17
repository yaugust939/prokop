"""Тесты проводки наборов ``mail``/``calendar`` в тулбелт и ``ConfigError``.

Проверяются: дефолтный тулбелт ровно ``["skills_list","skill_view",
"skill_manage"]``; ``mail``/``calendar`` не входят в ``DEFAULT_ENABLED``;
авторитетные флаги ``mail.enabled``/``calendar.enabled`` (включён — набор
добавляется после ``web``/``ocr`` и до ``subagents``; выключен — не даёт
инструментов даже при ``all``/``*``/явном списке); ``toolsets.disabled``
сильнее флага; ``delegate`` остаётся последним; строгий разбор секций и
``ConfigError`` из ``build_toolbelt``; схемы новых инструментов без
``"type": [...]``; порядок регистраторов; ``Config.from_dict`` отвергает
не-словарь. Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError
from prokop.tools.registry import ToolRegistry, reset_registry
from prokop.tools.toolsets import (
    DEFAULT_ENABLED,
    DEFAULT_TOOLSETS,
    TOOL_REGISTRARS,
    build_toolbelt,
    discover_tools,
)

MAIL_TOOLS = [
    "mail_accounts",
    "mail_folders",
    "mail_list",
    "mail_search",
    "mail_read",
    "mail_attachments",
    "mail_flag",
    "mail_move",
    "mail_send",
]

CALENDAR_TOOLS = [
    "cal_calendars",
    "cal_events",
    "cal_event_get",
    "cal_today",
    "cal_week",
    "cal_create",
    "cal_update",
    "cal_delete",
]

CORE_TOOLS = ["skills_list", "skill_view", "skill_manage"]


def _names(schemas):
    return [schema["function"]["name"] for schema in schemas]


def test_default_toolbelt_is_exactly_core_skills():
    _, schemas = build_toolbelt(Config())
    assert _names(schemas) == CORE_TOOLS


def test_mail_and_calendar_not_in_default_enabled():
    assert "mail" not in DEFAULT_ENABLED
    assert "calendar" not in DEFAULT_ENABLED


def test_toolsets_registry_entries():
    assert set(DEFAULT_TOOLSETS) >= {"mail", "calendar"}
    assert DEFAULT_TOOLSETS["mail"].tools == MAIL_TOOLS
    assert DEFAULT_TOOLSETS["calendar"].tools == CALENDAR_TOOLS
    assert DEFAULT_TOOLSETS["mail"].includes == []
    assert DEFAULT_TOOLSETS["calendar"].includes == []


def test_tool_registrars_order():
    modules = [module for module, _func in TOOL_REGISTRARS]
    assert "prokop.mail.tools" in modules
    assert "prokop.calendar.tools" in modules
    assert (
        modules.index("prokop.tools.command")
        < modules.index("prokop.web.tools")
        < modules.index("prokop.tools.ocr_tool")
        < modules.index("prokop.mail.tools")
        < modules.index("prokop.calendar.tools")
        < modules.index("prokop.subagents.tool")
    )


@pytest.mark.parametrize(
    "toolsets",
    [
        {},
        {"enabled": ["all"]},
        {"enabled": ["*"]},
        {"enabled": ["core", "mail"]},
        {"enabled": ["mail"]},
        {"enabled": ["core", "calendar"]},
        {"enabled": ["calendar"]},
    ],
)
def test_mail_and_calendar_disabled_by_default_even_for_all(toolsets):
    config = Config.from_dict({"toolsets": toolsets})
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    for tool in MAIL_TOOLS + CALENDAR_TOOLS:
        assert tool not in names


def test_mail_disabled_explicit_flag_blocks_other_toolset_enabling():
    config = Config.from_dict({"toolsets": {"enabled": ["mail", "calendar"]}})
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == []


def test_mail_enabled_appends_nine_tools_after_core():
    config = Config.from_dict({"mail": {"enabled": True}})
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == CORE_TOOLS + MAIL_TOOLS


def test_calendar_enabled_appends_eight_tools_after_core():
    config = Config.from_dict({"calendar": {"enabled": True}})
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == CORE_TOOLS + CALENDAR_TOOLS


def test_mail_enabled_comes_after_web_and_ocr_before_subagents():
    config = Config.from_dict(
        {
            "web": {"enabled": True, "provider": "ddg"},
            "mail": {"enabled": True},
            "subagents": {"enabled": True},
            "toolsets": {"enabled": ["core", "ocr"]},
        }
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert names == (
        CORE_TOOLS
        + ["ocr_recognize"]
        + ["web_search", "web_fetch"]
        + MAIL_TOOLS
        + ["delegate"]
    )
    assert names[-1] == "delegate"


def test_both_enabled_order_mail_then_calendar_then_subagents():
    config = Config.from_dict(
        {
            "web": {"enabled": True, "provider": "ddg"},
            "mail": {"enabled": True},
            "calendar": {"enabled": True},
            "subagents": {"enabled": True},
        }
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert names == (
        CORE_TOOLS
        + ["web_search", "web_fetch"]
        + MAIL_TOOLS
        + CALENDAR_TOOLS
        + ["delegate"]
    )
    assert names[-1] == "delegate"
    assert names.count("delegate") == 1


@pytest.mark.parametrize(
    "section",
    ["mail", "calendar"],
)
def test_toolsets_disabled_wins_over_enabled_flag(section):
    config = Config.from_dict(
        {
            section: {"enabled": True},
            "toolsets": {"enabled": ["core"], "disabled": [section]},
        }
    )
    _, schemas = build_toolbelt(config)
    assert _names(schemas) == CORE_TOOLS


def test_mail_enabled_with_all_alias_does_not_duplicate():
    config = Config.from_dict(
        {"mail": {"enabled": True}, "toolsets": {"enabled": ["all"]}}
    )
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    assert all(tool in names for tool in MAIL_TOOLS)
    assert len(names) == len(set(names))


def test_disabled_flag_with_all_alias_excludes_mail_and_calendar():
    config = Config.from_dict({"toolsets": {"enabled": ["all"]}})
    _, schemas = build_toolbelt(config)
    names = _names(schemas)
    for tool in MAIL_TOOLS + CALENDAR_TOOLS:
        assert tool not in names


@pytest.mark.parametrize("section", ["mail", "calendar"])
def test_from_dict_rejects_scalar_section(section):
    with pytest.raises(ConfigError) as excinfo:
        Config.from_dict({section: "x"})
    assert f"секция {section} должна быть словарём" in str(excinfo.value)


def test_from_dict_missing_sections_are_empty_dicts():
    config = Config.from_dict({})
    assert config.mail == {}
    assert config.calendar == {}


def test_from_dict_passes_sections_through():
    config = Config.from_dict(
        {"mail": {"enabled": True}, "calendar": {"enabled": True}}
    )
    assert config.mail == {"enabled": True}
    assert config.calendar == {"enabled": True}


def test_build_toolbelt_propagates_mail_config_error():
    config = Config()
    config.mail = {"enabled": True, "login": "user@example.com"}
    with pytest.raises(ConfigError) as excinfo:
        build_toolbelt(config)
    assert "mail.login" in str(excinfo.value)


def test_build_toolbelt_propagates_calendar_config_error():
    config = Config()
    config.calendar = {"enabled": True, "refresh_token": "secret-token"}
    with pytest.raises(ConfigError) as excinfo:
        build_toolbelt(config)
    assert "calendar.refresh_token" in str(excinfo.value)


def test_build_toolbelt_propagates_wrong_type_sections():
    config = Config()
    config.mail = "not-a-dict"
    with pytest.raises(ConfigError):
        build_toolbelt(config)

    config = Config()
    config.calendar = ["not", "a", "dict"]
    with pytest.raises(ConfigError):
        build_toolbelt(config)


def _has_type_list(node) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "type" and isinstance(value, list):
                return True
            if _has_type_list(value):
                return True
    elif isinstance(node, (list, tuple)):
        return any(_has_type_list(item) for item in node)
    return False


def test_new_tool_schemas_have_no_type_arrays():
    reg = discover_tools()
    assert isinstance(reg, ToolRegistry)
    names = set(reg.names())
    for tool in MAIL_TOOLS + CALENDAR_TOOLS:
        assert tool in names, f"инструмент {tool} не зарегистрирован"
        schema = reg.get(tool).openai_schema()
        assert not _has_type_list(schema), f"{tool}: массив в type ломает GigaChat"
        assert schema["function"]["parameters"]["type"] == "object"


def test_discover_tools_registers_mail_and_calendar():
    reset_registry()
    try:
        reg = discover_tools()
        names = set(reg.names())
        assert set(MAIL_TOOLS) <= names
        assert set(CALENDAR_TOOLS) <= names
    finally:
        reset_registry()
