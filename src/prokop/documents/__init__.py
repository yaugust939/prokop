"""Ядро документов PROKOP (0.16.0).

Базовые типы модели документа. Тяжёлые экспортёры (PDF/DOCX) сюда не
импортируются — они подключаются лениво в своих модулях.
"""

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

__all__ = [
    "BuildResult",
    "CodeBlock",
    "Document",
    "DocumentError",
    "Heading",
    "ListBlock",
    "Paragraph",
    "TableBlock",
    "Title",
    "TOCEntry",
]
