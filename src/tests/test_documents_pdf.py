"""Тесты PDF-экспорта документов (ReportLab, extra ``docs``).

Проверяются: сигнатура ``%PDF-`` и встраивание TTF (``/FontFile2``),
≥2 страницы, извлечение кириллицы и оглавления/колонтитула через pypdf,
время сборки 10 разделов ≤ 5 с, понятные ошибки без reportlab и без шрифта,
порядок поиска шрифтов и ``documents.font_path``. Сеть не используется.
"""

from __future__ import annotations

import io
import sys
import time

import pytest

from prokop.documents import fonts as fonts_mod
from prokop.documents.fonts import FONT_NOT_FOUND_MESSAGE, FontPaths, find_font
from prokop.documents.model import DocumentError
from prokop.documents.parser import parse_markdown
from prokop.documents.render_pdf import render_pdf


def _block_module(monkeypatch, root: str) -> None:
    for name in list(sys.modules):
        if name == root or name.startswith(root + "."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, root, None)


def _sample_markdown(sections: int = 10) -> str:
    parts = []
    for index in range(1, sections + 1):
        body = (
            f"## Раздел {index}\n\n"
            f"Текст раздела {index} с кириллицей, **жирным** и `кодом`.\n\n"
            + ("Содержательный абзац для наполнения страницы. " * 12 + "\n\n")
        )
        parts.append(body)
    parts.append(
        "| Колонка A | Колонка B |\n|---|---|\n| ячейка 1 | ячейка 2 |\n\n"
        "- пункт один\n- пункт два\n\n"
        "1. первый\n2. второй\n\n"
        "```\nx = 1 < 2\n```\n"
    )
    return "\n\n".join(parts)


def test_find_font_returns_existing_dejavu_or_candidate():
    found = find_font()
    assert isinstance(found, FontPaths)
    assert found.regular.is_file()
    assert found.regular.suffix.lower() == ".ttf"
    if found.bold is not None:
        assert found.bold.is_file()


def test_find_font_explicit_missing_raises():
    with pytest.raises(DocumentError) as excinfo:
        find_font("C:/definitely/missing/font.ttf")
    assert "не найден TTF-шрифт с кириллицей" in str(excinfo.value)


def test_find_font_nothing_found_raises_exact_message(monkeypatch, home):
    monkeypatch.setattr(fonts_mod, "FONT_CANDIDATES", ())
    with pytest.raises(DocumentError) as excinfo:
        find_font()
    assert str(excinfo.value) == FONT_NOT_FOUND_MESSAGE


def test_find_font_candidate_order_and_optional_bold(monkeypatch, tmp_path, home):
    first = tmp_path / "first.ttf"
    first_bold = tmp_path / "first-Bold.ttf"
    first.write_bytes(b"fake")
    first_bold.write_bytes(b"fake")
    second = tmp_path / "second.ttf"
    second.write_bytes(b"fake")
    monkeypatch.setattr(
        fonts_mod,
        "FONT_CANDIDATES",
        ((str(first), str(first_bold)), (str(second), str(tmp_path / "missing.ttf"))),
    )
    found = find_font()
    assert found.regular == first
    assert found.bold == first_bold

    first.unlink()
    first_bold.unlink()
    found = find_font()
    assert found.regular == second
    assert found.bold is None


def test_find_font_uses_documents_font_path_from_profile_config(monkeypatch, tmp_path, home):
    from prokop.config import config_path
    from prokop.home import home_dir

    fake_font = tmp_path / "custom.ttf"
    fake_font.write_bytes(b"fake")
    config_dir = home_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path(config_dir).write_text(
        f"documents:\n  font_path: {fake_font.as_posix()}\n", encoding="utf-8"
    )
    monkeypatch.setattr(fonts_mod, "FONT_CANDIDATES", ())
    found = find_font()
    assert found.regular == fake_font
    assert found.bold is None


def test_render_pdf_signature_fonts_pages_and_cyrillic():
    pypdf = pytest.importorskip("pypdf")
    doc = parse_markdown(_sample_markdown(10))
    pdf, pages = render_pdf(
        doc,
        template="report",
        title="Отчёт о проверке",
        author="Иван Иванов",
        date="2026-12-15",
        version="1.0",
        lang="ru",
    )
    assert isinstance(pdf, bytes)
    assert pdf.startswith(b"%PDF-")
    assert b"/FontFile2" in pdf
    assert pages >= 2
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    assert len(reader.pages) == pages
    texts = [page.extract_text() or "" for page in reader.pages]
    all_text = "\n".join(texts)
    assert "Отчёт о проверке" in all_text
    assert "Иван Иванов" in all_text
    assert "Оглавление" in all_text
    assert "Раздел 1" in all_text
    assert "Раздел 10" in all_text
    assert "ячейка 1" in all_text
    assert "пункт один" in all_text
    assert "первый" in all_text and "второй" in all_text
    assert "x = 1 < 2" in all_text
    # Колонтитул «Стр. N из M» на первой и последней страницах.
    assert f"Стр. 1 из {pages}" in texts[0]
    assert f"из {pages}" in texts[-1]


def test_render_pdf_toc_has_real_page_numbers():
    pypdf = pytest.importorskip("pypdf")
    doc = parse_markdown(_sample_markdown(10))
    pdf, pages = render_pdf(
        doc, template="report", title="Отчёт", lang="ru"
    )
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    texts = [page.extract_text() or "" for page in reader.pages]
    toc_text = texts[1]
    assert "Оглавление" in toc_text
    for index in range(1, 11):
        assert f"{index}. Раздел {index}" in toc_text
    # Номер страницы в оглавлении совпадает с фактической страницей раздела 5.
    actual_pages = {}
    for page_index, text in enumerate(texts[2:], start=3):
        for number in range(1, 11):
            if f"{number}. Раздел {number}" in text:
                actual_pages.setdefault(number, page_index)
    assert 5 in actual_pages
    assert str(actual_pages[5]) in toc_text
    assert actual_pages[1] >= 3
    # Ссылки оглавления (внутренние аннотации) присутствуют в PDF.
    assert b"/Annots" in pdf or b"/Link" in pdf


def test_render_pdf_english_labels_and_footer():
    pypdf = pytest.importorskip("pypdf")
    doc = parse_markdown("# Section one\n\nBody text.\n")
    pdf, pages = render_pdf(
        doc,
        template="report",
        title="Annual report",
        author="John Doe",
        date="2026-12-15",
        version="2.0",
        lang="en",
    )
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    texts = [page.extract_text() or "" for page in reader.pages]
    assert "Report" in texts[0]
    assert "Author: John Doe" in texts[0]
    assert "Contents" in texts[1]
    assert f"Page 1 of {pages}" in texts[0]


def test_render_pdf_ten_sections_within_five_seconds():
    doc = parse_markdown(_sample_markdown(10))
    started = time.monotonic()
    pdf, pages = render_pdf(doc, template="report", title="Отчёт", lang="ru")
    elapsed = time.monotonic() - started
    assert pdf.startswith(b"%PDF-")
    assert pages >= 2
    assert elapsed < 5.0


def test_render_pdf_without_reportlab_gives_document_error(monkeypatch):
    _block_module(monkeypatch, "reportlab")
    doc = parse_markdown("# Раздел\n\nТекст.\n")
    with pytest.raises(DocumentError) as excinfo:
        render_pdf(doc, template="report", title="Отчёт", lang="ru")
    message = str(excinfo.value)
    assert "reportlab" in message
    assert "extra docs" in message
    assert "pip install 'prokop[docs]'" in message


def test_render_pdf_missing_font_gives_document_error(monkeypatch, home):
    doc = parse_markdown("# Раздел\n\nТекст.\n")
    monkeypatch.setattr(fonts_mod, "FONT_CANDIDATES", ())
    with pytest.raises(DocumentError) as excinfo:
        render_pdf(doc, template="report", title="Отчёт", lang="ru")
    assert "задайте documents.font_path" in str(excinfo.value)


def test_render_pdf_rejects_unknown_template_and_lang():
    doc = parse_markdown("# Раздел\n")
    with pytest.raises(DocumentError):
        render_pdf(doc, template="nope", title="X", lang="ru")
    with pytest.raises(DocumentError):
        render_pdf(doc, template="report", title="X", lang="de")
