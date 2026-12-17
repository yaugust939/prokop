"""Тесты строгой секции ``calendar`` и пути к ``yandex_calendar.json``."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from prokop.calendar.config import (
    CALENDAR_KEYS,
    CalendarConfig,
    calendar_config_from_dict,
    calendar_creds_path,
)
from prokop.config import ConfigError


def test_defaults_from_none_and_empty():
    cfg = calendar_config_from_dict(None)
    assert cfg.enabled is False
    assert cfg.provider == "yandex"
    assert cfg.credentials_path is None
    assert cfg.allow_write is False
    assert cfg.base_url == "https://caldav.yandex.ru"
    assert cfg.token_url == "https://oauth.yandex.ru/token"
    assert cfg.timeout_s == 20.0
    assert cfg.default_days == 7
    assert cfg.max_events == 100
    assert cfg.max_description_chars == 4000
    assert calendar_config_from_dict({}) == cfg
    assert CALENDAR_KEYS == {
        "enabled",
        "provider",
        "credentials_path",
        "allow_write",
        "base_url",
        "token_url",
        "timeout_s",
        "default_days",
        "max_events",
        "max_description_chars",
    }


def test_full_parse_and_to_dict():
    cfg = calendar_config_from_dict(
        {
            "enabled": True,
            "provider": "yandex_calendar",
            "credentials_path": "secrets/custom.json",
            "allow_write": True,
            "base_url": "https://caldav.example.test/",
            "token_url": "https://oauth.example.test/token",
            "timeout_s": 120,
            "default_days": 60,
            "max_events": 500,
            "max_description_chars": 20000,
        }
    )
    assert cfg.enabled is True
    assert cfg.provider == "yandex"
    assert cfg.credentials_path == "secrets/custom.json"
    assert cfg.allow_write is True
    assert cfg.base_url == "https://caldav.example.test"
    assert cfg.token_url == "https://oauth.example.test/token"
    assert cfg.timeout_s == 120.0
    assert cfg.default_days == 60
    assert cfg.max_events == 500
    assert cfg.max_description_chars == 20000
    assert cfg.to_dict()["enabled"] is True
    with pytest.raises(FrozenInstanceError):
        cfg.enabled = False  # type: ignore[misc]


@pytest.mark.parametrize("section", [1, "calendar", [], True])
def test_non_dict_rejected(section):
    with pytest.raises(ConfigError) as exc_info:
        calendar_config_from_dict(section)
    assert "секция calendar должна быть словарём" in str(exc_info.value)


@pytest.mark.parametrize(
    "key", ["refresh_token", "client_secret", "token", "access_token", "unknown"]
)
def test_unknown_key_rejected_without_value(key):
    with pytest.raises(ConfigError) as exc_info:
        calendar_config_from_dict({key: "SECRET-VALUE"})
    message = str(exc_info.value)
    assert message == f"calendar.{key}: неизвестный ключ"
    assert "SECRET-VALUE" not in message


def test_provider_allowed_and_rejected():
    assert calendar_config_from_dict({"provider": "yandex"}).provider == "yandex"
    assert calendar_config_from_dict({"provider": "yandex_calendar"}).provider == "yandex"
    assert calendar_config_from_dict({"provider": " yandex "}).provider == "yandex"
    for bad in ("google", "", 1, True):
        with pytest.raises(ConfigError) as exc_info:
            calendar_config_from_dict({"provider": bad})
        assert "calendar.provider:" in str(exc_info.value)


@pytest.mark.parametrize("name", ["enabled", "allow_write"])
def test_bool_strict(name):
    assert getattr(calendar_config_from_dict({name: True}), name) is True
    for bad in (1, 0, "true", []):
        with pytest.raises(ConfigError) as exc_info:
            calendar_config_from_dict({name: bad})
        assert f"calendar.{name}:" in str(exc_info.value)


@pytest.mark.parametrize(
    "name,bad",
    [
        ("default_days", 0),
        ("default_days", 61),
        ("default_days", True),
        ("default_days", 1.5),
        ("default_days", "7"),
        ("max_events", 0),
        ("max_events", 501),
        ("max_events", True),
        ("max_description_chars", 199),
        ("max_description_chars", 20001),
        ("max_description_chars", "4000"),
        ("timeout_s", 0.5),
        ("timeout_s", 121),
        ("timeout_s", "20"),
        ("timeout_s", True),
        ("timeout_s", float("nan")),
        ("timeout_s", float("inf")),
    ],
)
def test_numeric_ranges_and_types(name, bad):
    with pytest.raises(ConfigError) as exc_info:
        calendar_config_from_dict({name: bad})
    assert f"calendar.{name}:" in str(exc_info.value)


def test_integral_float_int_accepted():
    cfg = calendar_config_from_dict({"max_events": 5.0, "timeout_s": 20})
    assert cfg.max_events == 5 and isinstance(cfg.max_events, int)
    assert cfg.timeout_s == 20.0


@pytest.mark.parametrize("name", ["base_url", "token_url"])
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "ftp://example.test",
        "https://user:pass@example.test",
        "https://user@example.test",
        "https://",
        "not-a-url",
        "https://example.test/a\nb",
        123,
    ],
)
def test_url_invalid(name, bad):
    with pytest.raises(ConfigError) as exc_info:
        calendar_config_from_dict({name: bad})
    assert f"calendar.{name}:" in str(exc_info.value)


def test_base_url_trailing_slash_stripped():
    cfg = calendar_config_from_dict(
        {"base_url": " https://caldav.yandex.ru/ ", "token_url": "https://oauth.yandex.ru/token"}
    )
    assert cfg.base_url == "https://caldav.yandex.ru"
    assert cfg.token_url == "https://oauth.yandex.ru/token"


@pytest.mark.parametrize("bad", ["", "   ", "a\x00b", 123, ["x"]])
def test_credentials_path_invalid(bad):
    with pytest.raises(ConfigError) as exc_info:
        calendar_config_from_dict({"credentials_path": bad})
    assert "calendar.credentials_path:" in str(exc_info.value)


def test_credentials_path_valid():
    cfg = calendar_config_from_dict({"credentials_path": " secrets/cal.json "})
    assert cfg.credentials_path == "secrets/cal.json"
    assert calendar_config_from_dict({"credentials_path": None}).credentials_path is None


def test_creds_path_precedence(tmp_path: Path):
    home = tmp_path / "profile"
    cfg = CalendarConfig(credentials_path="secrets/custom.json")
    assert calendar_creds_path(home, cfg, {}) == home / "secrets" / "custom.json"
    # env уступает секции
    assert calendar_creds_path(
        home, cfg, {"YANDEX_CALENDAR_CREDS": str(tmp_path / "env.json")}
    ) == home / "secrets" / "custom.json"
    # абсолютный путь из секции
    absolute = tmp_path / "abs.json"
    assert calendar_creds_path(
        home, CalendarConfig(credentials_path=str(absolute)), {}
    ) == absolute
    # env, если секция не задана
    assert calendar_creds_path(
        home, CalendarConfig(), {"YANDEX_CALENDAR_CREDS": str(absolute)}
    ) == absolute
    # относительный env — от профиля
    assert calendar_creds_path(
        home, CalendarConfig(), {"YANDEX_CALENDAR_CREDS": "other/cal.json"}
    ) == home / "other" / "cal.json"
    # пустой env игнорируется
    assert calendar_creds_path(
        home, CalendarConfig(), {"YANDEX_CALENDAR_CREDS": "  "}
    ) == home / "secrets" / "yandex_calendar.json"
    # значение по умолчанию
    assert calendar_creds_path(home, None, {}) == (
        home / "secrets" / "yandex_calendar.json"
    )
