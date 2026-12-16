"""Тесты T01 (0.19.0): настройки ``memory.sessions``/``memory.sources``,
пути ``sources.db`` и редакция текста перед записью в память.
"""

from __future__ import annotations

import pytest

from prokop import paths
from prokop.config import Config, ConfigError, MemoryConfig, load_config, save_config
from prokop.memory.redact import TRUNCATION_MARKER, redact_for_storage
from prokop.memory.settings import (
    MAX_MESSAGES_PER_SESSION_RANGE,
    MESSAGE_MAX_CHARS_RANGE,
    PROMPT_BUDGET_CHARS_RANGE,
    RECALL_BUDGET_CHARS_RANGE,
    RECALL_LIMIT_RANGE,
    SUMMARY_MAX_CHARS_RANGE,
    TOOL_SUMMARY_CHARS_RANGE,
    SessionsConfig,
    SourcesConfig,
    sessions_config_from_dict,
    sources_config_from_dict,
)


# --- дефолты ---------------------------------------------------------------


def test_defaults_are_opt_in_and_match_plan():
    """Дефолты 0.19.0 = поведение 0.18.1: обе секции выключены."""
    config = Config()
    assert isinstance(config.memory.sessions, SessionsConfig)
    assert isinstance(config.memory.sources, SourcesConfig)
    assert config.memory.sessions.enabled is False
    assert config.memory.sources.enabled is False

    sessions = config.memory.sessions
    assert sessions.journal is True
    assert sessions.summaries is True
    assert sessions.summary_max_chars == 1200
    assert sessions.recall_limit == 5
    assert sessions.recall_budget_chars == 800
    assert sessions.tool_summary_chars == 600
    assert sessions.message_max_chars == 20000
    assert sessions.max_messages_per_session == 5000
    assert sessions.retention_days == 0

    sources = config.memory.sources
    assert sources.inject is True
    assert sources.inject_dm is False
    assert sources.prompt_budget_chars == 600
    assert sources.max_participants_in_prompt == 10
    assert sources.max_sources == 500
    assert sources.max_participants == 2000
    assert sources.chat_info is True
    assert sources.retention_days == 0


def test_defaults_absent_sections_give_default_configs():
    """Отсутствие ключей memory.sessions/sources = дефолты."""
    config = Config.from_dict({"memory": {"provider": "file"}})
    assert config.memory.sessions == SessionsConfig()
    assert config.memory.sources == SourcesConfig()
    assert Config.from_dict(None).memory.sessions == SessionsConfig()
    assert Config.from_dict({"memory": None}).memory.sources == SourcesConfig()


def test_memory_to_dict_includes_new_sections():
    data = Config().to_dict()["memory"]
    assert data["provider"] is None
    assert data["options"] == {}
    assert data["sessions"]["enabled"] is False
    assert data["sessions"]["recall_limit"] == 5
    assert data["sources"]["enabled"] is False
    assert data["sources"]["chat_info"] is True


# --- разбор полной секции --------------------------------------------------


def test_parse_full_sections_from_dict():
    config = Config.from_dict(
        {
            "memory": {
                "provider": "file",
                "options": {"max_records": 10},
                "sessions": {
                    "enabled": True,
                    "journal": False,
                    "summaries": False,
                    "summary_max_chars": 2000,
                    "recall_limit": 7,
                    "recall_budget_chars": 900,
                    "tool_summary_chars": 500,
                    "message_max_chars": 30000,
                    "max_messages_per_session": 1000,
                    "retention_days": 30,
                },
                "sources": {
                    "enabled": True,
                    "inject": False,
                    "inject_dm": True,
                    "prompt_budget_chars": 700,
                    "max_participants_in_prompt": 4,
                    "max_sources": 100,
                    "max_participants": 300,
                    "chat_info": False,
                    "retention_days": 7,
                },
            }
        }
    )
    memory = config.memory
    assert memory.provider == "file"
    assert memory.options == {"max_records": 10}
    assert memory.sessions == SessionsConfig(
        enabled=True,
        journal=False,
        summaries=False,
        summary_max_chars=2000,
        recall_limit=7,
        recall_budget_chars=900,
        tool_summary_chars=500,
        message_max_chars=30000,
        max_messages_per_session=1000,
        retention_days=30,
    )
    assert memory.sources == SourcesConfig(
        enabled=True,
        inject=False,
        inject_dm=True,
        prompt_budget_chars=700,
        max_participants_in_prompt=4,
        max_sources=100,
        max_participants=300,
        chat_info=False,
        retention_days=7,
    )


def test_parse_from_yaml_roundtrip(home):
    """Полный YAML-профиль с новыми ключами читается и пишется обратно."""
    config = Config()
    config.memory.provider = "file"
    config.memory.sessions = sessions_config_from_dict(
        {"enabled": True, "recall_limit": 9, "retention_days": 14}
    )
    config.memory.sources = sources_config_from_dict(
        {"enabled": True, "inject_dm": True, "max_sources": 42}
    )
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.memory == config.memory
    assert loaded.memory.sessions.enabled is True
    assert loaded.memory.sessions.recall_limit == 9
    assert loaded.memory.sources.enabled is True
    assert loaded.memory.sources.inject_dm is True
    assert loaded.memory.sources.max_sources == 42


# --- строгость: неизвестный ключ и неверный тип ---------------------------


def test_unknown_key_raises_config_error():
    with pytest.raises(ConfigError, match=r"memory\.sessions\.nope"):
        Config.from_dict({"memory": {"sessions": {"nope": 1}}})
    with pytest.raises(ConfigError, match=r"memory\.sources\.bogus"):
        Config.from_dict({"memory": {"sources": {"bogus": True}}})
    with pytest.raises(ConfigError, match=r"memory\.other"):
        MemoryConfig.from_dict({"other": 1})


def test_non_dict_sections_raise_config_error():
    with pytest.raises(ConfigError):
        Config.from_dict({"memory": {"sessions": "yes"}})
    with pytest.raises(ConfigError):
        Config.from_dict({"memory": {"sources": ["x"]}})
    with pytest.raises(ConfigError):
        Config.from_dict({"memory": "file"})
    with pytest.raises(ConfigError):
        Config.from_dict({"memory": {"options": "x"}})
    with pytest.raises(ConfigError):
        Config.from_dict({"memory": {"provider": 123}})


def test_bool_is_strict():
    """Строки/числа вместо bool — ошибка конфигурации."""
    for bad in ("yes", "true", 1, 0, "да"):
        with pytest.raises(ConfigError, match=r"memory\.sessions\.enabled"):
            sessions_config_from_dict({"enabled": bad})
        with pytest.raises(ConfigError, match=r"memory\.sources\.enabled"):
            sources_config_from_dict({"enabled": bad})
    with pytest.raises(ConfigError, match=r"memory\.sessions\.journal"):
        sessions_config_from_dict({"journal": "on"})
    with pytest.raises(ConfigError, match=r"memory\.sources\.inject_dm"):
        sources_config_from_dict({"inject_dm": "no"})


def test_int_is_strict():
    """Строка/дробное/bool вместо целого — ошибка конфигурации."""
    for bad in ("5", 1.5, True, ["1"]):
        with pytest.raises(ConfigError, match=r"memory\.sessions\.recall_limit"):
            sessions_config_from_dict({"recall_limit": bad})
        with pytest.raises(ConfigError, match=r"memory\.sources\.max_sources"):
            sources_config_from_dict({"max_sources": bad})


def test_int_accepts_integral_float():
    assert sessions_config_from_dict({"recall_limit": 7.0}).recall_limit == 7


# --- зажим диапазонов ------------------------------------------------------


def test_sessions_values_are_clamped():
    low = sessions_config_from_dict(
        {
            "summary_max_chars": 1,
            "recall_limit": -5,
            "recall_budget_chars": 0,
            "tool_summary_chars": 1,
            "message_max_chars": 1,
            "max_messages_per_session": 0,
            "retention_days": -1,
        }
    )
    assert low.summary_max_chars == SUMMARY_MAX_CHARS_RANGE[0]
    assert low.recall_limit == RECALL_LIMIT_RANGE[0]
    assert low.recall_budget_chars == RECALL_BUDGET_CHARS_RANGE[0]
    assert low.tool_summary_chars == TOOL_SUMMARY_CHARS_RANGE[0]
    assert low.message_max_chars == MESSAGE_MAX_CHARS_RANGE[0]
    assert low.max_messages_per_session == MAX_MESSAGES_PER_SESSION_RANGE[0]
    assert low.retention_days == 0

    high = sessions_config_from_dict(
        {
            "summary_max_chars": 10**9,
            "recall_limit": 10**9,
            "recall_budget_chars": 10**9,
            "tool_summary_chars": 10**9,
            "message_max_chars": 10**9,
            "max_messages_per_session": 10**9,
            "retention_days": 10**9,
        }
    )
    assert high.summary_max_chars == SUMMARY_MAX_CHARS_RANGE[1]
    assert high.recall_limit == RECALL_LIMIT_RANGE[1]
    assert high.recall_budget_chars == RECALL_BUDGET_CHARS_RANGE[1]
    assert high.tool_summary_chars == TOOL_SUMMARY_CHARS_RANGE[1]
    assert high.message_max_chars == MESSAGE_MAX_CHARS_RANGE[1]
    assert high.max_messages_per_session == MAX_MESSAGES_PER_SESSION_RANGE[1]
    assert high.retention_days == 3650


def test_sources_values_are_clamped():
    low = sources_config_from_dict(
        {
            "prompt_budget_chars": 1,
            "max_participants_in_prompt": -3,
            "max_sources": 0,
            "max_participants": 0,
            "retention_days": -10,
        }
    )
    assert low.prompt_budget_chars == PROMPT_BUDGET_CHARS_RANGE[0]
    assert low.max_participants_in_prompt == 0
    assert low.max_sources == 1
    assert low.max_participants == 1
    assert low.retention_days == 0

    high = sources_config_from_dict(
        {
            "prompt_budget_chars": 10**9,
            "max_participants_in_prompt": 10**9,
            "max_sources": 10**9,
            "max_participants": 10**9,
            "retention_days": 10**9,
        }
    )
    assert high.prompt_budget_chars == PROMPT_BUDGET_CHARS_RANGE[1]
    assert high.max_participants_in_prompt == 100
    assert high.max_sources == 100000
    assert high.max_participants == 100000
    assert high.retention_days == 3650


# --- redact_for_storage ----------------------------------------------------


def test_redact_for_storage_masks_token_and_email():
    result = redact_for_storage("token=abc user@mail.ru")
    assert "abc" not in result
    assert "user@mail.ru" not in result
    assert "token=***" in result
    assert "[EMAIL]" in result


def test_redact_for_storage_masks_sk_bearer_phone():
    text = (
        "ключ sk-abcdefgh1234 и Bearer eyJhbGciOi.abc "
        "телефон +7 (999) 123-45-67, почта ivan.petrov@example.org"
    )
    result = redact_for_storage(text)
    assert "sk-abcdefgh1234" not in result
    assert "eyJhbGciOi.abc" not in result
    assert "123-45-67" not in result
    assert "ivan.petrov@example.org" not in result
    assert "[PHONE]" in result
    assert "[EMAIL]" in result


def test_redact_for_storage_keeps_plain_text():
    assert redact_for_storage("обычный текст без секретов") == "обычный текст без секретов"
    assert redact_for_storage(None) == ""


def test_redact_for_storage_truncates_after_masking():
    text = "token=abcdefghij " + "x" * 100
    result = redact_for_storage(text, max_chars=30)
    assert len(result) == 30
    assert result.endswith(TRUNCATION_MARKER)
    assert "abcdefghij" not in result

    short = redact_for_storage("коротко", max_chars=100)
    assert short == "коротко"
    assert redact_for_storage("текст", max_chars=0) == ""
    assert redact_for_storage("текст", max_chars=1) == TRUNCATION_MARKER


# --- пути sources.db -------------------------------------------------------


def test_sources_database_path_helpers(home):
    assert paths.SOURCES_DB_NAME == "sources.db"
    assert paths.sources_database_path(home).resolve() == home.resolve() / "sources.db"
    assert paths.resolve_sources_path().resolve() == home.resolve() / "test" / "sources.db"
    assert paths.resolve_sources_path("other").resolve() == (
        home.resolve() / "other" / "sources.db"
    )
    assert not paths.resolve_sources_path().exists()


def test_existing_config_sections_still_parse():
    """Старые ключи конфигурации не сломаны."""
    config = Config.from_dict(
        {
            "memory": {"provider": "file", "options": {"a": 1}},
            "gates": {"enabled": True},
            "runs": {"keep": 5},
        }
    )
    assert config.memory.provider == "file"
    assert config.memory.options == {"a": 1}
    assert config.gates.enabled is True
    assert config.runs.keep == 5
    assert config.memory.sessions.enabled is False
