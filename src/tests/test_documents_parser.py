"""Тесты парсера Markdown и нумерации разделов (пакет ``prokop.documents``).

Проверяются: заголовки 1–3, абзацы, списки, pipe-таблицы, код-блоки,
инлайн-разметка, нумерация ``1``/``1.1``/``1.1.1`` с нормализацией пропуска
уровня, оглавление с якорями ``sec-...``, кириллица, ошибки формата.
Сеть и внешние библиотеки не используются.
"""

from __future__ import annotations

import pytest

from prokop.documents.model import (
    BuildResult,
    CodeBlock,
    Document,
    DocumentError,
    Heading,
    ListBlock,
    Paragraph,
    TableBlock,
    Title,
    TOCEntry,
)
from prokop.documents.parser import parse_markdown, strip_inline
from prokop.documents.parser import number_sections


def test_parse_empty_or_whitespace_raises_document_error():
    for text in ("", "   \n\n\t  \n"):
        with pytest.raises(DocumentError) as excinfo:
            parse_markdown(text)
        assert str(excinfo.value) == "пустой документ"


def test_parse_non_string_raises_document_error():
    with pytest.raises(DocumentError):
        parse_markdown(None)  # type: ignore[arg-type]


def test_parse_ten_sections_numbered_and_anchored():
    text = "\n".join(f"## Раздел {index}\n\nТекст раздела {index}." for index in range(1, 11))
    doc = parse_markdown(text)
    headings = [block for block in doc.blocks if isinstance(block, Heading)]
    assert len(headings) == 10
    toc = number_sections(doc)
    assert len(toc) == 10
    # Заголовки уровня 2 без уровня 1 нормализуются вверх до уровня 1,
    # поэтому десять разделов получают номера 1..10.
    assert [entry.number for entry in toc] == [str(index) for index in range(1, 11)]
    assert all(entry.level == 1 for entry in toc)
    assert [entry.anchor for entry in toc] == [f"sec-{index}" for index in range(1, 11)]


def test_parse_ten_level_one_sections_numbers_1_to_10():
    text = "\n".join(f"# Раздел {index}\n\nТекст." for index in range(1, 11))
    doc = parse_markdown(text)
    toc = number_sections(doc)
    assert [entry.number for entry in toc] == [str(index) for index in range(1, 11)]
    assert [entry.anchor for entry in toc] == [f"sec-{index}" for index in range(1, 11)]
    assert [entry.text for entry in toc] == [f"Раздел {index}" for index in range(1, 11)]


def test_numbering_levels_and_normalization():
    doc = parse_markdown(
        "# Один\n\n### Пропуск\n\n## Два\n\n### Два-один\n\n# Три\n\n## Три-один\n"
    )
    toc = number_sections(doc)
    assert [(entry.number, entry.level) for entry in toc] == [
        ("1", 1),
        ("1.1", 2),
        ("1.2", 2),
        ("1.2.1", 3),
        ("2", 1),
        ("2.1", 2),
    ]
    assert [entry.anchor for entry in toc] == [
        "sec-1",
        "sec-1-1",
        "sec-1-2",
        "sec-1-2-1",
        "sec-2",
        "sec-2-1",
    ]


def test_numbering_starts_from_level_two_normalized_to_one():
    doc = parse_markdown("## Первый\n\n### Вложенный\n\n### Ещё\n")
    toc = number_sections(doc)
    assert [(entry.number, entry.level) for entry in toc] == [
        ("1", 1),
        ("1.1", 2),
        ("1.2", 2),
    ]


def test_parse_headings_paragraphs_and_inline():
    doc = parse_markdown(
        "# Заголовок\n\nПервый абзац\nпродолжение абзаца с **жирным**, *курсивом* и `кодом`.\n\n"
        "#### Не заголовок\n\n## Подраздел\n"
    )
    assert isinstance(doc.blocks[0], Heading)
    assert doc.blocks[0].level == 1
    assert doc.blocks[0].text == "Заголовок"
    paragraph = doc.blocks[1]
    assert isinstance(paragraph, Paragraph)
    assert paragraph.text == (
        "Первый абзац продолжение абзаца с **жирным**, *курсивом* и `кодом`."
    )
    assert isinstance(doc.blocks[2], Paragraph)
    assert doc.blocks[2].text == "#### Не заголовок"
    assert isinstance(doc.blocks[3], Heading)
    assert doc.blocks[3].level == 2
    assert doc.blocks[3].text == "Подраздел"


def test_parse_unordered_and_ordered_lists():
    doc = parse_markdown(
        "- один\n- два\n* три\n\n1. первый\n2) второй\n3. третий\n\nПосле списка."
    )
    assert isinstance(doc.blocks[0], ListBlock)
    assert doc.blocks[0].ordered is False
    assert doc.blocks[0].items == ["один", "два", "три"]
    assert isinstance(doc.blocks[1], ListBlock)
    assert doc.blocks[1].ordered is True
    assert doc.blocks[1].items == ["первый", "второй", "третий"]
    assert isinstance(doc.blocks[2], Paragraph)
    assert doc.blocks[2].text == "После списка."


def test_parse_pipe_table_with_separator():
    doc = parse_markdown(
        "| Имя | Значение |\n| :--- | ---: |\n| Альфа | 1 |\n| Бета | 2 |\n\nПосле.\n"
    )
    table = doc.blocks[0]
    assert isinstance(table, TableBlock)
    assert table.headers == ["Имя", "Значение"]
    assert table.rows == [["Альфа", "1"], ["Бета", "2"]]
    assert isinstance(doc.blocks[1], Paragraph)


def test_parse_table_without_separator_is_paragraph():
    doc = parse_markdown("| A | B |\n| 1 | 2 |")
    assert len(doc.blocks) == 1
    assert isinstance(doc.blocks[0], Paragraph)
    assert "| A | B |" in doc.blocks[0].text


def test_bad_table_row_raises_with_line_number():
    text = "| A | B |\n|---|---|\n| 1 | 2 | 3 |\n"
    with pytest.raises(DocumentError) as excinfo:
        parse_markdown(text)
    assert str(excinfo.value) == "таблица: строка 3 содержит 3 колонок, ожидалось 2"


def test_bad_table_separator_columns_raises():
    text = "| A | B |\n|---|\n"
    with pytest.raises(DocumentError) as excinfo:
        parse_markdown(text)
    assert str(excinfo.value) == "таблица: строка 2 содержит 1 колонок, ожидалось 2"


def test_parse_code_block_preserves_content_and_inline():
    text = "До.\n\n```python\nx = 1\ny = **не жирный**\n  отступ\n```\n\nПосле.\n"
    doc = parse_markdown(text)
    assert isinstance(doc.blocks[1], CodeBlock)
    assert doc.blocks[1].text == "x = 1\ny = **не жирный**\n  отступ"
    assert isinstance(doc.blocks[0], Paragraph)
    assert isinstance(doc.blocks[2], Paragraph)


def test_cyrillic_and_entities_preserved():
    doc = parse_markdown("# Ёлка и ёж\n\nТекст: «кавычки», — тире, эмодзи 🙂.\n")
    assert doc.blocks[0].text == "Ёлка и ёж"
    assert "«кавычки», — тире, эмодзи 🙂" in doc.blocks[1].text


def test_strip_inline_removes_markers():
    assert strip_inline("**жирный** и *курсив* и `код`") == "жирный и курсив и код"


def test_toc_entry_text_has_no_inline_markers():
    doc = parse_markdown("## Раздел с **жирным** и `кодом`\n")
    toc = number_sections(doc)
    assert toc == [
        TOCEntry(number="1", level=1, text="Раздел с жирным и кодом", anchor="sec-1")
    ]


def test_model_dataclasses_defaults():
    title = Title(title="Отчёт")
    assert (title.author, title.date, title.version) == ("", "", "")
    doc = Document(blocks=[Paragraph(text="x")])
    result = BuildResult(
        path=None,  # type: ignore[arg-type]
        format="pdf",
        template="report",
        sections=3,
        pages=5,
        bytes=1234,
    )
    assert doc.blocks[0].text == "x"
    assert (result.format, result.template, result.sections, result.pages, result.bytes) == (
        "pdf",
        "report",
        3,
        5,
        1234,
    )
