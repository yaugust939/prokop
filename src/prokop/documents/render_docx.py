"""DOCX-рендер документа через python-docx (ленивый импорт, extra ``docs``).

- титульный лист + разрыв страницы, метаданные и подписи RU/EN;
- заголовки стилей ``Heading 1..3`` с явными номерами;
- списки ``List Bullet``/``List Number``, таблицы ``Table Grid``, код
  ``Courier New``;
- поле оглавления ``TOC \\o "1-3" \\h \\z \\u`` с подсказкой «обновите в Word»;
- колонтитул с полями ``PAGE``/``NUMPAGES``;
- шрифт Calibri, свойства документа (title/author);
- возвращает ``bytes`` (число страниц DOCX не вычисляется — ``pages=None`` в
  :func:`build_document`).
"""

from __future__ import annotations

import io
import re
from typing import Any, Optional

from prokop.documents.model import (
    CodeBlock,
    Document,
    DocumentError,
    Heading,
    ListBlock,
    Paragraph,
    TableBlock,
)
from prokop.documents.parser import _numbered_headings, strip_inline
from prokop.documents.templates import Template, get_template

_INLINE_RE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*|\*(?P<italic>[^*]+?)\*|`(?P<code>[^`]+?)`"
)

_SUPPORTED_LANGS = ("ru", "en")

_MISSING_PYTHON_DOCX = (
    "для DOCX требуется python-docx: установите extra docs "
    "(pip install 'prokop[docs]')"
)

TOC_FIELD = 'TOC \\o "1-3" \\h \\z \\u'

CODE_FONT = "Courier New"
BODY_FONT = "Calibri"


def _load_docx() -> dict[str, Any]:
    """Импортировать python-docx лениво; без библиотеки — понятная ошибка."""
    try:
        import docx
        from docx import Document as DocxDocument
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Cm, Pt, RGBColor
    except ImportError as exc:
        raise DocumentError(_MISSING_PYTHON_DOCX) from exc
    return {
        "docx": docx,
        "DocxDocument": DocxDocument,
        "WD_ALIGN_PARAGRAPH": WD_ALIGN_PARAGRAPH,
        "OxmlElement": OxmlElement,
        "qn": qn,
        "Cm": Cm,
        "Pt": Pt,
        "RGBColor": RGBColor,
    }


def _set_run_font(run: Any, name: str, qn: Any) -> None:
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(attr), name)


def _set_style_font(style: Any, name: str, qn: Any) -> None:
    style.font.name = name
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(attr), name)


def _add_field(paragraph: Any, instruction: str, placeholder: str = "", *, rl: dict[str, Any]) -> None:
    """Вставить поле Word (``begin`` → ``instrText`` → ``separate`` → ``end``)."""
    OxmlElement = rl["OxmlElement"]
    qn = rl["qn"]

    begin_run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    begin_run._r.append(begin)

    instr_run = paragraph.add_run()
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {instruction} "
    instr_run._r.append(instr)

    sep_run = paragraph.add_run()
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    sep_run._r.append(sep)

    if placeholder:
        paragraph.add_run(placeholder)

    end_run = paragraph.add_run()
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    end_run._r.append(end)


def _add_inline(paragraph: Any, text: str, *, qn: Any) -> None:
    """Добавить в параграф прогоны с инлайн-разметкой ``**b**``/``*i*``/``code``."""
    position = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > position:
            paragraph.add_run(text[position : match.start()])
        if match.group("bold") is not None:
            run = paragraph.add_run(match.group("bold"))
            run.bold = True
        elif match.group("italic") is not None:
            run = paragraph.add_run(match.group("italic"))
            run.italic = True
        else:
            run = paragraph.add_run(match.group("code"))
            _set_run_font(run, CODE_FONT, qn)
        position = match.end()
    if position < len(text):
        paragraph.add_run(text[position:])


def _accent_hex(template: Template) -> str:
    match = re.search(r"--accent:\s*#([0-9a-fA-F]{6})", template.css)
    return match.group(1).upper() if match else "1F4E79"


def render_docx(
    doc: Document,
    *,
    template: str | Template = "report",
    title: str = "",
    author: str = "",
    date: str = "",
    version: str = "",
    lang: str = "ru",
    font_path: Optional[str] = None,  # noqa: ARG001 — DOCX использует Calibri
) -> bytes:
    """Отрендерить документ в DOCX; вернуть ``bytes``."""
    del font_path  # DOCX-шрифт фиксирован (Calibri); TTF нужен только PDF
    rl = _load_docx()
    DocxDocument = rl["DocxDocument"]
    WD_ALIGN_PARAGRAPH = rl["WD_ALIGN_PARAGRAPH"]
    qn = rl["qn"]
    Cm = rl["Cm"]
    Pt = rl["Pt"]
    RGBColor = rl["RGBColor"]

    tpl = template if isinstance(template, Template) else get_template(template)
    language = (lang or "ru").strip().lower()
    if language not in _SUPPORTED_LANGS:
        raise DocumentError(
            f"неподдерживаемый язык: {lang} (ожидается {'|'.join(_SUPPORTED_LANGS)})"
        )
    labels = tpl.labels[language]
    tpl_title = tpl.title if language == "ru" else tpl.title_en
    doc_title = title or tpl.title
    accent = RGBColor.from_string(_accent_hex(tpl))

    document = DocxDocument()
    section = document.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(1.8)
    section.right_margin = Cm(1.8)
    section.top_margin = Cm(2.0)
    section.bottom_margin = Cm(2.2)

    normal = document.styles["Normal"]
    _set_style_font(normal, BODY_FONT, qn)
    normal.font.size = Pt(10.5)
    for name, size in (("Heading 1", 20), ("Heading 2", 15), ("Heading 3", 12.5)):
        style = document.styles[name]
        _set_style_font(style, BODY_FONT, qn)
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = accent

    # --- титульный лист -------------------------------------------------
    spacer = document.add_paragraph()
    spacer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    tpl_para = document.add_paragraph()
    tpl_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    tpl_run = tpl_para.add_run(tpl_title)
    tpl_run.font.size = Pt(11)
    tpl_run.font.color.rgb = RGBColor.from_string("5B6775")

    title_para = document.add_paragraph()
    title_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_run = title_para.add_run(doc_title)
    title_run.bold = True
    title_run.font.size = Pt(28)
    title_run.font.color.rgb = accent

    meta_lines = [
        (labels[key], value)
        for key, value in (("author", author), ("date", date), ("version", version))
        if value
    ]
    if meta_lines:
        document.add_paragraph()
    for label, value in meta_lines:
        meta_para = document.add_paragraph()
        meta_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        meta_para.add_run(f"{label}: {value}").font.size = Pt(11)

    document.add_page_break()

    # --- оглавление -----------------------------------------------------
    toc_heading = document.add_paragraph()
    toc_run = toc_heading.add_run(labels["toc"])
    toc_run.bold = True
    toc_run.font.size = Pt(16)
    toc_run.font.color.rgb = accent
    if language == "ru":
        hint = "Обновите оглавление в Word (F9): поле TOC проставит номера страниц."
        placeholder = "Оглавление будет собрано в Word после обновления поля."
    else:
        hint = "Update the table of contents in Word (F9) to fill page numbers."
        placeholder = "The table of contents will be built in Word after updating the field."
    hint_para = document.add_paragraph()
    hint_run = hint_para.add_run(hint)
    hint_run.italic = True
    hint_run.font.size = Pt(9.5)
    hint_run.font.color.rgb = RGBColor.from_string("5B6775")
    toc_para = document.add_paragraph()
    _add_field(toc_para, TOC_FIELD, placeholder, rl=rl)
    document.add_page_break()

    # --- содержимое -----------------------------------------------------
    numbered = list(_numbered_headings(doc))
    entries_by_heading = {id(heading): entry for heading, entry in numbered}

    for block in doc.blocks:
        if isinstance(block, Heading):
            entry = entries_by_heading.get(id(block))
            if entry is None:
                continue
            heading_text = f"{entry.number}. {strip_inline(block.text)}"
            level = min(max(entry.level, 1), 3)
            document.add_heading(heading_text, level=level)
        elif isinstance(block, Paragraph):
            paragraph = document.add_paragraph()
            _add_inline(paragraph, block.text, qn=qn)
        elif isinstance(block, ListBlock):
            style_name = "List Number" if block.ordered else "List Bullet"
            for item in block.items:
                paragraph = document.add_paragraph(style=style_name)
                _add_inline(paragraph, item, qn=qn)
        elif isinstance(block, TableBlock):
            rows = ([block.headers] if block.headers else []) + list(block.rows)
            if not rows:
                continue
            columns = max(len(row) for row in rows)
            table = document.add_table(rows=len(rows), cols=columns)
            table.style = "Table Grid"
            for row_index, row in enumerate(rows):
                for col_index in range(columns):
                    value = row[col_index] if col_index < len(row) else ""
                    cell = table.cell(row_index, col_index)
                    paragraph = cell.paragraphs[0]
                    if block.headers and row_index == 0:
                        run = paragraph.add_run(strip_inline(value))
                        run.bold = True
                    else:
                        _add_inline(paragraph, value, qn=qn)
        elif isinstance(block, CodeBlock):
            paragraph = document.add_paragraph()
            run = paragraph.add_run(block.text)
            _set_run_font(run, CODE_FONT, qn)
            run.font.size = Pt(9)

    # --- колонтитул с PAGE/NUMPAGES ------------------------------------
    footer = section.footer
    footer_para = (
        footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    )
    footer_para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    footer_para.add_run("Стр. " if language == "ru" else "Page ")
    _add_field(footer_para, "PAGE", "1", rl=rl)
    footer_para.add_run(" из " if language == "ru" else " of ")
    _add_field(footer_para, "NUMPAGES", "1", rl=rl)

    # --- свойства документа --------------------------------------------
    core = document.core_properties
    core.title = doc_title
    core.author = author
    core.subject = tpl_title

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()
