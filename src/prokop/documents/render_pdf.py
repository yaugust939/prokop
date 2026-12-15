"""PDF-рендер документа через ReportLab (ленивый импорт, extra ``docs``).

- встраивание TrueType-шрифта с кириллицей (``TTFont``, ``/FontFile2``);
- формат A4, поля шаблона, титульный лист, оглавление с реальными номерами
  страниц (``TableOfContents`` + ``multiBuild``), таблицы, списки и код;
- колонтитул «Стр. N из M» (двухпроходный подсчёт: первый проход узнаёт
  число страниц, второй рисует колонтитул с итогом);
- возвращает ``(pdf_bytes, pages)``; запись файла — в :mod:`build`.
"""

from __future__ import annotations

import hashlib
import io
import re
from typing import Any, Optional
from xml.sax.saxutils import escape as _xml_escape

from prokop.documents.fonts import find_font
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

_MISSING_REPORTLAB = (
    "для PDF требуется reportlab: установите extra docs "
    "(pip install 'prokop[docs]')"
)


def _load_reportlab() -> dict[str, Any]:
    """Импортировать ReportLab лениво; без библиотеки — понятная ошибка."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import (
            PageBreak,
            Preformatted,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
        from reportlab.platypus.tableofcontents import TableOfContents
    except ImportError as exc:
        raise DocumentError(_MISSING_REPORTLAB) from exc
    return {
        "colors": colors,
        "A4": A4,
        "ParagraphStyle": ParagraphStyle,
        "mm": mm,
        "pdfmetrics": pdfmetrics,
        "TTFont": TTFont,
        "PageBreak": PageBreak,
        "Preformatted": Preformatted,
        "SimpleDocTemplate": SimpleDocTemplate,
        "Spacer": Spacer,
        "Table": Table,
        "TableStyle": TableStyle,
        "TableOfContents": TableOfContents,
    }


def _inline_markup(text: str, code_font: str) -> str:
    """Инлайн-разметка → мини-HTML ReportLab с экранированием."""
    parts: list[str] = []
    position = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > position:
            parts.append(_xml_escape(text[position : match.start()]))
        if match.group("bold") is not None:
            parts.append(f"<b>{_xml_escape(match.group('bold'))}</b>")
        elif match.group("italic") is not None:
            parts.append(f"<i>{_xml_escape(match.group('italic'))}</i>")
        else:
            parts.append(
                f'<font name="{code_font}">{_xml_escape(match.group("code"))}</font>'
            )
        position = match.end()
    if position < len(text):
        parts.append(_xml_escape(text[position:]))
    return "".join(parts)


def _font_names(pdfmetrics: Any, TTFont: Any, regular: Any, bold: Optional[Any]) -> tuple[str, str]:
    """Зарегистрировать TTF-шрифты и семейство; вернуть (regular, bold)."""
    suffix = hashlib.md5(
        f"{regular}:{bold}".encode("utf-8", errors="ignore")
    ).hexdigest()[:8]
    reg_name = f"ProkopReg{suffix}"
    bold_name = f"ProkopBold{suffix}"
    pdfmetrics.registerFont(TTFont(reg_name, str(regular)))
    if bold is not None and bold != regular:
        pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
    else:
        bold_name = reg_name
    pdfmetrics.registerFontFamily(
        reg_name,
        normal=reg_name,
        bold=bold_name,
        italic=reg_name,
        boldItalic=bold_name,
    )
    return reg_name, bold_name


def render_pdf(
    doc: Document,
    *,
    template: str | Template = "report",
    title: str = "",
    author: str = "",
    date: str = "",
    version: str = "",
    lang: str = "ru",
    font_path: Optional[str] = None,
) -> tuple[bytes, int]:
    """Отрендерить документ в PDF; вернуть ``(bytes, pages)``."""
    rl = _load_reportlab()
    colors = rl["colors"]
    A4 = rl["A4"]
    ParagraphStyle = rl["ParagraphStyle"]
    mm = rl["mm"]
    pdfmetrics = rl["pdfmetrics"]
    TTFont = rl["TTFont"]
    PageBreak = rl["PageBreak"]
    Preformatted = rl["Preformatted"]
    SimpleDocTemplate = rl["SimpleDocTemplate"]
    Spacer = rl["Spacer"]
    Table = rl["Table"]
    TableStyle = rl["TableStyle"]
    TableOfContents = rl["TableOfContents"]

    from reportlab.platypus import Paragraph as RLParagraph

    tpl = template if isinstance(template, Template) else get_template(template)
    language = (lang or "ru").strip().lower()
    if language not in _SUPPORTED_LANGS:
        raise DocumentError(
            f"неподдерживаемый язык: {lang} (ожидается {'|'.join(_SUPPORTED_LANGS)})"
        )
    labels = tpl.labels[language]
    tpl_title = tpl.title if language == "ru" else tpl.title_en
    doc_title = title or tpl.title

    fonts = find_font(font_path)
    reg_name, bold_name = _font_names(pdfmetrics, TTFont, fonts.regular, fonts.bold)

    # Палитра по шаблону (акцент берём из CSS шаблона).
    accent_hex = "#1f4e79"
    match = re.search(r"--accent:\s*(#[0-9a-fA-F]{6})", tpl.css)
    if match:
        accent_hex = match.group(1)
    accent = colors.HexColor(accent_hex)
    accent_soft = colors.HexColor("#eef2f6")
    text_color = colors.HexColor("#1c2430")
    muted = colors.HexColor("#5b6775")
    border = colors.HexColor("#c9d3dd")

    body_style = ParagraphStyle(
        "ProkopBody",
        fontName=reg_name,
        fontSize=10.5,
        leading=15,
        spaceAfter=7,
        textColor=text_color,
    )
    tpl_style = ParagraphStyle(
        "ProkopTemplate",
        fontName=reg_name,
        fontSize=10,
        leading=14,
        alignment=1,
        textColor=muted,
    )
    title_style = ParagraphStyle(
        "ProkopTitle",
        fontName=bold_name,
        fontSize=24,
        leading=30,
        alignment=1,
        textColor=accent,
    )
    meta_style = ParagraphStyle(
        "ProkopMeta",
        fontName=reg_name,
        fontSize=11,
        leading=16,
        alignment=1,
        textColor=text_color,
    )
    toc_heading_style = ParagraphStyle(
        "ProkopTocHeading",
        fontName=bold_name,
        fontSize=16,
        leading=21,
        spaceAfter=10,
        textColor=accent,
    )
    heading_styles = {
        1: ParagraphStyle(
            "ProkopH1",
            fontName=bold_name,
            fontSize=16,
            leading=21,
            spaceBefore=14,
            spaceAfter=8,
            textColor=accent,
        ),
        2: ParagraphStyle(
            "ProkopH2",
            fontName=bold_name,
            fontSize=13.5,
            leading=18,
            spaceBefore=11,
            spaceAfter=6,
            textColor=accent,
        ),
        3: ParagraphStyle(
            "ProkopH3",
            fontName=bold_name,
            fontSize=11.5,
            leading=16,
            spaceBefore=9,
            spaceAfter=5,
            textColor=accent,
        ),
    }
    list_style = ParagraphStyle(
        "ProkopList",
        parent=body_style,
        leftIndent=14,
        bulletIndent=4,
        spaceAfter=3,
    )
    cell_style = ParagraphStyle(
        "ProkopCell",
        fontName=reg_name,
        fontSize=9.5,
        leading=13,
        textColor=text_color,
    )
    cell_header_style = ParagraphStyle(
        "ProkopCellHead",
        parent=cell_style,
        fontName=bold_name,
        textColor=accent,
    )
    code_style = ParagraphStyle(
        "ProkopCode",
        fontName=reg_name,
        fontSize=8.6,
        leading=11.5,
        textColor=text_color,
    )

    page_width, page_height = A4
    left = right = 18 * mm
    top = 20 * mm
    bottom = 22 * mm
    content_width = page_width - left - right

    numbered = list(_numbered_headings(doc))
    entries_by_heading = {id(heading): entry for heading, entry in numbered}

    def _make_story():
        story: list[Any] = []
        story.append(Spacer(1, 42 * mm))
        story.append(RLParagraph(_xml_escape(tpl_title), tpl_style))
        story.append(Spacer(1, 8 * mm))
        story.append(RLParagraph(_xml_escape(doc_title), title_style))
        story.append(Spacer(1, 14 * mm))
        for key, value in (("author", author), ("date", date), ("version", version)):
            if value:
                story.append(
                    RLParagraph(
                        f"{_xml_escape(labels[key])}: {_xml_escape(value)}",
                        meta_style,
                    )
                )
        story.append(_page_break())

        story.append(RLParagraph(_xml_escape(labels["toc"]), toc_heading_style))
        toc = TableOfContents()
        toc.dotsMinLevel = 0
        toc.levelStyles = [
            ParagraphStyle(
                "ProkopTocLevel1",
                fontName=reg_name,
                fontSize=10.5,
                leading=16,
                leftIndent=0,
                firstLineIndent=0,
            ),
            ParagraphStyle(
                "ProkopTocLevel2",
                fontName=reg_name,
                fontSize=10.5,
                leading=16,
                leftIndent=12,
                firstLineIndent=0,
            ),
            ParagraphStyle(
                "ProkopTocLevel3",
                fontName=reg_name,
                fontSize=10.5,
                leading=16,
                leftIndent=24,
                firstLineIndent=0,
            ),
        ]
        story.append(toc)
        story.append(_page_break())

        for block in doc.blocks:
            if isinstance(block, Heading):
                entry = entries_by_heading.get(id(block))
                if entry is None:
                    continue
                style = heading_styles[min(entry.level, 3)]
                markup = (
                    f'<a name="{entry.anchor}"/>'
                    f"{entry.number}. {_inline_markup(block.text, reg_name)}"
                )
                flowable = RLParagraph(markup, style)
                flowable._prokop_toc = (entry.level - 1, f"{entry.number}. {entry.text}", entry.anchor)
                story.append(flowable)
            elif isinstance(block, Paragraph):
                story.append(
                    RLParagraph(_inline_markup(block.text, reg_name), body_style)
                )
            elif isinstance(block, ListBlock):
                for index, item in enumerate(block.items, start=1):
                    marker = f"{index}." if block.ordered else "•"
                    story.append(
                        RLParagraph(
                            _inline_markup(item, reg_name),
                            list_style,
                            bulletText=marker,
                        )
                    )
            elif isinstance(block, TableBlock):
                rows = []
                if block.headers:
                    rows.append(
                        [
                            RLParagraph(
                                _inline_markup(cell, reg_name), cell_header_style
                            )
                            for cell in block.headers
                        ]
                    )
                for row in block.rows:
                    rows.append(
                        [
                            RLParagraph(_inline_markup(cell, reg_name), cell_style)
                            for cell in row
                        ]
                    )
                if not rows:
                    continue
                columns = max(len(row) for row in rows)
                col_width = content_width / max(columns, 1)
                table = Table(
                    rows,
                    colWidths=[col_width] * columns,
                    repeatRows=1 if block.headers else 0,
                )
                table_commands: list[tuple[Any, ...]] = [
                    ("GRID", (0, 0), (-1, -1), 0.5, border),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
                if block.headers:
                    table_commands.append(
                        ("BACKGROUND", (0, 0), (-1, 0), accent_soft)
                    )
                table.setStyle(TableStyle(table_commands))
                story.append(table)
                story.append(Spacer(1, 8))
            elif isinstance(block, CodeBlock):
                code_table = Table(
                    [[Preformatted(block.text, code_style)]],
                    colWidths=[content_width],
                )
                code_table.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, 0), (-1, -1), accent_soft),
                            ("BOX", (0, 0), (-1, -1), 0.5, border),
                            ("LINEBEFORE", (0, 0), (0, -1), 3, accent),
                            ("LEFTPADDING", (0, 0), (-1, -1), 10),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                            ("TOPPADDING", (0, 0), (-1, -1), 8),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                        ]
                    )
                )
                story.append(code_table)
                story.append(Spacer(1, 8))
        return story

    def _page_break():
        return PageBreak()

    class _ProkopDoc(SimpleDocTemplate):
        def afterFlowable(self, flowable: Any) -> None:
            entry = getattr(flowable, "_prokop_toc", None)
            if entry is not None:
                level, text, key = entry
                self.notify("TOCEntry", (level, text, self.page, key))

    def _build_pass(total_pages: Optional[int]) -> tuple[bytes, int]:
        buffer = io.BytesIO()
        seen = {"max": 0}

        def _draw_footer(canvas: Any, _doc: Any) -> None:
            page_number = canvas.getPageNumber()
            if page_number > seen["max"]:
                seen["max"] = page_number
            canvas.saveState()
            canvas.setFont(reg_name, 8)
            canvas.setFillColor(muted)
            if total_pages is not None:
                if language == "ru":
                    footer = f"Стр. {page_number} из {total_pages}"
                else:
                    footer = f"Page {page_number} of {total_pages}"
            else:
                footer = (
                    f"Стр. {page_number}" if language == "ru" else f"Page {page_number}"
                )
            canvas.drawRightString(page_width - right, 12 * mm, footer)
            canvas.restoreState()

        document = _ProkopDoc(
            buffer,
            pagesize=A4,
            leftMargin=left,
            rightMargin=right,
            topMargin=top,
            bottomMargin=bottom,
            title=doc_title,
            author=author,
        )
        story = _make_story()
        document.multiBuild(
            story, onFirstPage=_draw_footer, onLaterPages=_draw_footer
        )
        return buffer.getvalue(), int(seen["max"])

    _, first_pages = _build_pass(None)
    total = max(first_pages, 1)
    pdf_bytes, pages = _build_pass(total)
    return pdf_bytes, pages
