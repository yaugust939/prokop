"""Тесты конфигурации браузерного провайдера (``web.browser``/``web.fetch_render``).

Проверяются: умолчания (``BrowserConfig()``, ``fetch_render="off"``,
``provider="browser"`` без ``base_url``/``api_key_env``), строгий разбор
вложенной секции ``browser`` (engine/search_url/headless/timeout_s),
режимы ``fetch_render``, префиксы ошибок ``web.browser.<key>:`` и
``web.fetch_render:``, неизменность прежних текстов ``web.<key>:``.
Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import ConfigError
from prokop.web.config import (
    BROWSER_ENGINES,
    BROWSER_KEYS,
    FETCH_RENDER_MODES,
    PROVIDERS,
    WEB_KEYS,
    BrowserConfig,
    WebConfig,
    web_config_from_dict,
)


def test_defaults_include_browser_config_and_fetch_render_off():
    for data in (None, {}, {"browser": None, "fetch_render": None}):
        cfg = web_config_from_dict(data)
        assert cfg == WebConfig()
        assert cfg.browser == BrowserConfig()
        assert cfg.browser.engine == "bing"
        assert cfg.browser.search_url is None
        assert cfg.browser.headless is True
        assert cfg.browser.timeout_s == 20.0
        assert cfg.fetch_render == "off"


def test_constants_exposed():
    assert set(PROVIDERS) == {"ddg", "searxng", "mojeek", "brave", "serpapi", "browser"}
    assert BROWSER_ENGINES == ("bing",)
    assert FETCH_RENDER_MODES == ("off", "fallback", "always")
    assert {"browser", "fetch_render"} <= set(WEB_KEYS)
    assert set(BROWSER_KEYS) == {"engine", "search_url", "headless", "timeout_s"}


def test_full_valid_browser_config_parsed():
    cfg = web_config_from_dict(
        {
            "enabled": True,
            "provider": "browser",
            "browser": {
                "engine": "bing",
                "search_url": "https://search.example.org/find?q={query}&lang=ru",
                "headless": False,
                "timeout_s": 45.5,
            },
            "fetch_render": "fallback",
        }
    )
    assert cfg.provider == "browser"
    assert cfg.base_url is None
    assert cfg.api_key_env is None
    assert cfg.browser == BrowserConfig(
        engine="bing",
        search_url="https://search.example.org/find?q={query}&lang=ru",
        headless=False,
        timeout_s=45.5,
    )
    assert cfg.fetch_render == "fallback"


def test_provider_browser_requires_no_base_url_or_key():
    cfg = web_config_from_dict({"enabled": True, "provider": "browser"})
    assert cfg.provider == "browser"
    assert cfg.base_url is None
    assert cfg.api_key_env is None


def test_browser_engine_accepts_case_and_spaces():
    cfg = web_config_from_dict({"browser": {"engine": " Bing "}})
    assert cfg.browser.engine == "bing"


@pytest.mark.parametrize("value", ["google", "duckduckgo", "", 1, ["bing"]])
def test_browser_engine_invalid_rejected(value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"engine": value}})
    assert str(excinfo.value).startswith("web.browser.engine:")


@pytest.mark.parametrize("value", ["yes", 1, [], ["browser"]])
def test_browser_non_dict_rejected(value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": value})
    assert str(excinfo.value).startswith("web.browser:")


def test_browser_unknown_key_rejected_with_prefix():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"unknown_option": 1}})
    text = str(excinfo.value)
    assert text.startswith("web.browser.unknown_option:")
    assert "неизвестный ключ" in text


@pytest.mark.parametrize(
    "value",
    [
        123,
        "",
        "   ",
        None,  # допустимо: null → Bing по умолчанию (проверяется отдельно)
    ],
)
def test_search_url_types_and_null(value):
    if value is None:
        assert web_config_from_dict({"browser": {"search_url": None}}).browser.search_url is None
        return
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"search_url": value}})
    assert str(excinfo.value).startswith("web.browser.search_url:")


@pytest.mark.parametrize(
    "url",
    [
        "ftp://bing.com/search?q={query}",
        "file:///etc/passwd?q={query}",
        "javascript:alert('{query}')",
        "bing.com/search?q={query}",
        "https:///search?q={query}",
        "https://user:pass@bing.com/search?q={query}",
        "https://bing.com:99999/search?q={query}",
        "https://bing.com:0/search?q={query}",
        "https://bing.com/search",
        "https://bing.com/search?q=test",
        "https://bing.com/search?q={query}&p={query}",
        "https://bing.com/search?q={query}{",
        "https://bing.com/search?q={query}}",
        "https://bing.com/search?q={other}",
        "https://bing.com/search?q={query}-{",
    ],
)
def test_search_url_invalid_rejected(url):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"search_url": url}})
    assert str(excinfo.value).startswith("web.browser.search_url:")


def test_search_url_http_and_https_accepted():
    for url in (
        "http://localhost:8080/search?q={query}",
        "https://www.bing.com/search?q={query}",
        "https://www.bing.com/search?q={query}&form=QBLH",
    ):
        assert web_config_from_dict({"browser": {"search_url": url}}).browser.search_url == url


@pytest.mark.parametrize("value", ["true", "false", 1, 0, []])
def test_headless_requires_bool(value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"headless": value}})
    assert str(excinfo.value).startswith("web.browser.headless:")


def test_headless_true_false_and_default():
    assert web_config_from_dict({"browser": {}}).browser.headless is True
    assert web_config_from_dict({"browser": {"headless": False}}).browser.headless is False
    assert web_config_from_dict({"browser": {"headless": True}}).browser.headless is True


@pytest.mark.parametrize(
    "value",
    [0.5, 60.5, 0, 61, -1, True, "20", float("nan"), float("inf"), float("-inf")],
)
def test_browser_timeout_range_and_type(value):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"browser": {"timeout_s": value}})
    assert str(excinfo.value).startswith("web.browser.timeout_s:")


def test_browser_timeout_boundaries_and_default():
    assert web_config_from_dict({"browser": {"timeout_s": 1}}).browser.timeout_s == 1.0
    assert web_config_from_dict({"browser": {"timeout_s": 60}}).browser.timeout_s == 60.0
    assert web_config_from_dict({"browser": {"timeout_s": 20}}).browser.timeout_s == 20.0


@pytest.mark.parametrize("mode", ["off", "fallback", "always"])
def test_fetch_render_modes_accepted(mode):
    assert web_config_from_dict({"fetch_render": mode}).fetch_render == mode


@pytest.mark.parametrize("mode", ["on", "true", "", "never", 1, True, ["off"]])
def test_fetch_render_invalid_rejected(mode):
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"fetch_render": mode})
    assert str(excinfo.value).startswith("web.fetch_render:")


def test_legacy_error_texts_unchanged():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"timeout_s": 0.5})
    assert (
        str(excinfo.value)
        == "web.timeout_s: значение должно быть в диапазоне 1..30, получено 0.5"
    )
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"enabled": "true"})
    assert str(excinfo.value).startswith("web.enabled:")
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"api_key": "sk-secret"})
    text = str(excinfo.value)
    assert text.startswith("web.api_key:") and "sk-secret" not in text
