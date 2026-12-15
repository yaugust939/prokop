"""Тесты единой сборки документов ``build_document``.

Проверяются: HTML/PDF/DOCX через одну точку, валидация формата/языка/
шаблона/расширения, путь внутри workspace и запрет выхода, политика путей
для CLI (restrict_to_workspace=False), дата по умолчанию, атомарная запись
и отсутствие ``.tmp``, перезапись, перехват ошибок в ``DocumentError``.
Сеть не используется.
"""

from __future__ import annotations

import datetime
import io

import pytest

from prokop.documents import build as build_mod
from prokop.documents.build import build_document
from prokop.documents.model import DocumentError
from prokop.security.policy import Decision, PolicyDecision


def _md(sections: int = 10) -> str:
    return "\n\n".join(
        f"## Раздел {index}\n\nТекст раздела {index} с кириллицей." for index in range(1, sections + 1)
    )


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


def _no_tmp(directory):
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


def test_build_html_relative_path_in_workspace(workspace):
    result = build_document(
        _md(10),
        fmt="html",
        template="report",
        title="Отчёт",
        author="Автор",
        date="2026-12-15",
        version="1.0",
        out_path="docs/report.html",
    )
    target = (workspace / "docs" / "report.html").resolve()
    assert result.path == target
    assert target.is_file()
    assert result.format == "html"
    assert result.template == "report"
    assert result.sections == 10
    assert result.pages is None
    content = target.read_bytes()
    assert result.bytes == len(content)
    html = content.decode("utf-8")
    assert html.startswith("<!DOCTYPE html>")
    assert "Отчёт" in html and "Автор" in html and "1. Раздел 1" in html
    assert "10. Раздел 10" in html
    assert _no_tmp(target.parent) == []


def test_build_html_default_date_is_today(workspace):
    result = build_document(
        "# Раздел\n\nТекст.",
        fmt="html",
        title="Отчёт",
        out_path="today.html",
    )
    html = result.path.read_text(encoding="utf-8")
    assert datetime.date.today().isoformat() in html


def test_build_pdf_via_build_document_and_overwrite(workspace):
    result = build_document(
        _md(10),
        fmt="pdf",
        template="spec",
        title="Техническое задание",
        author="Иван",
        date="2026-12-15",
        version="2.0",
        out_path="out/spec.pdf",
    )
    target = (workspace / "out" / "spec.pdf").resolve()
    assert result.path == target
    assert result.format == "pdf"
    assert result.template == "spec"
    assert result.sections == 10
    assert result.pages is not None and result.pages >= 2
    data = target.read_bytes()
    assert data.startswith(b"%PDF-")
    assert result.bytes == len(data)
    assert b"/FontFile2" in data
    assert _no_tmp(target.parent) == []

    second = build_document(
        "# Другой раздел\n\nНовый текст.",
        fmt="pdf",
        title="Второй документ",
        out_path="out/spec.pdf",
    )
    assert second.path == target
    assert second.sections == 1
    assert second.pages >= 1
    assert target.read_bytes().startswith(b"%PDF-")
    assert _no_tmp(target.parent) == []


def test_build_docx_via_build_document(workspace):
    docx = pytest.importorskip("docx")
    result = build_document(
        _md(3),
        fmt="docx",
        template="guide",
        title="Инструкция",
        author="Автор",
        out_path="nested/guide.docx",
    )
    target = (workspace / "nested" / "guide.docx").resolve()
    assert result.path == target
    assert result.format == "docx"
    assert result.template == "guide"
    assert result.sections == 3
    assert result.pages is None
    data = target.read_bytes()
    assert data[:2] == b"PK"
    assert result.bytes == len(data)
    document = docx.Document(io.BytesIO(data))
    assert document.core_properties.title == "Инструкция"
    assert any("1. Раздел 1" in p.text for p in document.paragraphs)
    assert _no_tmp(target.parent) == []


def test_build_rejects_path_outside_workspace(workspace, tmp_path):
    with pytest.raises(DocumentError) as excinfo:
        build_document(
            "# Раздел\n\nТекст.",
            fmt="html",
            title="Отчёт",
            out_path="../escape.html",
        )
    assert "вне рабочего пространства" in str(excinfo.value)
    assert not (workspace.parent / "escape.html").exists()

    outside = tmp_path / "outside.html"
    with pytest.raises(DocumentError):
        build_document(
            "# Раздел\n\nТекст.",
            fmt="html",
            title="Отчёт",
            out_path=str(outside),
        )
    assert not outside.exists()


def test_build_rejects_extension_and_argument_errors(workspace):
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", title="T", out_path="a.pdf")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="pdf", title="T", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="docx", title="T", out_path="a.pdf")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", title="T", out_path="noext")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="txt", title="T", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", template="unknown", title="T", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", title="T", lang="de", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("   \n", fmt="html", title="T", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", title="   ", out_path="a.html")
    with pytest.raises(DocumentError):
        build_document("# R\n\nx", fmt="html", title="T", out_path="")
    # Ничего не записано при ошибках валидации.
    assert list(workspace.iterdir()) == []


def test_build_directory_as_out_path_raises(workspace):
    directory = workspace / "folder.html"
    directory.mkdir()
    with pytest.raises(DocumentError) as excinfo:
        build_document("# R\n\nx", fmt="html", title="T", out_path="folder.html")
    assert "каталог" in str(excinfo.value)


def test_build_restrict_to_workspace_false_allows_outside(workspace, tmp_path):
    outside = tmp_path / "outside" / "doc.html"
    result = build_document(
        "# Раздел\n\nТекст.",
        fmt="html",
        title="Отчёт",
        out_path=str(outside),
        restrict_to_workspace=False,
    )
    assert result.path == outside.resolve()
    assert outside.is_file()


def test_build_restrict_to_workspace_false_respects_policy_deny(workspace, tmp_path, monkeypatch):
    class DenyPolicy:
        def check_path(self, path, *, mode="write"):
            return PolicyDecision(
                Decision.DENY, "path", str(path), "запрещено политикой профиля (write)"
            )

    monkeypatch.setattr(build_mod, "get_policy", lambda: DenyPolicy())
    target = tmp_path / "denied.html"
    with pytest.raises(DocumentError) as excinfo:
        build_document(
            "# Раздел\n\nТекст.",
            fmt="html",
            title="Отчёт",
            out_path=str(target),
            restrict_to_workspace=False,
        )
    assert "политикой" in str(excinfo.value)
    assert not target.exists()


def test_build_policy_deny_applies_in_default_mode(workspace, monkeypatch):
    calls = []

    class RecordingPolicy:
        def check_path(self, path, *, mode="write"):
            calls.append((path, mode))
            return PolicyDecision(Decision.ALLOW, "path", str(path), "разрешено")

    monkeypatch.setattr(build_mod, "get_policy", lambda: RecordingPolicy())
    build_document(
        "# Раздел\n\nТекст.",
        fmt="html",
        title="Отчёт",
        out_path="ok.html",
    )
    assert len(calls) == 1
    assert calls[0][1] == "write"


def test_build_atomic_write_cleans_tmp_on_replace_failure(workspace, monkeypatch):
    def failing_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(build_mod.paths, "replace_file", failing_replace)
    target = workspace / "failed.html"
    with pytest.raises(DocumentError) as excinfo:
        build_document("# R\n\nx", fmt="html", title="T", out_path="failed.html")
    assert "не удалось записать документ" in str(excinfo.value)
    assert not target.exists()
    assert _no_tmp(workspace) == []


def test_build_pdf_invalid_font_path_gives_document_error_without_file(workspace):
    with pytest.raises(DocumentError):
        build_document(
            "# R\n\nx",
            fmt="pdf",
            title="T",
            out_path="nofont.pdf",
            font_path="C:/missing/font.ttf",
        )
    assert not (workspace / "nofont.pdf").exists()
    assert _no_tmp(workspace) == []


def test_build_does_not_leave_temp_files_on_success(workspace):
    result = build_document(
        "# R\n\nx", fmt="html", title="T", out_path="clean/a.html"
    )
    entries = [p.name for p in result.path.parent.iterdir()]
    assert entries == ["a.html"]
