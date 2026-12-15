"""Тесты DOCX-экспорта документов (python-docx, extra ``docs``).

Проверяются: файл открывается ``docx.Document``, заголовки ``Heading 1..3``
с явными номерами, списки ``List Bullet``/``List Number``, таблица
``Table Grid``, код ``Courier New``, поле ``TOC`` в XML, колонтитул с
полями ``PAGE``/``NUMPAGES``, свойства документа, шрифт Calibri, подписи
RU/EN, понятная ошибка без python-docx. Сеть не используется.
"""

from __future__ import annotations

import io
import sys

import pytest

from prokop.documents.model import DocumentError
from prokop.documents.parser import parse_markdown
from prokop.documents.render_docx import TOC_FIELD, render_docx


def _block_module(monkeypatch, root: str) -> None:
    for name in list(sys.modules):
        if name == root or name.startswith(root + "."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, root, None)


MARKDOWN = """# Раздел 1

Абзац с **жирным**, *курсивом* и `кодом`.

## Подраздел 1.1

### Детали 1.1.1

Ещё абзац.

- пункт один
- пункт два

1. первый
2. второй

| Колонка A | Колонка B |
|---|---|
| ячейка 1 | **ячейка 2** |

```
x = 1 < 2
```

# Раздел 2

Текст второго раздела.
"""


def _render(**extra):
    doc = parse_markdown(MARKDOWN)
    params = dict(
        template="report",
        title="Технический отчёт",
        author="Иван Иванов",
        date="2026-12-15",
        version="1.0",
        lang="ru",
    )
    params.update(extra)
    return render_docx(doc, **params)


def test_render_docx_opens_and_has_title_and_toc_field():
    docx = pytest.importorskip("docx")
    data = _render()
    assert isinstance(data, bytes)
    assert data[:2] == b"PK"
    document = docx.Document(io.BytesIO(data))
    assert document.core_properties.title == "Технический отчёт"
    assert document.core_properties.author == "Иван Иванов"
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "Технический отчёт" in text
    assert "Автор: Иван Иванов" in text
    assert "Дата: 2026-12-15" in text
    assert "Версия: 1.0" in text
    assert "Оглавление" in text
    assert "обновите" in text.lower() and "word" in text.lower()
    assert TOC_FIELD in document.element.xml
    footer_xml = document.sections[0].footer._element.xml
    assert "PAGE" in footer_xml
    assert "NUMPAGES" in footer_xml
    footer_text = "\n".join(p.text for p in document.sections[0].footer.paragraphs)
    assert "Стр." in footer_text and "из" in footer_text


def test_render_docx_headings_have_explicit_numbers_and_levels():
    docx = pytest.importorskip("docx")
    document = docx.Document(io.BytesIO(_render()))
    headings = [
        (paragraph.style.name, paragraph.text)
        for paragraph in document.paragraphs
        if paragraph.style.name.startswith("Heading ")
    ]
    assert ("Heading 1", "1. Раздел 1") in headings
    assert ("Heading 2", "1.1. Подраздел 1.1") in headings
    assert ("Heading 3", "1.1.1. Детали 1.1.1") in headings
    assert ("Heading 1", "2. Раздел 2") in headings


def test_render_docx_lists_table_and_code_font():
    docx = pytest.importorskip("docx")
    document = docx.Document(io.BytesIO(_render()))
    styles = [paragraph.style.name for paragraph in document.paragraphs]
    assert "List Bullet" in styles
    assert "List Number" in styles
    bullet_texts = [
        p.text for p in document.paragraphs if p.style.name == "List Bullet"
    ]
    assert bullet_texts == ["пункт один", "пункт два"]
    number_texts = [
        p.text for p in document.paragraphs if p.style.name == "List Number"
    ]
    assert number_texts == ["первый", "второй"]
    assert len(document.tables) == 1
    table = document.tables[0]
    assert table.style.name == "Table Grid"
    assert table.cell(0, 0).text == "Колонка A"
    assert table.cell(0, 1).text == "Колонка B"
    assert table.cell(1, 0).text == "ячейка 1"
    assert table.cell(1, 1).text == "ячейка 2"
    code_paragraphs = [
        p for p in document.paragraphs if "x = 1 < 2" in p.text
    ]
    assert len(code_paragraphs) == 1
    assert any(run.font.name == "Courier New" for run in code_paragraphs[0].runs)
    # Инлайн: жирный/курсив/код в абзаце.
    paragraph = next(p for p in document.paragraphs if "Абзац с" in p.text)
    assert any(run.bold for run in paragraph.runs)
    assert any(run.italic for run in paragraph.runs)
    assert any(run.font.name == "Courier New" for run in paragraph.runs)


def test_render_docx_font_calibri_and_heading_styles():
    docx = pytest.importorskip("docx")
    document = docx.Document(io.BytesIO(_render()))
    assert document.styles["Normal"].font.name == "Calibri"
    for name in ("Heading 1", "Heading 2", "Heading 3"):
        assert document.styles[name].font.name == "Calibri"
    assert "Calibri" in document.styles.element.xml


def test_render_docx_english_labels():
    docx = pytest.importorskip("docx")
    data = _render(template="report", title="Annual report", author="John Doe", lang="en")
    document = docx.Document(io.BytesIO(data))
    text = "\n".join(p.text for p in document.paragraphs)
    assert "Contents" in text
    assert "Author: John Doe" in text
    assert "Update the table of contents in Word" in text
    footer_text = "\n".join(p.text for p in document.sections[0].footer.paragraphs)
    assert "Page" in footer_text and "of" in footer_text
    assert "Оглавление" not in text


def test_render_docx_without_python_docx_gives_document_error(monkeypatch):
    _block_module(monkeypatch, "docx")
    doc = parse_markdown("# Раздел\n\nТекст.\n")
    with pytest.raises(DocumentError) as excinfo:
        render_docx(doc, template="report", title="Отчёт", lang="ru")
    message = str(excinfo.value)
    assert "python-docx" in message
    assert "extra docs" in message
    assert "pip install 'prokop[docs]'" in message


def test_render_docx_rejects_unknown_template_and_lang():
    doc = parse_markdown("# Раздел\n")
    with pytest.raises(DocumentError):
        render_docx(doc, template="nope", title="X", lang="ru")
    with pytest.raises(DocumentError):
        render_docx(doc, template="report", title="X", lang="de")
