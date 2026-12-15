"""Шаблоны оформления документов: отчёт, ТЗ, инструкция.

Каждый шаблон задаёт название, подписи интерфейса на русском и английском
(титульный лист, оглавление, поля метаданных) и CSS для печати A4 и HTML:
поля страницы, шрифты, цвета, титульный лист, оглавление, таблицы и код.
"""

from __future__ import annotations

from dataclasses import dataclass

from prokop.documents.model import DocumentError


@dataclass(frozen=True)
class Template:
    """Описание шаблона документа."""

    name: str
    title: str
    title_en: str
    labels: dict[str, dict[str, str]]
    css: str


_COMMON_LABELS: dict[str, dict[str, str]] = {
    "ru": {
        "author": "Автор",
        "date": "Дата",
        "version": "Версия",
        "toc": "Оглавление",
    },
    "en": {
        "author": "Author",
        "date": "Date",
        "version": "Version",
        "toc": "Contents",
    },
}


def _css(accent: str, accent_soft: str, heading_font: str, body_font: str) -> str:
    return f"""@page {{
  size: A4;
  margin: 20mm 18mm 22mm 18mm;
}}
:root {{
  --accent: {accent};
  --accent-soft: {accent_soft};
  --text: #1c2430;
  --muted: #5b6775;
  --border: #c9d3dd;
  --bg-soft: #f4f7fa;
}}
html {{ font-size: 11pt; }}
body {{
  margin: 0;
  padding: 0;
  color: var(--text);
  font-family: {body_font};
  line-height: 1.5;
}}
h1, h2, h3, h4 {{
  color: var(--accent);
  font-family: {heading_font};
  line-height: 1.25;
  margin: 1.2em 0 0.5em;
}}
p {{ margin: 0 0 0.7em; }}
strong {{ font-weight: 700; }}
code {{
  font-family: "DejaVu Sans Mono", "Consolas", "Liberation Mono", monospace;
  font-size: 0.92em;
  background: var(--bg-soft);
  padding: 0.05em 0.25em;
  border-radius: 2px;
}}
pre {{
  background: var(--bg-soft);
  border-left: 3px solid var(--accent);
  padding: 10px 12px;
  overflow-x: auto;
  white-space: pre-wrap;
  page-break-inside: avoid;
}}
pre code {{ background: transparent; padding: 0; }}
.title-page {{
  page-break-after: always;
  text-align: center;
  padding: 45mm 10mm 0;
}}
.title-page .template-name {{
  color: var(--muted);
  letter-spacing: 0.12em;
  text-transform: uppercase;
  font-size: 10pt;
  margin-bottom: 12mm;
}}
.title-page .doc-title {{
  font-size: 24pt;
  color: var(--accent);
  margin: 0 0 14mm;
}}
.title-page .doc-meta {{
  display: inline-block;
  text-align: left;
  margin: 0 auto;
  border-top: 1px solid var(--border);
  padding-top: 6mm;
}}
.title-page .meta-row {{
  display: flex;
  gap: 8mm;
  margin: 0 0 2mm;
}}
.title-page .meta-row dt {{
  color: var(--muted);
  min-width: 28mm;
}}
.title-page .meta-row dd {{ margin: 0; }}
.toc {{
  page-break-after: always;
}}
.toc h2 {{
  color: var(--accent);
  font-size: 16pt;
  margin-bottom: 6mm;
}}
.toc ol {{
  list-style: none;
  margin: 0;
  padding: 0;
}}
.toc li {{ margin: 0 0 1.5mm; }}
.toc li.toc-level-2 {{ padding-left: 8mm; }}
.toc li.toc-level-3 {{ padding-left: 16mm; }}
.toc a {{ color: var(--text); text-decoration: none; }}
table {{
  border-collapse: collapse;
  width: 100%;
  margin: 0 0 1em;
  page-break-inside: avoid;
}}
th, td {{
  border: 1px solid var(--border);
  padding: 5px 8px;
  text-align: left;
  vertical-align: top;
}}
th {{
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 700;
}}
ul, ol {{ margin: 0 0 0.8em; padding-left: 1.4em; }}
li {{ margin: 0 0 0.3em; }}
blockquote {{
  margin: 0 0 0.8em;
  padding-left: 10px;
  border-left: 3px solid var(--border);
  color: var(--muted);
}}"""


_BODY_FONT = '"DejaVu Sans", "Segoe UI", "Liberation Sans", Arial, sans-serif'
_HEADING_FONT = '"DejaVu Sans", "Segoe UI", "Liberation Sans", Arial, sans-serif'


TEMPLATES: dict[str, Template] = {
    "report": Template(
        name="report",
        title="Отчёт",
        title_en="Report",
        labels={lang: dict(values) for lang, values in _COMMON_LABELS.items()},
        css=_css("#1f4e79", "#eaf1f8", _HEADING_FONT, _BODY_FONT),
    ),
    "spec": Template(
        name="spec",
        title="ТЗ",
        title_en="Specification",
        labels={lang: dict(values) for lang, values in _COMMON_LABELS.items()},
        css=_css("#2f5d3a", "#edf4ee", _HEADING_FONT, _BODY_FONT),
    ),
    "guide": Template(
        name="guide",
        title="Инструкция",
        title_en="Guide",
        labels={lang: dict(values) for lang, values in _COMMON_LABELS.items()},
        css=_css("#9a4a0f", "#fbf2e9", _HEADING_FONT, _BODY_FONT),
    ),
}


def get_template(name: str) -> Template:
    """Вернуть шаблон по имени или :class:`DocumentError` для неизвестного."""
    if not isinstance(name, str) or name not in TEMPLATES:
        known = ", ".join(sorted(TEMPLATES))
        raise DocumentError(f"неизвестный шаблон: {name} (доступны: {known})")
    return TEMPLATES[name]
