"""Модель документа: метаданные, блоки, оглавление, результат сборки.

Модель не зависит от форматтеров и внешних библиотек: только стандартная
библиотека. Парсер Markdown и рендеры (HTML/PDF/DOCX) работают с этими
типами.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class DocumentError(ValueError):
    """Ошибка формата или шаблона документа (понятное сообщение человеку)."""


@dataclass
class Title:
    """Метаданные титульного листа."""

    title: str
    author: str = ""
    date: str = ""
    version: str = ""


@dataclass
class Heading:
    """Заголовок раздела (уровень 1–3)."""

    level: int
    text: str


@dataclass
class Paragraph:
    """Абзац текста (инлайн-разметка сохраняется до рендера)."""

    text: str


@dataclass
class ListBlock:
    """Маркированный или нумерованный список."""

    ordered: bool
    items: list[str] = field(default_factory=list)


@dataclass
class TableBlock:
    """Pipe-таблица: строка заголовков и строки данных."""

    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)


@dataclass
class CodeBlock:
    """Блок кода (без инлайн-разметки)."""

    text: str


Block = Heading | Paragraph | ListBlock | TableBlock | CodeBlock


@dataclass
class Document:
    """Документ как последовательность блоков."""

    blocks: list[Block] = field(default_factory=list)


@dataclass(frozen=True)
class TOCEntry:
    """Пункт оглавления: номер, уровень, текст и якорь ``#sec-...``."""

    number: str
    level: int
    text: str
    anchor: str


@dataclass
class BuildResult:
    """Результат сборки файла документа."""

    path: Path
    format: str
    template: str
    sections: int
    pages: int
    bytes: int
