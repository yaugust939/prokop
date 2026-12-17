"""Тесты строгой секции ``mail`` и пути к ``mail.json``."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from prokop.config import ConfigError
from prokop.mail.config import (
    MAIL_KEYS,
    MailConfig,
    mail_config_from_dict,
    mail_creds_path,
)


def test_defaults_from_none_and_empty():
    cfg = mail_config_from_dict(None)
    assert cfg.enabled is False
    assert cfg.credentials_path is None
    assert cfg.allow_write is False
    assert cfg.timeout_s == 20.0
    assert cfg.max_list == 20
    assert cfg.max_chars == 20000
    assert cfg.max_search_results == 50
    assert cfg.max_attachments == 10
    assert cfg.max_attachment_bytes == 10 * 1024 * 1024
    assert cfg.max_message_bytes == 5 * 1024 * 1024
    assert mail_config_from_dict({}) == cfg
    assert MAIL_KEYS == {
        "enabled",
        "credentials_path",
        "allow_write",
        "timeout_s",
        "max_list",
        "max_chars",
        "max_search_results",
        "max_attachments",
        "max_attachment_bytes",
        "max_message_bytes",
    }


def test_full_parse_and_to_dict():
    cfg = mail_config_from_dict(
        {
            "enabled": True,
            "credentials_path": "secrets/custom.json",
            "allow_write": True,
            "timeout_s": 120,
            "max_list": 100,
            "max_chars": 500,
            "max_search_results": 200,
            "max_attachments": 50,
            "max_attachment_bytes": 50 * 1024 * 1024,
            "max_message_bytes": 64 * 1024,
        }
    )
    assert cfg.enabled is True
    assert cfg.credentials_path == "secrets/custom.json"
    assert cfg.allow_write is True
    assert cfg.timeout_s == 120.0
    assert cfg.max_list == 100
    assert cfg.max_chars == 500
    assert cfg.max_search_results == 200
    assert cfg.max_attachments == 50
    assert cfg.max_attachment_bytes == 50 * 1024 * 1024
    assert cfg.max_message_bytes == 64 * 1024
    assert cfg.to_dict()["enabled"] is True
    with pytest.raises(FrozenInstanceError):
        cfg.enabled = False  # type: ignore[misc]


@pytest.mark.parametrize("section", [1, "mail", [], True])
def test_non_dict_rejected(section):
    with pytest.raises(ConfigError) as exc_info:
        mail_config_from_dict(section)
    assert "секция mail должна быть словарём" in str(exc_info.value)


@pytest.mark.parametrize(
    "key", ["login", "password", "token", "imap_host", "unknown"]
)
def test_unknown_key_rejected_without_value(key):
    with pytest.raises(ConfigError) as exc_info:
        mail_config_from_dict({key: "SECRET-VALUE"})
    message = str(exc_info.value)
    assert message == f"mail.{key}: неизвестный ключ"
    assert "SECRET-VALUE" not in message


@pytest.mark.parametrize("name", ["enabled", "allow_write"])
def test_bool_strict(name):
    assert getattr(mail_config_from_dict({name: True}), name) is True
    for bad in (1, 0, "true", []):
        with pytest.raises(ConfigError) as exc_info:
            mail_config_from_dict({name: bad})
        assert f"mail.{name}:" in str(exc_info.value)


@pytest.mark.parametrize(
    "name,bad",
    [
        ("max_list", 0),
        ("max_list", 101),
        ("max_list", True),
        ("max_list", 1.5),
        ("max_list", "5"),
        ("max_chars", 499),
        ("max_chars", 100001),
        ("max_search_results", 0),
        ("max_search_results", 201),
        ("max_attachments", 0),
        ("max_attachments", 51),
        ("max_attachment_bytes", 1023),
        ("max_attachment_bytes", 50 * 1024 * 1024 + 1),
        ("max_message_bytes", 64 * 1024 - 1),
        ("max_message_bytes", 50 * 1024 * 1024 + 1),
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
        mail_config_from_dict({name: bad})
    assert f"mail.{name}:" in str(exc_info.value)


def test_integral_float_int_accepted():
    cfg = mail_config_from_dict({"max_list": 5.0})
    assert cfg.max_list == 5 and isinstance(cfg.max_list, int)


@pytest.mark.parametrize("bad", ["", "   ", "a\x00b", 123, ["x"]])
def test_credentials_path_invalid(bad):
    with pytest.raises(ConfigError) as exc_info:
        mail_config_from_dict({"credentials_path": bad})
    assert "mail.credentials_path:" in str(exc_info.value)


def test_credentials_path_valid():
    cfg = mail_config_from_dict({"credentials_path": " secrets/mail.json "})
    assert cfg.credentials_path == "secrets/mail.json"
    assert mail_config_from_dict({"credentials_path": None}).credentials_path is None


def test_creds_path_precedence(tmp_path: Path):
    home = tmp_path / "profile"
    cfg = MailConfig(credentials_path="secrets/custom.json")
    assert mail_creds_path(home, cfg, {}) == home / "secrets" / "custom.json"
    # env уступает секции
    assert mail_creds_path(
        home, cfg, {"MAIL_CREDS": str(tmp_path / "env.json")}
    ) == home / "secrets" / "custom.json"
    # абсолютный путь из секции
    absolute = tmp_path / "abs.json"
    assert mail_creds_path(
        home, MailConfig(credentials_path=str(absolute)), {}
    ) == absolute
    # env, если секция не задана
    assert mail_creds_path(
        home, MailConfig(), {"MAIL_CREDS": str(absolute)}
    ) == absolute
    # относительный env — от профиля
    assert mail_creds_path(
        home, MailConfig(), {"MAIL_CREDS": "other/mail.json"}
    ) == home / "other" / "mail.json"
    # пустой env игнорируется
    assert mail_creds_path(
        home, MailConfig(), {"MAIL_CREDS": "  "}
    ) == home / "secrets" / "mail.json"
    # значение по умолчанию
    assert mail_creds_path(home, MailConfig(), {}) == home / "secrets" / "mail.json"
