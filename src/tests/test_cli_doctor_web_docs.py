"""Тесты ``doctor``: чеки ``веб`` и ``документы`` (без сети).

Проверяются: выключенный веб → ``OK веб: выключен (web.enabled: false)``;
ошибка секции ``web`` → предупреждение ``ok=False``; включённый веб показывает
провайдера и лимиты; ``brave``/``serpapi`` без переменной окружения ключа →
``ok=False`` с именем переменной; чек ``документы`` сообщает шаблоны,
библиотеки и шрифт; отсутствие библиотек/шрифта → ``ok=False`` с подсказками
``prokop[docs]``/``documents.font_path``; ``documents.font_path`` из
конфигурации используется. Сеть не используется.
"""

from __future__ import annotations

import io
import json
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import main
from prokop.config import Config


def make_ctx(
    tmp_path: Any,
    config: Optional[Config] = None,
    *,
    env: Optional[dict[str, str]] = None,
) -> Context:
    cfg = config if config is not None else Config()
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
    )


def run_doctor(ctx: Context) -> tuple[int, str, dict[str, Any]]:
    code = main(["doctor", "--json"], context=ctx)
    payload = json.loads(ctx.stdout.getvalue())
    checks = {item["check"]: item for item in payload["checks"]}
    ctx.stdout = io.StringIO()
    ctx.stderr = io.StringIO()
    text_code = main(["doctor"], context=ctx)
    assert text_code == code
    return code, ctx.stdout.getvalue(), checks


def _check(checks: dict[str, Any], name: str) -> dict[str, Any]:
    assert name in checks, f"нет чека {name!r}: {sorted(checks)}"
    return checks[name]


def test_doctor_default_web_disabled_and_documents_ok(tmp_path):
    code, text, checks = run_doctor(make_ctx(tmp_path))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"] == "выключен (web.enabled: false)"
    assert "OK веб: выключен (web.enabled: false)" in text

    docs = _check(checks, "документы")
    assert docs["ok"] is True
    assert "шаблоны: report, spec, guide" in docs["detail"]
    assert "reportlab" in docs["detail"]
    assert "python-docx" in docs["detail"]
    assert "шрифт:" in docs["detail"]
    assert "OK документы:" in text


def test_doctor_web_invalid_section_reports_warning(tmp_path):
    config = Config()
    config.web = "not-a-dict"
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "секция web некорректна" in web["detail"]
    assert "-- веб: предупреждение: секция web некорректна" in text

    config = Config()
    config.web = {"provider": "brave"}  # нет api_key_env
    _, _, checks = run_doctor(make_ctx(tmp_path, config))
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "web.api_key_env" in web["detail"]


def test_doctor_web_enabled_shows_provider_and_limits(tmp_path):
    config = Config()
    config.web = {
        "enabled": True,
        "provider": "ddg",
        "max_results": 7,
        "timeout_s": 5.5,
    }
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"].startswith("включён: провайдер ddg")
    assert "результатов 7" in web["detail"]
    assert "timeout 5.5с" in web["detail"]
    assert "OK веб: включён: провайдер ddg" in text


def test_doctor_web_brave_requires_env_key(tmp_path):
    config = Config()
    config.web = {
        "enabled": True,
        "provider": "brave",
        "api_key_env": "BRAVE_SEARCH_KEY_X",
    }
    code, text, checks = run_doctor(make_ctx(tmp_path, config, env={}))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "BRAVE_SEARCH_KEY_X" in web["detail"]
    assert "не задана" in web["detail"]
    assert "-- веб: предупреждение: провайдер brave требует переменную окружения BRAVE_SEARCH_KEY_X" in text

    _, text2, checks2 = run_doctor(
        make_ctx(tmp_path, config, env={"BRAVE_SEARCH_KEY_X": "secret-value"})
    )
    web2 = _check(checks2, "веб")
    assert web2["ok"] is True
    assert "включён: провайдер brave" in web2["detail"]
    assert "secret-value" not in text2


def test_doctor_web_serpapi_requires_env_key(tmp_path):
    config = Config()
    config.web = {
        "enabled": True,
        "provider": "serpapi",
        "api_key_env": "SERPAPI_KEY_X",
    }
    _, _, checks = run_doctor(make_ctx(tmp_path, config, env={}))
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "SERPAPI_KEY_X" in web["detail"]


def test_doctor_web_searxng_requires_base_url(tmp_path):
    config = Config()
    config.web = {"enabled": True, "provider": "searxng"}
    _, _, checks = run_doctor(make_ctx(tmp_path, config))
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "web.base_url" in web["detail"]


def test_doctor_documents_missing_libs_warns_with_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(
        commands,
        "_find_spec_available",
        lambda name: name not in ("reportlab", "docx"),
    )
    code, text, checks = run_doctor(make_ctx(tmp_path))
    assert code == 0
    docs = _check(checks, "документы")
    assert docs["ok"] is False
    assert "reportlab" in docs["detail"]
    assert "python-docx" in docs["detail"]
    assert "prokop[docs]" in docs["detail"]
    assert "-- документы: предупреждение" in text


def test_doctor_documents_missing_font_warns_with_hint(tmp_path, monkeypatch):
    from prokop.documents import fonts as fonts_mod

    monkeypatch.setattr(fonts_mod, "FONT_CANDIDATES", ())
    monkeypatch.setattr(fonts_mod, "_configured_font_path", lambda: None)
    code, text, checks = run_doctor(make_ctx(tmp_path))
    assert code == 0
    docs = _check(checks, "документы")
    assert docs["ok"] is False
    assert "не найден TTF-шрифт с кириллицей" in docs["detail"]
    assert "documents.font_path" in docs["detail"]
    assert "-- документы: предупреждение" in text


def test_doctor_documents_uses_configured_font_path(tmp_path, monkeypatch):
    from prokop.documents import fonts as fonts_mod

    fake_font = tmp_path / "custom.ttf"
    fake_font.write_bytes(b"fake")
    monkeypatch.setattr(fonts_mod, "FONT_CANDIDATES", ())
    config = Config()
    config.documents = {"font_path": str(fake_font)}
    _, _, checks = run_doctor(make_ctx(tmp_path, config))
    docs = _check(checks, "документы")
    assert docs["ok"] is True
    assert str(fake_font) in docs["detail"]


def test_doctor_does_not_touch_network(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):  # pragma: no cover - не должен вызываться
        raise AssertionError("doctor не должен обращаться к сети")

    monkeypatch.setattr("socket.getaddrinfo", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    config = Config()
    config.web = {"enabled": True, "provider": "ddg"}
    code, _, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    assert _check(checks, "веб")["ok"] is True
    assert _check(checks, "документы")["ok"] is True


# --- doctor: браузерный провайдер и JS-рендер (0.17.0) ------------------------

_DOCS_LIBS = {"reportlab", "docx"}


def _spy_find_spec(monkeypatch, available: set[str]):
    """Подменить ``_find_spec_available`` (без импорта пакетов и браузера)."""
    seen: list[str] = []

    def fake(name: str) -> bool:
        seen.append(name)
        return name in available

    monkeypatch.setattr(commands, "_find_spec_available", fake)
    return seen


def test_doctor_web_browser_provider_with_playwright(tmp_path, monkeypatch):
    seen = _spy_find_spec(monkeypatch, _DOCS_LIBS | {"playwright"})
    config = Config()
    config.web = {"enabled": True, "provider": "browser"}
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"].startswith("включён: провайдер browser")
    assert web["detail"].endswith("; браузер: playwright")
    assert "JS-рендер" not in web["detail"]
    assert "OK веб: включён: провайдер browser" in text
    assert "playwright" in seen


def test_doctor_web_browser_provider_without_playwright_warns(tmp_path, monkeypatch):
    seen = _spy_find_spec(monkeypatch, _DOCS_LIBS)
    config = Config()
    config.web = {"enabled": True, "provider": "browser"}
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is False
    detail = web["detail"]
    assert detail.startswith("предупреждение:")
    assert "playwright" in detail
    assert "pip install 'prokop[browser]'" in detail
    assert "playwright install chromium" in detail
    assert "включён: провайдер browser" in detail
    assert "-- веб: предупреждение:" in text
    assert "playwright" in seen


def test_doctor_web_fetch_render_fallback_with_playwright(tmp_path, monkeypatch):
    _spy_find_spec(monkeypatch, _DOCS_LIBS | {"playwright"})
    config = Config()
    config.web = {"enabled": True, "provider": "ddg", "fetch_render": "fallback"}
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"].startswith("включён: провайдер ddg")
    assert web["detail"].endswith("; браузер: playwright; JS-рендер: fallback")
    assert "OK веб: включён: провайдер ddg" in text


def test_doctor_web_fetch_render_always_and_browser_provider(tmp_path, monkeypatch):
    _spy_find_spec(monkeypatch, _DOCS_LIBS | {"playwright"})
    config = Config()
    config.web = {
        "enabled": True,
        "provider": "browser",
        "fetch_render": "always",
    }
    _, _, checks = run_doctor(make_ctx(tmp_path, config))
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert "; браузер: playwright; JS-рендер: always" in web["detail"]


def test_doctor_web_fetch_render_without_playwright_warns(tmp_path, monkeypatch):
    _spy_find_spec(monkeypatch, _DOCS_LIBS)
    config = Config()
    config.web = {"enabled": True, "provider": "ddg", "fetch_render": "always"}
    _, text, checks = run_doctor(make_ctx(tmp_path, config))
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "playwright" in web["detail"]
    assert "pip install 'prokop[browser]'" in web["detail"]
    assert "playwright install chromium" in web["detail"]
    assert "-- веб: предупреждение:" in text


def test_doctor_web_without_browser_does_not_check_playwright(tmp_path, monkeypatch):
    seen = _spy_find_spec(monkeypatch, _DOCS_LIBS)
    config = Config()
    config.web = {"enabled": True, "provider": "ddg"}
    code, text, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"] == (
        "включён: провайдер ddg; лимиты: timeout 10с, результатов 5, "
        "чтение 4000 симв. / 2000000 Б, вызовов на ход 8, кэш 300с / 128"
    )
    assert "playwright" not in seen
    assert "playwright" not in web["detail"] and "JS-рендер" not in web["detail"]
    assert "OK веб: включён: провайдер ddg; лимиты:" in text


def test_doctor_web_disabled_with_browser_settings_stays_ok(tmp_path, monkeypatch):
    seen = _spy_find_spec(monkeypatch, _DOCS_LIBS)
    config = Config()
    config.web = {
        "enabled": False,
        "provider": "browser",
        "fetch_render": "always",
    }
    code, _, checks = run_doctor(make_ctx(tmp_path, config))
    assert code == 0
    web = _check(checks, "веб")
    assert web["ok"] is True
    assert web["detail"] == "выключен (web.enabled: false)"
    assert "playwright" not in seen


def test_doctor_web_browser_invalid_section_warns(tmp_path, monkeypatch):
    seen = _spy_find_spec(monkeypatch, _DOCS_LIBS | {"playwright"})
    config = Config()
    config.web = {
        "enabled": True,
        "provider": "browser",
        "browser": {"engine": "google"},
    }
    _, text, checks = run_doctor(make_ctx(tmp_path, config))
    web = _check(checks, "веб")
    assert web["ok"] is False
    assert "секция web некорректна" in web["detail"]
    assert "web.browser.engine" in web["detail"]
    assert "-- веб: предупреждение: секция web некорректна" in text
    assert "playwright" not in seen
