"""HTML-рендер документа: HTML5, инлайн CSS шаблона, титул, оглавление.

Особенности:

- полный HTML5-документ с ``<meta charset="utf-8">`` и инлайн-CSS шаблона;
- титульный лист ``<section class="title-page">`` (название, автор, дата,
  версия), оглавление ``<nav class="toc">`` со ссылками ``#sec-…``;
- заголовки нумеруются автоматически (``1``, ``1.1``, ``1.1.1``), якоря
  совпадают со ссылками оглавления;
- весь пользовательский текст экранируется через :func:`html.escape`;
- **номеров страниц в HTML нет**: они появляются только при экспорте в
  PDF/DOCX (HTML — источник для печати, нумерация страниц браузером не
  контролируется).
"""

from __future__ import annotations

import html
import re
from typing import Iterable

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
from prokop.documents.parser import _numbered_headings
from prokop.documents.templates import Template, get_template

_INLINE_RE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*|\*(?P<italic>[^*]+?)\*|`(?P<code>[^`]+?)`"
)

_SUPPORTED_LANGS = ("ru", "en")


def render_inline(text: str) -> str:
    """Экранировать текст и отрендерить инлайн ``**bold**``/``*italic*``/``code``."""
    parts: list[str] = []
    position = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > position:
            parts.append(html.escape(text[position : match.start()], quote=True))
        if match.group("bold") is not None:
            parts.append(f"<strong>{html.escape(match.group('bold'), quote=True)}</strong>")
        elif match.group("italic") is not None:
            parts.append(f"<em>{html.escape(match.group('italic'), quote=True)}</em>")
        elif match.group("code") is not None:
            parts.append(f"<code>{html.escape(match.group('code'), quote=True)}</code>")
        position = match.end()
    if position < len(text):
        parts.append(html.escape(text[position:], quote=True))
    return "".join(parts)


def _render_table(block: TableBlock) -> str:
    lines = ['<table class="doc-table">', "<thead><tr>"]
    for header in block.headers:
        lines.append(f"<th>{render_inline(header)}</th>")
    lines.append("</tr></thead>")
    if block.rows:
        lines.append("<tbody>")
        for row in block.rows:
            lines.append("<tr>")
            for cell in row:
                lines.append(f"<td>{render_inline(cell)}</td>")
            lines.append("</tr>")
        lines.append("</tbody>")
    lines.append("</table>")
    return "\n".join(lines)


def _render_blocks(
    doc: Document, entries_by_heading: dict[int, TOCEntry]
) -> Iterable[str]:
    for block in doc.blocks:
        if isinstance(block, Heading):
            entry = entries_by_heading.get(id(block))
            if entry is None:
                continue
            tag_level = min(entry.level + 1, 6)
            text = render_inline(block.text)
            yield (
                f'<h{tag_level} id="{entry.anchor}" class="section-title level-{entry.level}">'
                f"{entry.number}. {text}</h{tag_level}>"
            )
        elif isinstance(block, Paragraph):
            yield f"<p>{render_inline(block.text)}</p>"
        elif isinstance(block, ListBlock):
            tag = "ol" if block.ordered else "ul"
            items = "\n".join(f"<li>{render_inline(item)}</li>" for item in block.items)
            yield f"<{tag}>\n{items}\n</{tag}>"
        elif isinstance(block, TableBlock):
            yield _render_table(block)
        elif isinstance(block, CodeBlock):
            yield f"<pre><code>{html.escape(block.text, quote=True)}</code></pre>"


def render_html(
    doc: Document,
    *,
    template: str | Template = "report",
    title: str = "",
    author: str = "",
    date: str = "",
    version: str = "",
    lang: str = "ru",
) -> str:
    """Отрендерить :class:`Document` в полный HTML5-документ.

    Пользовательский текст экранируется. ``template`` — имя из
    :data:`prokop.documents.templates.TEMPLATES` или объект :class:`Template`.
    ``lang`` — ``ru`` или ``en``.
    """
    tpl = template if isinstance(template, Template) else get_template(template)
    language = (lang or "ru").strip().lower()
    if language not in _SUPPORTED_LANGS:
        raise DocumentError(
            f"неподдерживаемый язык: {lang} (ожидается {'|'.join(_SUPPORTED_LANGS)})"
        )
    labels = tpl.labels[language]
    tpl_title = tpl.title if language == "ru" else tpl.title_en
    doc_title = title or tpl.title

    numbered = list(_numbered_headings(doc))
    entries = [entry for _heading, entry in numbered]
    entries_by_heading = {id(heading): entry for heading, entry in numbered}

    toc_items: list[str] = []
    for entry in entries:
        toc_items.append(
            f'<li class="toc-level-{entry.level}">'
            f'<a href="#{entry.anchor}">{html.escape(entry.number, quote=True)}. '
            f"{html.escape(entry.text, quote=True)}</a></li>"
        )
    toc_html = "\n".join(toc_items)

    body_blocks = "\n".join(_render_blocks(doc, entries_by_heading))

    meta_row = (
        "\n".join(
            [
                f'<div class="meta-row"><dt>{html.escape(labels[key], quote=True)}</dt>'
                f"<dd>{html.escape(value, quote=True)}</dd></div>"
                for key, value in (
                    ("author", author),
                    ("date", date),
                    ("version", version),
                )
                if value
            ]
        )
    )
    if meta_row:
        meta_block = f'<dl class="doc-meta">\n{meta_row}\n</dl>'
    else:
        meta_block = ""

    return f"""<!DOCTYPE html>
<html lang="{language}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(doc_title, quote=True)}</title>
<style>
{tpl.css}
</style>
</head>
<body class="template-{tpl.name}">
<!-- Page numbers are added only by PDF/DOCX backends; HTML has no page numbers. -->
<section class="title-page">
<div class="template-name">{html.escape(tpl_title, quote=True)}</div>
<h1 class="doc-title">{html.escape(title, quote=True)}</h1>
{meta_block}
</section>
<nav class="toc">
<h2>{html.escape(labels["toc"], quote=True)}</h2>
<ol>
{toc_html}
</ol>
</nav>
<main class="document-body">
{body_blocks}
</main>
</body>
</html>
"""
