"""Тесты исправлений по ревью G4 (changes) для PROKOP 0.16.0.

Покрываются: NUL-байт в ``out_path`` (``DocumentError`` / код CLI 1 /
JSON-ошибка ``document_create``), BOM в Markdown (парсер, ``build_document``,
CLI, инструмент), маскирование секретов в ошибках ``web``/``doctor``/``main``,
потоковый лимит ответа поиска и общий дедлайн ``fetch_http`` на медленном
стриме. Сеть не используется (``httpx.MockTransport``, собственный транспорт,
фейковый резолвер).
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from typing import Any, Optional

import httpx
import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import main
from prokop.config import Config, ConfigError
from prokop.documents import build as build_mod
from prokop.documents.build import build_document
from prokop.documents.model import DocumentError, Heading
from prokop.documents.parser import number_sections, parse_markdown
from prokop.documents.tool import handle_document_create
from prokop.web import tools as web_tools
from prokop.web.config import WebConfig, web_config_from_dict
from prokop.web.providers import fetch_http, search_http
from prokop.web.safety import WebError

PUBLIC_IP = "93.184.216.34"
CANARY = "sk-live-abcdef1234567890"


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


def make_ctx(tmp_path, config: Optional[Config] = None) -> Context:
    cfg = config if config is not None else Config()
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return Context(
        home=home,
        profile="test",
        env={},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
    )


def fake_resolver(host: str):
    return {"example.com": [PUBLIC_IP]}.get(host, [])


# --- MEDIUM 1: NUL в пути вывода ------------------------------------------


def test_build_document_rejects_nul_out_path(workspace):
    with pytest.raises(DocumentError) as excinfo:
        build_document(
            "# A\n\nB",
            fmt="html",
            title="T",
            out_path="a\x00b.html",
        )
    message = str(excinfo.value)
    assert "NUL" in message
    assert "недопустимый символ" in message
    assert list(workspace.iterdir()) == []


def test_cli_docs_build_nul_path_returns_code_1(tmp_path):
    src = tmp_path / "input.md"
    src.write_text("# A\n\nB\n", encoding="utf-8")
    ctx = make_ctx(tmp_path)
    code = main(
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            "a\x00b.html",
            "--format",
            "html",
        ],
        context=ctx,
    )
    assert code == 1
    stderr = ctx.stderr.getvalue()
    assert "NUL" in stderr
    assert "ошибка исполнения" not in stderr
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".html"] == []


def test_document_create_nul_path_returns_error_json(workspace):
    raw = handle_document_create(
        {
            "markdown": "# A\n\nB",
            "out_path": "a\x00b.html",
            "format": "html",
            "title": "T",
        }
    )
    payload = json.loads(raw)
    assert set(payload) == {"error"}
    assert "NUL" in payload["error"]
    assert "внутренняя ошибка" not in payload["error"]


def test_atomic_write_value_error_is_wrapped_in_document_error(workspace, monkeypatch):
    def failing_replace(source, target):
        raise ValueError("embedded null character in dst")

    monkeypatch.setattr(build_mod.paths, "replace_file", failing_replace)
    with pytest.raises(DocumentError) as excinfo:
        build_document("# A\n\nB", fmt="html", title="T", out_path="out.html")
    assert "не удалось записать документ" in str(excinfo.value)
    assert "ValueError" not in str(excinfo.value)
    assert [path.name for path in workspace.iterdir() if path.name.endswith(".tmp")] == []


# --- MEDIUM 2: BOM в Markdown ----------------------------------------------


def test_parse_markdown_strips_leading_bom():
    doc = parse_markdown("\ufeff# Заголовок\n\nТекст\n")
    assert isinstance(doc.blocks[0], Heading)
    assert doc.blocks[0].level == 1
    assert doc.blocks[0].text == "Заголовок"
    assert doc.blocks[1].text == "Текст"
    assert number_sections(doc)[0].number == "1"
    with pytest.raises(DocumentError):
        parse_markdown("\ufeff")


def test_build_document_bom_sections_and_no_bom_in_output(workspace):
    result = build_document(
        "\ufeff# Заголовок\n\nТекст\n",
        fmt="html",
        title="Документ",
        out_path="bom.html",
    )
    assert result.sections == 1
    html = result.path.read_text(encoding="utf-8")
    assert '<h2 id="sec-1"' in html
    assert "Заголовок" in html
    assert "\ufeff" not in html


def test_cli_docs_build_reads_bom_file(tmp_path):
    src = tmp_path / "bom.md"
    src.write_bytes(b"\xef\xbb\xbf# \xd0\x97\xd0\xb0\xd0\xb3\xd0\xbe\xd0\xbb\xd0\xbe\xd0\xb2\xd0\xbe\xd0\xba\n\n\xd0\xa2\xd0\xb5\xd0\xba\xd1\x81\xd1\x82\n")
    out = tmp_path / "bom.html"
    ctx = make_ctx(tmp_path)
    code = main(
        [
            "docs",
            "build",
            "--input",
            str(src),
            "--out",
            str(out),
            "--format",
            "html",
            "--json",
        ],
        context=ctx,
    )
    assert code == 0, ctx.stderr.getvalue()
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["sections"] >= 1
    html = out.read_text(encoding="utf-8")
    assert '<h2 id="sec-1"' in html
    assert "Заголовок" in html
    assert "\ufeff" not in html


def test_document_create_accepts_bom_markdown(workspace):
    raw = handle_document_create(
        {
            "markdown": "\ufeff# Заголовок\n\nТекст\n",
            "out_path": "bom.html",
            "format": "html",
            "title": "BOM",
        }
    )
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["sections"] == 1


# --- LOW 3: секреты в ошибках конфигурации/doctor/main ---------------------


def test_web_config_api_key_env_error_hides_value():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "brave", "api_key_env": CANARY})
    text = str(excinfo.value)
    assert text.startswith("web.api_key_env:")
    assert CANARY not in text
    assert "sk-live" not in text
    assert "[A-Z_][A-Z0-9_]*" in text

    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "brave", "api_key": CANARY})
    text = str(excinfo.value)
    assert text.startswith("web.api_key:")
    assert CANARY not in text
    assert "sk-live" not in text

    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "brave", "api_key_env": 12345})
    assert "web.api_key_env:" in str(excinfo.value)
    assert "12345" not in str(excinfo.value)


def test_web_config_masks_secret_like_values_in_other_fields():
    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"max_results": CANARY})
    text = str(excinfo.value)
    assert text.startswith("web.max_results:")
    assert CANARY not in text
    assert "***" in text

    with pytest.raises(ConfigError) as excinfo:
        web_config_from_dict({"provider": "searxng", "base_url": CANARY})
    text = str(excinfo.value)
    assert text.startswith("web.base_url:")
    assert CANARY not in text


def test_doctor_web_config_error_hides_secret(tmp_path):
    config = Config()
    config.web = {"provider": "brave", "api_key_env": CANARY}
    ctx = make_ctx(tmp_path, config)
    code = main(["doctor", "--json"], context=ctx)
    assert code == 0
    payload = json.loads(ctx.stdout.getvalue())
    checks = {item["check"]: item for item in payload["checks"]}
    web = checks["веб"]
    assert web["ok"] is False
    assert "web.api_key_env" in web["detail"]
    assert CANARY not in ctx.stdout.getvalue()
    assert "sk-live" not in ctx.stdout.getvalue()


def test_main_config_error_output_masks_secret(tmp_path, monkeypatch):
    def raising_doctor(ctx, *, live=False):
        raise ConfigError(f"секретная настройка {CANARY}")

    monkeypatch.setattr(commands, "doctor", raising_doctor)
    ctx = make_ctx(tmp_path)
    code = main(["doctor"], context=ctx)
    assert code == 1
    stderr = ctx.stderr.getvalue()
    assert "ошибка конфигурации" in stderr
    assert CANARY not in stderr
    assert "sk-live" not in stderr
    assert "***" in stderr


# --- Риск 1: лимит ответа поиска ------------------------------------------


def test_search_response_size_limit_returns_error_without_body():
    big = b"<html><body>" + b"x" * 5000 + b"</body></html>"
    recorder: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        return httpx.Response(
            200, content=big, headers={"content-type": "text/html"}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = WebConfig(enabled=True, provider="ddg", max_fetch_bytes=1024)
    with pytest.raises(WebError) as excinfo:
        asyncio.run(search_http("query", config=config, client=client))
    message = str(excinfo.value)
    assert "превышает лимит 1024 байт" in message
    assert "xxxx" not in message
    assert "query" not in message
    assert len(recorder) == 1

    web_tools.configure_web_tools(config=config, client=client)
    try:
        payload = json.loads(asyncio.run(web_tools.handle_web_search("query")))
        assert set(payload) == {"error"}
        assert "превышает лимит" in payload["error"]
        assert "xxxx" not in payload["error"]
    finally:
        web_tools.reset_web_tools()


# --- Риск 2: общий дедлайн fetch_http -------------------------------------


class SlowStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"<html><body><p>start"
        await asyncio.sleep(5.0)
        yield b"</p></body></html>"

    async def aclose(self) -> None:
        return None


class SlowTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200,
            stream=SlowStream(),
            headers={"content-type": "text/html; charset=utf-8"},
        )


def test_fetch_total_deadline_cancels_slow_stream():
    transport = SlowTransport()
    client = httpx.AsyncClient(transport=transport)
    config = WebConfig(enabled=True, timeout_s=0.05)
    started = time.monotonic()
    with pytest.raises(WebError) as excinfo:
        asyncio.run(
            fetch_http(
                "https://example.com/slow",
                config=config,
                client=client,
                resolver=fake_resolver,
            )
        )
    elapsed = time.monotonic() - started
    assert str(excinfo.value) == "таймаут чтения (0.05с)"
    assert elapsed < 1.5
    assert len(transport.requests) == 1
