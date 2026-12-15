"""Парсер лёгкой разметки Markdown в модель документа.

Подмножество разметки (без внешних библиотек):

- заголовки ``#``, ``##``, ``###`` (уровни 1–3; ``####`` — обычный абзац);
- абзацы (соседние непустые строки склеиваются пробелом);
- маркированные (``-``, ``*``, ``+``) и нумерованные (``1.``, ``1)``) списки;
- pipe-таблицы с обязательной строкой-разделителем ``|---|``;
- блоки кода в тройных обратных кавычках;
- инлайн-разметка ``**bold**``, ``*italic*``, ```code``` (хранится в тексте
  блоков и рендерится HTML/PDF/DOCX-рендерами; в оглавлении снимается).

Ошибки формата — :class:`DocumentError` с понятным сообщением.
"""

from __future__ import annotations

import re
from typing import Iterator

from prokop.documents.model import (
    CodeBlock,
    Document,
    DocumentError,
    Heading,
    ListBlock,
    Paragraph,
    TableBlock,
    TOCEntry,
)

#: Заголовок 1–3 уровня.
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")

#: Элемент маркированного списка.
_ULIST_RE = re.compile(r"^\s*[-*+]\s+(.+?)\s*$")

#: Элемент нумерованного списка.
_OLIST_RE = re.compile(r"^\s*\d+[.)]\s+(.+?)\s*$")

#: Строка-разделитель pipe-таблицы (одна ячейка).
_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")

#: Инлайн-разметка: жирный, курсив, код.
_INLINE_RE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*|\*(?P<italic>[^*]+?)\*|`(?P<code>[^`]+?)`"
)


def strip_inline(text: str) -> str:
    """Убрать инлайн-маркеры, оставив обычный текст (для оглавления)."""

    def _replace(match: re.Match[str]) -> str:
        for value in match.groups():
            if value is not None:
                return value
        return match.group(0)

    return _INLINE_RE.sub(_replace, text)


def _split_row(line: str) -> list[str]:
    """Разбить строку pipe-таблицы на ячейки."""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _is_separator(line: str) -> bool:
    """Строка-разделитель таблицы: только ``-``, ``:``, пробелы и ``|``."""
    if "|" not in line:
        return False
    cells = _split_row(line)
    if not cells:
        return False
    return all(_SEP_CELL_RE.match(cell) for cell in cells)


def _match_heading(line: str) -> tuple[int, str] | None:
    match = _HEADING_RE.match(line.strip())
    if not match:
        return None
    text = re.sub(r"\s+#+\s*$", "", match.group(2)).strip()
    if not text:
        return None
    return len(match.group(1)), text


def _list_item(line: str, ordered: bool) -> str | None:
    regex = _OLIST_RE if ordered else _ULIST_RE
    match = regex.match(line)
    if not match:
        return None
    item = match.group(1).strip()
    if not item:
        return None
    if not ordered and re.fullmatch(r"[-*_]{3,}", item):
        return None
    return item


def _is_list_line(line: str) -> bool:
    if _list_item(line, ordered=True) is not None:
        return True
    if _list_item(line, ordered=False) is not None:
        return True
    return False


def _is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    header = lines[index]
    separator = lines[index + 1]
    if "|" not in header:
        return False
    return _is_separator(separator)


def parse_markdown(text: str) -> Document:
    """Разобрать Markdown в :class:`Document`.

    Пустой документ и битые таблицы — :class:`DocumentError`.
    """
    if not isinstance(text, str):
        raise DocumentError("ожидается строка Markdown")
    # Ведущий BOM (UTF-8/UTF-16) не должен ломать первый заголовок/абзац.
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    blocks: list = []
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Блок кода в тройных обратных кавычках.
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < total and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < total:
                i += 1  # закрывающая ограда
            blocks.append(CodeBlock("\n".join(code_lines)))
            continue

        # Заголовок 1–3 уровня.
        heading = _match_heading(line)
        if heading is not None:
            level, heading_text = heading
            blocks.append(Heading(level=level, text=heading_text))
            i += 1
            continue

        # Pipe-таблица (только если следом идёт строка-разделитель).
        if _is_table_start(lines, i):
            headers = _split_row(lines[i])
            separator_cells = _split_row(lines[i + 1])
            if len(separator_cells) != len(headers):
                raise DocumentError(
                    f"таблица: строка {i + 2} содержит {len(separator_cells)} колонок, "
                    f"ожидалось {len(headers)}"
                )
            rows: list[list[str]] = []
            i += 2
            while i < total and lines[i].strip() and "|" in lines[i]:
                cells = _split_row(lines[i])
                if len(cells) != len(headers):
                    raise DocumentError(
                        f"таблица: строка {i + 1} содержит {len(cells)} колонок, "
                        f"ожидалось {len(headers)}"
                    )
                rows.append(cells)
                i += 1
            blocks.append(TableBlock(headers=headers, rows=rows))
            continue

        # Список.
        ordered = _list_item(line, ordered=True) is not None
        if ordered or _list_item(line, ordered=False) is not None:
            items: list[str] = []
            while i < total:
                candidate = _list_item(lines[i], ordered=ordered)
                if candidate is None:
                    break
                items.append(candidate)
                i += 1
            blocks.append(ListBlock(ordered=ordered, items=items))
            continue

        # Абзац: склеиваем соседние строки до пустой или начала нового блока.
        paragraph_lines = [stripped]
        i += 1
        while i < total:
            nxt = lines[i]
            nxt_stripped = nxt.strip()
            if not nxt_stripped:
                break
            if nxt_stripped.startswith("```"):
                break
            if _match_heading(nxt) is not None:
                break
            if _is_table_start(lines, i):
                break
            if _is_list_line(nxt):
                break
            paragraph_lines.append(nxt_stripped)
            i += 1
        blocks.append(Paragraph(text=" ".join(paragraph_lines)))

    if not blocks:
        raise DocumentError("пустой документ")
    return Document(blocks=blocks)


def _numbered_headings(doc: Document) -> Iterator[tuple[Heading, TOCEntry]]:
    """Пронумеровать заголовки с нормализацией пропущенных уровней.

    Нумерация ``1``, ``1.1``, ``1.1.1``. Пропуск уровня нормализуется на один
    шаг вверх (``#`` → ``###`` даёт уровень 2); заголовки одного исходного
    уровня без более мелких остаются соседями (десять ``##`` → ``1``..``10``).
    """
    counters = [0, 0, 0]
    # Стек (исходный уровень, эффективный уровень) по текущей ветке.
    stack: list[tuple[int, int]] = []
    for block in doc.blocks:
        if not isinstance(block, Heading):
            continue
        source_level = min(max(int(block.level), 1), 3)
        while stack and stack[-1][0] >= source_level:
            stack.pop()
        level = min(len(stack) + 1, 3)
        stack.append((source_level, level))
        counters[level - 1] += 1
        for deeper in range(level, 3):
            counters[deeper] = 0
        parts = [str(counters[i]) for i in range(level)]
        number = ".".join(parts)
        anchor = "sec-" + "-".join(parts)
        entry = TOCEntry(
            number=number,
            level=level,
            text=strip_inline(block.text),
            anchor=anchor,
        )
        yield block, entry


def number_sections(doc: Document) -> list[TOCEntry]:
    """Вернуть оглавление документа с автоматической нумерацией."""
    return [entry for _block, entry in _numbered_headings(doc)]
