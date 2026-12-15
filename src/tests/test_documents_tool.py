"""Тесты инструмента ``document_create`` (набор ``documents``).

Проверяются: схема и регистрация (идемпотентно, в свежий реестр),
вызов через диспетчер и позиционным словарём, JSON-контракт
``{"ok": true, "path", "format", "template", "sections", "pages", "bytes"}``,
создание html/pdf/docx в ``PROKOP_WORKSPACE``, запрет выхода из workspace,
ошибки аргументов/формата/расширения как ``{"error": ...}`` без исключений,
чтение ``documents.font_path`` из профиля, отсутствие тяжёлых импортов
(reportlab/docx) на верхнем уровне модуля. Сеть не используется.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from prokop.documents import tool as documents_tool
from prokop.documents.tool import (
    DOCUMENT_CREATE_SCHEMA,
    TOOL_NAME,
    TOOLSET,
    handle_document_create,
)
from prokop.tools.dispatcher import handle_function_call
from prokop.tools.registry import ToolRegistry, get_registry, reset_registry

MD_10 = "\n\n".join(
    f"## Раздел {index}\n\nТекст раздела {index} с кириллицей." for index in range(1, 11)
)


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


def _payload(raw: str) -> dict:
    assert isinstance(raw, str)
    data = json.loads(raw)
    assert isinstance(data, dict)
    return data


def test_schema_and_registration_idempotent():
    assert TOOLSET == "documents"
    assert TOOL_NAME == "document_create"
    params = DOCUMENT_CREATE_SCHEMA["parameters"]
    assert params["required"] == ["markdown", "out_path", "format", "title"]
    props = params["properties"]
    assert props["markdown"]["type"] == "string"
    assert props["out_path"]["type"] == "string"
    assert props["format"]["enum"] == ["html", "pdf", "docx"]
    assert props["template"]["enum"] == ["report", "spec", "guide"]
    assert props["template"]["default"] == "report"
    assert props["title"]["minLength"] == 1 and props["title"]["maxLength"] == 200
    assert props["lang"]["enum"] == ["ru", "en"]
    assert props["lang"]["default"] == "ru"
    for key in ("author", "date", "version"):
        assert props[key]["type"] == "string"
        assert props[key]["default"] == ""

    fresh = ToolRegistry()
    documents_tool.register_tools(fresh)
    documents_tool.register_tools(fresh)
    tool = fresh.get(TOOL_NAME)
    assert tool is not None
    assert tool.toolset == "documents"
    assert fresh.names() == [TOOL_NAME]
    # После пересоздания глобального реестра явная регистрация возвращает инструмент.
    reset_registry()
    documents_tool.register_tools()
    assert get_registry().get(TOOL_NAME) is not None


def test_document_create_html_via_dispatcher(workspace):
    fresh = ToolRegistry()
    documents_tool.register_tools(fresh)
    raw = asyncio.run(
        handle_function_call(
            TOOL_NAME,
            {
                "markdown": MD_10,
                "out_path": "out/report.html",
                "format": "html",
                "template": "report",
                "title": "Итоговый отчёт",
                "author": "Иван Иванов",
                "date": "2026-12-15",
                "version": "1.0",
                "lang": "ru",
            },
            registry=fresh,
        )
    )
    payload = _payload(raw)
    target = (workspace / "out" / "report.html").resolve()
    assert payload["ok"] is True
    assert payload["path"] == str(target)
    assert payload["format"] == "html"
    assert payload["template"] == "report"
    assert payload["sections"] == 10
    assert payload["pages"] is None
    assert payload["bytes"] == target.stat().st_size
    content = target.read_text(encoding="utf-8")
    assert content.startswith("<!DOCTYPE html>")
    assert "Итоговый отчёт" in content
    assert "10. Раздел 10" in content


def test_document_create_pdf_and_docx_and_dict_argument(workspace):
    pdf_path = workspace / "docs" / "spec.pdf"
    payload = _payload(
        handle_document_create(
            {
                "markdown": MD_10,
                "out_path": "docs/spec.pdf",
                "format": "pdf",
                "template": "spec",
                "title": "Техническое задание",
                "author": "Автор",
                "date": "2026-12-15",
                "version": "2.0",
                "lang": "ru",
            }
        )
    )
    assert payload["ok"] is True
    assert payload["path"] == str(pdf_path.resolve())
    assert payload["format"] == "pdf"
    assert payload["template"] == "spec"
    assert payload["sections"] == 10
    assert isinstance(payload["pages"], int) and payload["pages"] >= 1
    data = pdf_path.read_bytes()
    assert data.startswith(b"%PDF-")
    assert payload["bytes"] == len(data)

    docx_path = workspace / "guide.docx"
    payload = _payload(
        handle_document_create(
            markdown=MD_10,
            out_path="guide.docx",
            format="docx",
            template="guide",
            title="Инструкция",
            lang="en",
        )
    )
    assert payload["ok"] is True
    assert payload["path"] == str(docx_path.resolve())
    assert payload["format"] == "docx"
    assert payload["pages"] is None
    data = docx_path.read_bytes()
    assert data[:2] == b"PK"
    assert payload["bytes"] == len(data)


def test_document_create_outside_workspace_returns_error(workspace, tmp_path):
    raw = handle_document_create(
        {
            "markdown": "# R\n\nx",
            "out_path": "../escape.html",
            "format": "html",
            "title": "T",
        }
    )
    payload = _payload(raw)
    assert set(payload) == {"error"}
    assert "вне рабочего пространства" in payload["error"]
    assert not (workspace.parent / "escape.html").exists()

    outside = tmp_path / "outside.html"
    payload = _payload(
        handle_document_create(
            {
                "markdown": "# R\n\nx",
                "out_path": str(outside),
                "format": "html",
                "title": "T",
            }
        )
    )
    assert "вне рабочего пространства" in payload["error"]
    assert not outside.exists()


@pytest.mark.parametrize(
    "args,needle",
    [
        ({"markdown": "", "out_path": "a.html", "format": "html", "title": "T"}, "markdown"),
        ({"markdown": "x", "out_path": "", "format": "html", "title": "T"}, "out_path"),
        ({"markdown": "x", "out_path": "a.html", "format": "txt", "title": "T"}, "format"),
        ({"markdown": "x", "out_path": "a.html", "format": "html", "title": "T", "template": "nope"}, "template"),
        ({"markdown": "x", "out_path": "a.html", "format": "html", "title": ""}, "title"),
        ({"markdown": "x", "out_path": "a.html", "format": "html", "title": "x" * 201}, "title"),
        ({"markdown": "x", "out_path": "a.html", "format": "html", "title": "T", "lang": "de"}, "lang"),
        ({"markdown": "x", "out_path": "a.pdf", "format": "html", "title": "T"}, "расширение"),
        ({"markdown": "| A | B |\n|---|\n", "out_path": "a.html", "format": "html", "title": "T"}, "таблица"),
    ],
)
def test_document_create_validation_errors_json(workspace, args, needle):
    payload = _payload(handle_document_create(args))
    assert set(payload) == {"error"}
    assert needle.lower() in payload["error"].lower()
    assert list(workspace.iterdir()) == []


def test_document_create_empty_payload_and_unknown_arguments(workspace):
    assert "error" in _payload(handle_document_create(None))
    assert "error" in _payload(handle_document_create("not-a-dict"))  # type: ignore[arg-type]
    assert "error" in _payload(handle_document_create({}))


def test_document_create_unexpected_exception_returns_error_json(workspace, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(documents_tool, "build_document", boom)
    payload = _payload(
        handle_document_create(
            {
                "markdown": "# R\n\nx",
                "out_path": "a.html",
                "format": "html",
                "title": "T",
            }
        )
    )
    assert "ошибка" in payload["error"].lower() or "ошибка" in payload["error"].lower()
    assert "unexpected" not in payload["error"]


def test_document_create_uses_documents_font_path_from_profile(workspace, home):
    from prokop.config import config_path
    from prokop.home import home_dir

    config_dir = home_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path(config_dir).write_text(
        "documents:\n  font_path: C:/definitely/missing/font.ttf\n",
        encoding="utf-8",
    )
    payload = _payload(
        handle_document_create(
            {
                "markdown": "# R\n\nx",
                "out_path": "font.pdf",
                "format": "pdf",
                "title": "T",
            }
        )
    )
    assert "не найден TTF-шрифт" in payload["error"]
    assert not (workspace / "font.pdf").exists()


def test_documents_tool_does_not_import_heavy_libs_at_top_level():
    src = Path(__file__).resolve().parents[1]
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "import prokop.documents.tool\n"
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
