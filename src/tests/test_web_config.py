"""Тесты строгой конфигурации веб-контура (секция ``web``).

Проверяются умолчания (веб выключен, провайдер ``ddg``), полный разбор,
обязательность ``base_url``/``api_key_env``, шаблон имени переменной,
запрет ключа ``api_key`` в YAML, неизвестные ключи, типы и диапазоны.
Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import ConfigError
from prokop.web.config import (
    PROVIDERS,
    WebConfig,
    web_config_from_dict,
)


def test_defaults_web_disabled_and_ddg():
    for data in (None, {}):
        cfg = web_config_from_dict(data)
        assert cfg == WebConfig()
        assert cfg.enabled is False
        assert cfg.provider == "ddg"
        assert cfg.base_url is None
        assert cfg.api_key_env is None
        assert cfg.timeout_s == 10.0
        assert cfg.max_results == 5
        assert cfg.max_fetch_chars == 4000
        assert cfg.max_fetch_bytes == 2_000_000
        assert cfg.max_calls_per_turn == 8
        assert cfg.cache_ttl_s == 300
        assert cfg.cache_max_entries == 128
        assert set(PROVIDERS) == {"ddg", "searxng", "mojeek", "brave", "serpapi", "browser"}


def test_full_valid_config_parsed():
    cfg = web_config_from_dict(
        {
            "enabled": True,
            "provider": "searxng",
            "base_url": "https://searx.example.com",
            "api_key_env": "SEARX_API_KEY",
            "timeout_s": 5.5,
            "max_results": 10,
            "max_fetch_chars": 8000,
            "max_fetch_bytes": 500_000,
            "max_calls_per_turn": 20,
            "cache_ttl_s": 0,
            "cache_max_entries": 500,
        }
    )
    assert cfg.enabled is True
    assert cfg.provider == "searxng"
    assert cfg.base_url == "https://searx.example.com"
    assert cfg.api_key_env == "SEARX_API_KEY"
    assert cfg.timeout_s == 5.5
    assert cfg.max_results == 10
    assert cfg.max_fetch_chars == 8000
    assert cfg.max_fetch_bytes == 500_000
    assert cfg.max_calls_per_turn == 20
    assert cfg.cache_ttl_s == 0
    assert cfg.cache_max_entries == 500


@pytest.mark.parametrize(
    "provider", ["ddg", "mojeek", "searxng", "brave", "serpapi", "browser"]
)
def test_all_providers_accepted_with_requirements(provider):
    data: dict = {"provider": provider}
    if provider == "searxng":
        data["base_url"] = "http://127.0.0.1:8888"
    if provider in ("brave", "serpapi"):
        data["api_key_env"] = "MY_SEARCH_KEY"
    cfg = web_config_from_dict(data)
    assert cfg.provider == provider


def test_searxng_requires_base_url():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "searxng"})
    assert str(excinfo.value).startswith("web.base_url:")
    assert "searxng" in str(excinfo.value)


@pytest.mark.parametrize("provider", ["brave", "serpapi"])
def test_brave_serpapi_require_api_key_env(provider):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": provider})
    assert str(excinfo.value).startswith("web.api_key_env:")
    assert provider in str(excinfo.value)


@pytest.mark.parametrize(
    "value",
    ["sk-123456", "my_key_lower", "1KEY", "", "KEY-WITH-DASH", "KEY WITH SPACE"],
)
def test_invalid_api_key_env_name_rejected(value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "brave", "api_key_env": value})
    assert str(excinfo.value).startswith("web.api_key_env:")


def test_api_key_field_rejected_as_unknown():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "brave", "api_key": "sk-secret"})
    text = str(excinfo.value)
    assert text.startswith("web.api_key:")
    assert "sk-secret" not in text


def test_unknown_key_rejected_with_prefix():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"enabled": True, "unknown_option": 1})
    assert str(excinfo.value).startswith("web.unknown_option:")


def test_non_dict_section_rejected():
    for value in ("yes", 1, [], ["a"]):
        with pytest.raises(ConfigError) as excinfo:
            web_config_from_dict(value)
        assert str(excinfo.value).startswith("web:")


def test_enabled_requires_bool():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"enabled": "true"})
    assert str(excinfo.value).startswith("web.enabled:")
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"enabled": 1})
    assert str(excinfo.value).startswith("web.enabled:")
    assert web_config_from_dict({"enabled": True}).enabled is True


def test_provider_unknown_and_wrong_type():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "google"})
    assert str(excinfo.value).startswith("web.provider:")
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": 123})
    assert str(excinfo.value).startswith("web.provider:")


@pytest.mark.parametrize(
    "url",
    ["ftp://example.com", "file:///etc/passwd", "example.com", "http://", "http://user:pass@x.com"],
)
def test_base_url_invalid_rejected(url):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "searxng", "base_url": url})
    assert str(excinfo.value).startswith("web.base_url:")


def test_base_url_non_string_rejected():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "searxng", "base_url": 123})
    assert str(excinfo.value).startswith("web.base_url:")


def test_base_url_optional_for_ddg_if_valid():
    cfg = web_config_from_dict({"provider": "ddg", "base_url": "https://search.example.com"})
    assert cfg.base_url == "https://search.example.com"


@pytest.mark.parametrize(
    "key,value",
    [
        ("timeout_s", 0.5),
        ("timeout_s", 30.5),
        ("timeout_s", True),
        ("timeout_s", "10"),
        ("max_results", 0),
        ("max_results", 11),
        ("max_results", True),
        ("max_results", "5"),
        ("max_fetch_chars", 199),
        ("max_fetch_chars", 20001),
        ("max_fetch_bytes", 1023),
        ("max_fetch_bytes", 10_000_001),
        ("max_calls_per_turn", 0),
        ("max_calls_per_turn", 51),
        ("cache_ttl_s", -1),
        ("cache_ttl_s", 3601),
        ("cache_max_entries", 0),
        ("cache_max_entries", 1001),
    ],
)
def test_ranges_and_types_enforced(key, value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({key: value})
    assert str(excinfo.value).startswith(f"web.{key}:")


def test_boundary_values_accepted():
    cfg = web_config_from_dict(
        {
            "timeout_s": 1,
            "max_results": 1,
            "max_fetch_chars": 200,
            "max_fetch_bytes": 1024,
            "max_calls_per_turn": 1,
            "cache_ttl_s": 0,
            "cache_max_entries": 1,
        }
    )
    assert (cfg.timeout_s, cfg.max_results, cfg.max_fetch_chars) == (1.0, 1, 200)
    cfg = web_config_from_dict(
        {
            "timeout_s": 30,
            "max_results": 10,
            "max_fetch_chars": 20000,
            "max_fetch_bytes": 10_000_000,
            "max_calls_per_turn": 50,
            "cache_ttl_s": 3600,
            "cache_max_entries": 1000,
        }
    )
    assert (cfg.timeout_s, cfg.max_results, cfg.max_fetch_chars) == (30.0, 10, 20000)


def test_none_values_fall_back_to_defaults():
    cfg = web_config_from_dict(
        {
            "enabled": None,
            "provider": None,
            "base_url": None,
            "api_key_env": None,
            "timeout_s": None,
            "max_results": None,
        }
    )
    assert cfg == WebConfig()
