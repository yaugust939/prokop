"""Тесты HTML-рендера документов: HTML5, титульный лист, оглавление, экранирование.

Проверяются: полный HTML5 с ``meta charset="utf-8"`` и инлайн CSS шаблона,
``<section class="title-page">``, ``<nav class="toc">`` со ссылками ``#sec-...``,
нумерованные заголовки, списки/таблицы/код/инлайн, экранирование
пользовательского текста, кириллица, подписи RU/EN, отсутствие номеров
страниц в HTML, три шаблона и ошибка неизвестного шаблона.
"""

from __future__ import annotations

import pytest

from prokop.documents.model import DocumentError
from prokop.documents.parser import parse_markdown
from prokop.documents.render_html import render_html, render_inline
from prokop.documents.templates import TEMPLATES, get_template


def _ten_sections_markdown() -> str:
    parts = []
    for index in range(1, 11):
        parts.append(f"## Раздел {index}\n\nТекст раздела {index}.")
    return "\n\n".join(parts)


def test_templates_registry_has_three_templates_and_css():
    assert set(TEMPLATES) == {"report", "spec", "guide"}
    assert get_template("report").title == "Отчёт"
    assert get_template("spec").title == "ТЗ"
    assert get_template("guide").title == "Инструкция"
    for name, template in TEMPLATES.items():
        assert template.name == name
        assert set(template.labels) == {"ru", "en"}
        for lang in ("ru", "en"):
            for key in ("author", "date", "version", "toc"):
                assert template.labels[lang][key]
        css = template.css
        assert "A4" in css
        assert "@page" in css
        assert "margin" in css
        assert "font-family" in css
        assert "table" in css
        assert ".title-page" in css
        assert ".toc" in css
        assert ".doc-table" not in css  # стиль таблиц общий по тегу table
    # Шаблоны различаются акцентом.
    assert len({t.css for t in TEMPLATES.values()}) == 3


def test_get_unknown_template_raises_document_error():
    with pytest.raises(DocumentError) as excinfo:
        get_template("nope")
    assert "неизвестный шаблон" in str(excinfo.value)


def test_render_full_html5_with_ten_sections_and_toc_links():
    doc = parse_markdown(_ten_sections_markdown())
    html = render_html(
        doc,
        template="report",
        title="Годовой отчёт",
        author="Иван Иванов",
        date="15.12.2026",
        version="1.0",
        lang="ru",
    )
    assert html.startswith("<!DOCTYPE html>")
    assert '<html lang="ru">' in html
    assert '<meta charset="utf-8">' in html
    assert "<style>" in html and "</style>" in html
    assert "size: A4" in html
    assert '<section class="title-page">' in html
    assert '<nav class="toc">' in html
    assert '<h2 id="sec-1"' in html
    for index in range(1, 11):
        assert f'href="#sec-{index}"' in html
        assert f'id="sec-{index}"' in html
        assert f"{index}. Раздел {index}" in html
    assert "1. Раздел 1" in html
    assert "10. Раздел 10" in html
    # Титульный лист: название, автор, дата, версия и подписи.
    assert "Годовой отчёт" in html
    assert "Иван Иванов" in html
    assert "15.12.2026" in html
    assert "1.0" in html
    assert "Автор" in html
    assert "Дата" in html
    assert "Версия" in html
    assert "Оглавление" in html


def test_render_toc_links_match_heading_ids():
    doc = parse_markdown("# Oдин\n\n## Подраздел\n\n### Глубокий\n")
    html = render_html(doc, template="spec", title="ТЗ", lang="ru")
    for anchor in ("sec-1", "sec-1-1", "sec-1-1-1"):
        assert f'href="#{anchor}"' in html
        assert f'id="{anchor}"' in html


def test_render_lists_tables_code_and_inline():
    doc = parse_markdown(
        "# Содержание\n\n"
        "Абзац с **жирным**, *курсивом* и `кодом` и <опасным>.\n\n"
        "- пункт один\n- пункт два\n\n"
        "1. первый\n2. второй\n\n"
        "| Колонка A | Колонка B |\n|---|---|\n| ячейка 1 | **ячейка 2** |\n\n"
        "```\nx = 1 < 2\n```\n"
    )
    html = render_html(doc, template="guide", title="Инструкция", lang="ru")
    assert "<p>Абзац с <strong>жирным</strong>, <em>курсивом</em> и <code>кодом</code>" in html
    assert "&lt;опасным&gt;" in html
    assert "<ul>" in html and "<li>пункт один</li>" in html and "<li>пункт два</li>" in html
    assert "<ol>" in html and "<li>первый</li>" in html and "<li>второй</li>" in html
    assert "<table" in html and "<thead>" in html and "<tbody>" in html
    assert "<th>Колонка A</th>" in html
    assert "<td>ячейка 1</td>" in html
    assert "<td><strong>ячейка 2</strong></td>" in html
    assert "<pre><code>x = 1 &lt; 2</code></pre>" in html


def test_render_escapes_script_and_special_chars_everywhere():
    doc = parse_markdown(
        "# Заголовок <script>alert('h')</script>\n\n"
        "Текст <script>alert(1)</script> & \"кавычки\" 'апостроф' <img src=x onerror=alert(1)>\n\n"
        "| <b>H</b> | B |\n|---|---|\n| <i>x</i> | & |\n\n"
        "```\n<script>alert('code')</script>\n```\n"
    )
    html = render_html(
        doc,
        template="report",
        title="Отчёт <script>alert('title')</script>",
        author="Автор & <b>",
        date="<i>дата</i>",
        version="<u>1</u>",
        lang="ru",
    )
    assert "<script>" not in html
    assert "</script>" not in html
    assert "<img" not in html
    assert "<b>H</b>" not in html
    assert "<i>x</i>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;script&gt;alert(&#x27;title&#x27;)&lt;/script&gt;" in html
    assert "&amp;" in html
    assert "&lt;b&gt;H&lt;/b&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


def test_render_inline_escapes_inside_markup():
    html = render_inline("**<b>x</b>** и `<i>y</i>` и *a & b*")
    assert html == (
        "<strong>&lt;b&gt;x&lt;/b&gt;</strong> и "
        "<code>&lt;i&gt;y&lt;/i&gt;</code> и <em>a &amp; b</em>"
    )


def test_render_cyrillic_utf8_round_trip():
    doc = parse_markdown("# Отчёт о проверке\n\nПроверено: 10 разделов, таблица и список.\n")
    html = render_html(doc, template="report", title="Отчёт «Ёлка»", lang="ru")
    for text in ("Отчёт о проверке", "Проверено: 10 разделов", "Отчёт «Ёлка»"):
        assert text in html
    assert "Обязательно" not in html


def test_render_english_labels_and_template_title():
    doc = parse_markdown("# Section one\n\nBody text with **bold**.\n")
    html = render_html(
        doc,
        template="report",
        title="Annual report",
        author="John Doe",
        date="2026-12-15",
        version="2.0",
        lang="en",
    )
    assert '<html lang="en">' in html
    assert "Contents" in html
    assert "Author" in html
    assert "Date" in html
    assert "Version" in html
    assert "Report" in html
    assert "Оглавление" not in html
    assert "Автор" not in html
    assert "Section one" in html


def test_render_russian_labels_explicit():
    doc = parse_markdown("# Раздел\n\nТекст.\n")
    html = render_html(doc, template="spec", title="Техническое задание", lang="ru")
    assert "Оглавление" in html
    assert "ТЗ" in html
    assert "Contents" not in html


def test_render_rejects_unknown_language():
    doc = parse_markdown("# Раздел\n")
    with pytest.raises(DocumentError):
        render_html(doc, template="report", title="X", lang="de")


def test_render_accepts_template_object():
    doc = parse_markdown("# Раздел\n")
    template = get_template("guide")
    html = render_html(doc, template=template, title="Инструкция", lang="ru")
    assert 'class="template-guide"' in html
    assert "Инструкция" in html


def test_unknown_template_name_raises():
    doc = parse_markdown("# Раздел\n")
    with pytest.raises(DocumentError):
        render_html(doc, template="unknown", title="X", lang="ru")


def test_html_has_no_page_numbers():
    doc = parse_markdown("# Раздел\n\nТекст.\n")
    html = render_html(doc, template="report", title="Отчёт", lang="ru")
    lowered = html.lower()
    assert "page-number" not in lowered
    assert "page_num" not in lowered
    assert "стр." not in lowered
    assert "HTML has no page numbers" in html


def test_render_empty_title_uses_template_title_in_title_tag():
    doc = parse_markdown("# Раздел\n")
    html = render_html(doc, template="spec", title="", lang="ru")
    assert "<title>ТЗ</title>" in html
    assert '<h1 class="doc-title"></h1>' in html
