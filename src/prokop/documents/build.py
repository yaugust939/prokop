"""Сборка документа из Markdown в HTML/PDF/DOCX с записью на диск.

Единая точка :func:`build_document`:

- строгая валидация формата, языка, шаблона, markdown, заголовка и
  расширения ``out_path``;
- путь: относительный — от рабочего корня (``workspace_root()`` из
  :mod:`prokop.tools.command`); при ``restrict_to_workspace=True`` выход за
  корень запрещён; при ``restrict_to_workspace=False`` (CLI) действует
  политика путей профиля (``get_policy().check_path(..., mode="write")``);
- пустая дата → сегодняшняя в формате ``YYYY-MM-DD``;
- атомарная запись: временный файл в целевом каталоге + ``paths.replace_file``
  (перезапись разрешена, временный файл не остаётся);
- наружу выходит только :class:`DocumentError`.
"""

from __future__ import annotations

import datetime
import os
import tempfile
from pathlib import Path
from typing import Optional

from prokop import paths
from prokop.documents.model import BuildResult, DocumentError
from prokop.documents.parser import number_sections, parse_markdown
from prokop.documents.render_docx import render_docx
from prokop.documents.render_html import render_html
from prokop.documents.render_pdf import render_pdf
from prokop.documents.templates import Template, get_template
from prokop.security.policy import Decision, get_policy
from prokop.tools.command import workspace_root

SUPPORTED_FORMATS = ("html", "pdf", "docx")

#: Расширение файла для каждого формата.
FORMAT_EXTENSIONS = {"html": ".html", "pdf": ".pdf", "docx": ".docx"}

SUPPORTED_LANGS = ("ru", "en")


def _validate_format(fmt: object) -> str:
    if not isinstance(fmt, str) or fmt.strip().lower() not in SUPPORTED_FORMATS:
        raise DocumentError(
            f"неизвестный формат: {fmt} (доступны: {', '.join(SUPPORTED_FORMATS)})"
        )
    return fmt.strip().lower()


def _validate_lang(lang: object) -> str:
    if not isinstance(lang, str) or lang.strip().lower() not in SUPPORTED_LANGS:
        raise DocumentError(
            f"неподдерживаемый язык: {lang} (ожидается {'|'.join(SUPPORTED_LANGS)})"
        )
    return lang.strip().lower()


def _validate_out_path(out_path: object, fmt: str) -> Path:
    if out_path is None or not str(out_path).strip():
        raise DocumentError("не задан путь вывода")
    text = str(out_path)
    if "\x00" in text:
        raise DocumentError("путь вывода содержит недопустимый символ NUL")
    try:
        raw = Path(text).expanduser()
        actual = raw.suffix.lower()
    except (OSError, ValueError) as exc:
        raise DocumentError(f"недопустимый путь вывода: {exc}") from exc
    expected = FORMAT_EXTENSIONS[fmt]
    if actual != expected:
        raise DocumentError(
            f"расширение {actual or 'отсутствует'} не соответствует формату {fmt} "
            f"(ожидается {expected})"
        )
    return raw


def _resolve_out_path(raw: Path, *, restrict_to_workspace: bool, original: object) -> Path:
    root: Optional[Path] = None
    try:
        if restrict_to_workspace:
            root = workspace_root()
            target = raw if raw.is_absolute() else root / raw
        else:
            target = raw if raw.is_absolute() else Path.cwd() / raw
    except (OSError, ValueError) as exc:
        raise DocumentError(f"не удалось разрешить путь вывода: {original}: {exc}")
    try:
        resolved = target.resolve()
    except (OSError, ValueError) as exc:
        raise DocumentError(f"не удалось разрешить путь вывода: {original}: {exc}")
    if root is not None:
        if resolved != root and root not in resolved.parents:
            raise DocumentError(f"путь вывода вне рабочего пространства: {original}")
    decision = get_policy().check_path(str(resolved), mode="write")
    if decision.decision is Decision.DENY:
        raise DocumentError(f"запись запрещена политикой: {decision.reason}")
    try:
        if resolved.exists() and resolved.is_dir():
            raise DocumentError(f"путь вывода указывает на каталог: {original}")
    except (OSError, ValueError) as exc:
        raise DocumentError(f"не удалось проверить путь вывода: {original}: {exc}")
    return resolved


def _atomic_write(target: Path, data: bytes) -> None:
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        raise DocumentError(f"не удалось создать каталог {parent}: {exc}") from exc
    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(parent), prefix=".prokop-doc-", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        paths.replace_file(tmp_path, target)
        tmp_path = None
    except DocumentError:
        raise
    except (OSError, ValueError) as exc:
        raise DocumentError(f"не удалось записать документ {target}: {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except (OSError, ValueError):
                pass


def build_document(
    markdown: str,
    *,
    fmt: str,
    template: str | Template = "report",
    title: str,
    author: str = "",
    date: str = "",
    version: str = "",
    lang: str = "ru",
    out_path: str | Path,
    font_path: Optional[str] = None,
    restrict_to_workspace: bool = True,
) -> BuildResult:
    """Собрать документ из Markdown и записать файл; вернуть :class:`BuildResult`."""
    normalized_fmt = _validate_format(fmt)
    language = _validate_lang(lang)
    if isinstance(template, Template):
        tpl = template
    else:
        tpl = get_template(template)
    if not isinstance(markdown, str) or not markdown.strip():
        raise DocumentError("пустой документ")
    if not isinstance(title, str) or not title.strip():
        raise DocumentError("не задан заголовок документа")
    title_text = title.strip()
    author_text = "" if author is None else str(author)
    version_text = "" if version is None else str(version)
    if date is None or not str(date).strip():
        date_text = datetime.date.today().isoformat()
    else:
        date_text = str(date).strip()
    raw_path = _validate_out_path(out_path, normalized_fmt)
    resolved = _resolve_out_path(
        raw_path, restrict_to_workspace=bool(restrict_to_workspace), original=out_path
    )

    doc = parse_markdown(markdown)
    sections = len(number_sections(doc))
    pages: Optional[int] = None
    try:
        if normalized_fmt == "html":
            data = render_html(
                doc,
                template=tpl,
                title=title_text,
                author=author_text,
                date=date_text,
                version=version_text,
                lang=language,
            ).encode("utf-8")
        elif normalized_fmt == "pdf":
            data, pages = render_pdf(
                doc,
                template=tpl,
                title=title_text,
                author=author_text,
                date=date_text,
                version=version_text,
                lang=language,
                font_path=font_path,
            )
        else:
            data = render_docx(
                doc,
                template=tpl,
                title=title_text,
                author=author_text,
                date=date_text,
                version=version_text,
                lang=language,
                font_path=font_path,
            )
            pages = None
    except DocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 — наружу только DocumentError
        raise DocumentError(
            f"не удалось собрать документ ({normalized_fmt}): {exc}"
        ) from exc

    _atomic_write(resolved, data)
    return BuildResult(
        path=resolved,
        format=normalized_fmt,
        template=tpl.name,
        sections=sections,
        pages=pages,  # type: ignore[arg-type] — None для html/docx: число страниц неизвестно
        bytes=len(data),
    )
