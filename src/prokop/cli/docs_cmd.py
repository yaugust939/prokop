"""CLI документов: подкоманды ``prokop docs build|templates``.

- ``docs build --input <file.md> --out <path> --format html|pdf|docx`` —
  собрать документ из Markdown-файла; ``--title`` по умолчанию — stem
  входного файла; путь вывода не ограничен рабочим пространством
  (``restrict_to_workspace=False``), но действует политика путей профиля
  (``get_policy().check_path(..., mode="write")``);
- ``docs templates [--json]`` — список шаблонов ``report``/``spec``/``guide``.

Коды возврата: ``0`` — успех, ``1`` — ошибка использования/формата/пути/
конфигурации/``DocumentError``. Сеть не используется.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from prokop.cli.commands import EXIT_USAGE, CliError, Context, Result
from prokop.documents.build import build_document
from prokop.documents.model import DocumentError
from prokop.documents.templates import TEMPLATES, get_template

#: Порядок шаблонов в выводе.
TEMPLATE_ORDER = ("report", "spec", "guide")


def _font_path_from_profile(home: Path) -> Optional[str]:
    """Прочитать ``documents.font_path`` из конфигурации профиля ``ctx.home``."""
    try:
        import yaml

        from prokop.config import config_path
    except Exception:  # pragma: no cover — PyYAML есть в зависимостях ядра
        return None
    path = config_path(Path(home))
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — битая конфигурация → код 1
        raise CliError(f"ошибка конфигурации: {exc}", EXIT_USAGE)
    if not isinstance(data, dict):
        return None
    section = data.get("documents")
    if not isinstance(section, dict):
        return None
    value = section.get("font_path")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def docs_templates(ctx: Context) -> Result:
    """Перечислить доступные шаблоны документов."""
    rows: list[dict[str, Any]] = []
    lines: list[str] = []
    for name in TEMPLATE_ORDER:
        template = TEMPLATES.get(name)
        if template is None:  # pragma: no cover — реестр шаблонов стабилен
            continue
        rows.append(
            {
                "name": name,
                "title": template.title,
                "title_en": template.title_en,
            }
        )
        lines.append(f"{name}\t{template.title}\t{template.title_en}")
    data = {"templates": rows, "count": len(rows)}
    text = "\n".join(lines) if lines else "Шаблоны не найдены."
    return Result(data=data, text=text)


def docs_build(
    ctx: Context,
    *,
    input_path: str,
    out_path: str,
    format: str,
    template: str = "report",
    title: Optional[str] = None,
    author: str = "",
    date: str = "",
    version: str = "",
    lang: str = "ru",
) -> Result:
    """Собрать документ из Markdown-файла в HTML/PDF/DOCX."""
    source = Path(input_path).expanduser()
    if not source.exists():
        raise CliError(f"файл не найден: {input_path}", EXIT_USAGE)
    if source.is_dir():
        raise CliError(f"указан каталог вместо файла: {input_path}", EXIT_USAGE)
    try:
        markdown = source.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise CliError(f"не удалось прочитать {input_path}: {exc}", EXIT_USAGE)
    title_text = (title or "").strip() or source.stem
    try:
        # Проверка шаблона заранее даёт понятное сообщение и для шаблонов,
        # переданных в обход argparse (choices).
        get_template(template)
        result = build_document(
            markdown,
            fmt=format,
            template=template,
            title=title_text,
            author=author or "",
            date=date or "",
            version=version or "",
            lang=lang,
            out_path=out_path,
            font_path=_font_path_from_profile(ctx.home),
            restrict_to_workspace=False,
        )
    except DocumentError as exc:
        raise CliError(str(exc), EXIT_USAGE)
    data = {
        "ok": True,
        "path": str(result.path),
        "format": result.format,
        "template": result.template,
        "sections": result.sections,
        "pages": result.pages,
        "bytes": result.bytes,
    }
    pages_text = str(result.pages) if result.pages is not None else "—"
    text = (
        f"Документ создан: {result.path} "
        f"[{result.format}, шаблон {result.template}, разделов {result.sections}, "
        f"страниц {pages_text}, байт {result.bytes}]"
    )
    return Result(data=data, text=text)
