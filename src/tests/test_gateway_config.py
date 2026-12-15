"""Тесты конфигурации гейтвея: секция, платформы, токены из окружения, доступ.

Проверяется главное для человека и для безопасности: гейтвей выключен по
умолчанию, неизвестные ключи — ошибка, токен берётся только из окружения и его
значение не попадает в текст ошибки, белый список даёт допуск, VK без
сообщества не собирается.
"""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError, load_config, save_config
from prokop.gateway.config import (
    DEFAULT_DRAIN_SECONDS,
    DEFAULT_MAX_CONCURRENT_TURNS,
    DEFAULT_POLL_TIMEOUT,
    DEFAULT_TOKEN_ENV,
    PLATFORMS,
    GatewayConfig,
    PlatformConfig,
    build_adapters,
    build_authorizer,
    gateway_config_from_dict,
)
from prokop.gateway.guard import TurnMode
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import DEFAULT_RESUME_PROMPT
from prokop.gateway.telegram import TelegramAdapter
from prokop.gateway.vk import VkAdapter

TOKEN = "123456:SECRET-TELEGRAM-TOKEN"
VK_TOKEN = "vk1.a.SECRET-VK-TOKEN"


# --- секция профиля --------------------------------------------------------


def test_config_without_gateway_section_is_empty():
    assert Config.from_dict({}).gateway == {}
    assert Config().to_dict()["gateway"] == {}


def test_config_rejects_non_dict_gateway_section():
    with pytest.raises(ConfigError):
        Config.from_dict({"gateway": "включить"})


def test_config_gateway_roundtrip_through_yaml(home):
    section = {
        "enabled": True,
        "turn_mode": "queue",
        "platforms": {"telegram": {"enabled": True, "allowed": ["42"]}},
    }
    config = Config.from_dict({"gateway": section})
    save_config(config, home)

    loaded = load_config(home)
    assert loaded.gateway == section
    assert Config.from_dict(config.to_dict()).gateway == section


def test_config_keeps_unknown_gateway_keys_raw():
    """Строгая проверка ключей — в gateway.config, а не в схеме профиля."""
    config = Config.from_dict({"gateway": {"enabled": True, "platfroms": {}}})
    assert config.gateway["platfroms"] == {}
    with pytest.raises(ConfigError):
        gateway_config_from_dict(config.gateway)


# --- умолчания -------------------------------------------------------------


def test_defaults_are_off_and_safe():
    config = gateway_config_from_dict(None)

    assert config.enabled is False
    assert config.platforms == {}
    assert config.require_mention is True
    assert config.turn_mode == TurnMode.INTERRUPT.value
    assert config.max_concurrent_turns == DEFAULT_MAX_CONCURRENT_TURNS
    assert config.drain_seconds == DEFAULT_DRAIN_SECONDS
    assert config.poll_timeout == DEFAULT_POLL_TIMEOUT
    assert config.resume_prompt == DEFAULT_RESUME_PROMPT
    assert config.allow_all is False


def test_empty_section_is_disabled_gateway():
    config = gateway_config_from_dict({})
    assert config.enabled is False
    assert config.enabled_platforms() == []
    assert build_adapters(config, {}) == []


def test_platform_token_env_defaults_are_named():
    config = gateway_config_from_dict(
        {"enabled": True, "platforms": {"telegram": {"enabled": True}}}
    )
    assert config.platform("telegram").token_env == DEFAULT_TOKEN_ENV["telegram"]
    assert PLATFORMS == ("telegram", "max", "vk")


def test_gateway_config_is_independent_object():
    assert isinstance(gateway_config_from_dict({"enabled": True}), GatewayConfig)
    assert isinstance(PlatformConfig(name="telegram"), PlatformConfig)


# --- строгая проверка ключей ----------------------------------------------


def test_unknown_section_key_is_error():
    with pytest.raises(ConfigError) as excinfo:
        gateway_config_from_dict({"enabled": True, "platfroms": {}})
    assert "platfroms" in str(excinfo.value)


def test_unknown_platform_is_error():
    with pytest.raises(ConfigError) as excinfo:
        gateway_config_from_dict({"platforms": {"discord": {"enabled": True}}})
    assert "discord" in str(excinfo.value)


def test_unknown_platform_key_is_error():
    with pytest.raises(ConfigError) as excinfo:
        gateway_config_from_dict(
            {"platforms": {"telegram": {"enabled": True, "tokne_env": "X"}}}
        )
    assert "tokne_env" in str(excinfo.value)


def test_platform_section_must_be_dict():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"telegram": "да"}})


def test_platforms_section_must_be_dict():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": ["telegram"]})


def test_invalid_turn_mode_is_error():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"turn_mode": "перебить"})


def test_turn_mode_queue_parsed():
    config = gateway_config_from_dict({"turn_mode": "QUEUE"})
    assert config.turn_mode == "queue"
    assert config.session_guard().mode is TurnMode.QUEUE


def test_invalid_numbers_are_errors():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"max_concurrent_turns": 0})
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"max_concurrent_turns": "много"})
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"drain_seconds": -1})
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"poll_timeout": 0})


def test_empty_resume_prompt_is_error():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"resume_prompt": "   "})


def test_allowed_must_be_list():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"telegram": {"allowed": "42"}}})


# --- сборка адаптеров ------------------------------------------------------


def test_disabled_gateway_builds_no_adapters():
    config = gateway_config_from_dict(
        {"platforms": {"telegram": {"enabled": True, "token_env": "TG"}}}
    )
    assert config.platform("telegram").enabled is True
    assert build_adapters(config, {"TG": TOKEN}) == []


def test_disabled_platform_is_skipped():
    config = gateway_config_from_dict(
        {
            "enabled": True,
            "platforms": {
                "telegram": {"enabled": True},
                "max": {"enabled": False},
            },
        }
    )
    adapters = build_adapters(config, {DEFAULT_TOKEN_ENV["telegram"]: TOKEN})
    assert [adapter.platform for adapter in adapters] == ["telegram"]
    assert isinstance(adapters[0], TelegramAdapter)


def test_all_three_platforms_build():
    config = gateway_config_from_dict(
        {
            "enabled": True,
            "platforms": {
                "telegram": {"enabled": True},
                "max": {"enabled": True},
                "vk": {"enabled": True, "group_id": 123456},
            },
        }
    )
    adapters = build_adapters(
        config,
        {
            DEFAULT_TOKEN_ENV["telegram"]: TOKEN,
            DEFAULT_TOKEN_ENV["max"]: "max-token",
            DEFAULT_TOKEN_ENV["vk"]: VK_TOKEN,
        },
    )

    by_platform = {adapter.platform: adapter for adapter in adapters}
    assert set(by_platform) == {"telegram", "max", "vk"}
    assert isinstance(by_platform["max"], MaxAdapter)
    assert isinstance(by_platform["vk"], VkAdapter)
    assert by_platform["vk"].group_id == 123456


def test_missing_token_env_is_error_without_value():
    config = gateway_config_from_dict(
        {"enabled": True, "platforms": {"telegram": {"enabled": True}}}
    )
    with pytest.raises(ConfigError) as excinfo:
        build_adapters(config, {})

    text = str(excinfo.value)
    assert DEFAULT_TOKEN_ENV["telegram"] in text
    assert TOKEN not in text


def test_empty_token_value_is_missing():
    config = gateway_config_from_dict(
        {"enabled": True, "platforms": {"telegram": {"enabled": True}}}
    )
    with pytest.raises(ConfigError):
        build_adapters(config, {DEFAULT_TOKEN_ENV["telegram"]: "   "})


def test_token_value_never_appears_in_errors():
    config = gateway_config_from_dict(
        {
            "enabled": True,
            "platforms": {
                "vk": {"enabled": True, "group_id": 777},
                "telegram": {"enabled": True},
            },
        }
    )
    env = {DEFAULT_TOKEN_ENV["vk"]: VK_TOKEN}
    with pytest.raises(ConfigError) as excinfo:
        build_adapters(config, env)

    text = str(excinfo.value)
    assert VK_TOKEN not in text
    assert DEFAULT_TOKEN_ENV["telegram"] in text


def test_vk_requires_group_id():
    with pytest.raises(ConfigError) as excinfo:
        gateway_config_from_dict({"platforms": {"vk": {"enabled": True}}})
    assert "group_id" in str(excinfo.value)


def test_vk_group_id_parsed_from_string():
    config = gateway_config_from_dict(
        {"platforms": {"vk": {"enabled": True, "group_id": "123456"}}}
    )
    assert config.platform("vk").group_id == 123456


def test_vk_group_id_must_be_positive_number():
    with pytest.raises(ConfigError):
        gateway_config_from_dict(
            {"platforms": {"vk": {"enabled": True, "group_id": "abc"}}}
        )
    with pytest.raises(ConfigError):
        gateway_config_from_dict(
            {"platforms": {"vk": {"enabled": True, "group_id": -5}}}
        )


# --- доступ ----------------------------------------------------------------


def test_allowed_users_are_granted():
    config = gateway_config_from_dict(
        {
            "platforms": {
                "telegram": {"allowed": ["42", 43]},
                "max": {"allowed": ["77"]},
            }
        }
    )
    gate = build_authorizer(config)

    assert gate.authorize("telegram", "42").allowed is True
    assert gate.authorize("telegram", "43").allowed is True
    assert gate.authorize("max", "77").allowed is True
    assert gate.authorize("telegram", "77").allowed is False
    assert gate.allow_all is False


def test_allow_all_opens_gateway():
    config = gateway_config_from_dict({"allow_all": True})
    assert build_authorizer(config).authorize("telegram", "кто-угодно").allowed is True


def test_platform_allow_all_opens_gateway():
    """``allow_all`` платформы поднимает глобальный флаг ядра (документировано)."""
    config = gateway_config_from_dict(
        {"platforms": {"max": {"allow_all": True}}}
    )
    assert build_authorizer(config).allow_all is True


def test_no_access_settings_denies_all():
    gate = build_authorizer(gateway_config_from_dict({}))
    assert gate.authorize("telegram", "42").allowed is False


# --- политика адресации и режим хода ---------------------------------------


def test_addressing_policy_follows_require_mention():
    strict = gateway_config_from_dict({})
    loose = gateway_config_from_dict({"require_mention": False})

    assert strict.addressing_policy().require_mention is True
    assert loose.addressing_policy().require_mention is False


def test_session_guard_mode_from_config():
    config = gateway_config_from_dict({"turn_mode": "queue"})
    assert config.session_guard().mode is TurnMode.QUEUE


def test_token_env_names_lists_enabled_platforms_only():
    config = gateway_config_from_dict(
        {
            "enabled": True,
            "platforms": {
                "telegram": {"enabled": True},
                "max": {"enabled": True, "token_env": "MY_MAX_TOKEN"},
                "vk": {"enabled": False},
            },
        }
    )
    assert config.token_env_names() == [
        DEFAULT_TOKEN_ENV["telegram"],
        "MY_MAX_TOKEN",
    ]


# --- белый список чатов и require_mention по платформам ---------------------


def test_platform_chat_and_mention_defaults():
    config = gateway_config_from_dict({"platforms": {"max": {}}})
    platform = config.platform("max")

    assert platform.allowed_chats == []
    assert platform.require_mention is None


def test_allowed_chats_parsed_from_ints_and_strings():
    config = gateway_config_from_dict(
        {"platforms": {"max": {"allowed_chats": ["-100", 200, " 300 ", ""]}}}
    )
    assert config.platform("max").allowed_chats == ["-100", "200", "300"]


def test_allowed_chats_must_be_list():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"max": {"allowed_chats": "-100"}}})
    with pytest.raises(ConfigError):
        gateway_config_from_dict(
            {"platforms": {"max": {"allowed_chats": {"chat": "-100"}}}}
        )
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"max": {"allowed_chats": [True]}}})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        ("да", True),
        ("нет", False),
        (None, None),
    ],
)
def test_platform_require_mention_parsed(raw, expected):
    config = gateway_config_from_dict(
        {"platforms": {"max": {"require_mention": raw}}}
    )
    assert config.platform("max").require_mention is expected


def test_platform_require_mention_rejects_bad_values():
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"max": {"require_mention": "может"}}})
    with pytest.raises(ConfigError):
        gateway_config_from_dict({"platforms": {"max": {"require_mention": ["да"]}}})


def test_addressing_policy_per_platform_override_and_inheritance():
    config = gateway_config_from_dict(
        {
            "require_mention": True,
            "platforms": {
                "max": {"require_mention": False},
                "telegram": {"require_mention": None},
                "vk": {"require_mention": "false"},
            },
        }
    )

    assert config.addressing_policy("max").require_mention is False
    assert config.addressing_policy("telegram").require_mention is True
    assert config.addressing_policy("vk").require_mention is False
    assert config.addressing_policy("unknown").require_mention is True
    assert config.addressing_policy().require_mention is True


def test_global_require_mention_used_when_platform_silent():
    config = gateway_config_from_dict(
        {"require_mention": False, "platforms": {"max": {}}}
    )
    assert config.addressing_policy("max").require_mention is False
    assert config.addressing_policy().require_mention is False


def test_build_authorizer_honors_allowed_chats_with_allow_all():
    config = gateway_config_from_dict(
        {
            "allow_all": True,
            "platforms": {"max": {"allowed_chats": ["-100"]}},
        }
    )
    gate = build_authorizer(config)

    assert gate.authorize("max", "anyone", chat_id="-100").allowed is True
    assert gate.authorize("max", "anyone", chat_id="-200").allowed is False
    assert gate.authorize("max", "anyone").allowed is True
    assert gate.authorize("telegram", "anyone", chat_id="-200").allowed is True
