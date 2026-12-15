"""Поиск TTF-шрифта с кириллицей для PDF-экспорта.

Порядок кандидатов:

1. явный ``font_path`` (аргумент вызова);
2. ``documents.font_path`` из конфигурации активного профиля;
3. ``C:\\Windows\\Fonts\\DejaVuSans.ttf`` (+ ``DejaVuSans-Bold.ttf``);
4. ``C:\\Windows\\Fonts\\arial.ttf`` (+ ``arialbd.ttf``);
5. ``/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf`` (+ Bold);
6. ``/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf`` (+ Bold);
7. ``/Library/Fonts/Arial.ttf`` (+ ``Arial Bold.ttf``).

Если ни один регулярный шрифт не найден — :class:`DocumentError` с
подсказкой задать ``documents.font_path``. Жирный шрифт необязателен:
отсутствие жирного варианта не ошибка.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from prokop.documents.model import DocumentError

#: Сообщение, когда шрифт не найден нигде.
FONT_NOT_FOUND_MESSAGE = (
    "не найден TTF-шрифт с кириллицей: задайте documents.font_path"
)

#: Кандидаты (регулярный, жирный) в порядке приоритета платформ.
FONT_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("C:/Windows/Fonts/DejaVuSans.ttf", "C:/Windows/Fonts/DejaVuSans-Bold.ttf"),
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ),
    (
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ),
    ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf"),
)


@dataclass(frozen=True)
class FontPaths:
    """Пути к TTF-шрифтам документа (жирный может отсутствовать)."""

    regular: Path
    bold: Optional[Path] = None


def _configured_font_path() -> Optional[str]:
    """Прочитать ``documents.font_path`` из конфигурации профиля (если есть)."""
    try:
        import yaml

        from prokop.config import config_path
        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            return None
        section = data.get("documents")
        if not isinstance(section, dict):
            return None
        value = section.get("font_path")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except Exception:  # noqa: BLE001 — конфигурация недоступна: идём по кандидатам
        return None
    return None


def _pair_for(path: Path, bold_hint: Optional[Path]) -> FontPaths:
    bold = bold_hint if bold_hint is not None and bold_hint.is_file() else None
    return FontPaths(regular=path, bold=bold)


def _from_regular(path: Path, bold_hint: Optional[str]) -> Optional[FontPaths]:
    if not path.is_file():
        return None
    hint = Path(bold_hint) if bold_hint else None
    return _pair_for(path, hint)


def _resolve_explicit(raw: str) -> FontPaths:
    path = Path(raw).expanduser()
    if path.is_dir():
        for name, bold_name in (("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"), ("arial.ttf", "arialbd.ttf")):
            candidate = path / name
            if candidate.is_file():
                return _pair_for(candidate, path / bold_name)
        raise DocumentError(
            f"не найден TTF-шрифт с кириллицей: {raw} (задайте documents.font_path)"
        )
    if not path.is_file():
        raise DocumentError(
            f"не найден TTF-шрифт с кириллицей: {raw} (задайте documents.font_path)"
        )
    bold_candidates = (
        path.with_name(path.stem + "-Bold.ttf"),
        path.with_name(path.stem + "bd.ttf"),
        path.with_name(path.stem + " Bold.ttf"),
    )
    bold: Optional[Path] = None
    for candidate in bold_candidates:
        if candidate.is_file():
            bold = candidate
            break
    return FontPaths(regular=path, bold=bold)


def find_font(font_path: Optional[str] = None) -> FontPaths:
    """Найти TTF-шрифт с кириллицей по порядку кандидатов."""
    if font_path:
        return _resolve_explicit(str(font_path))
    configured = _configured_font_path()
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return _resolve_explicit(str(path))
    for regular_text, bold_text in FONT_CANDIDATES:
        found = _from_regular(Path(regular_text), bold_text)
        if found is not None:
            return found
    raise DocumentError(FONT_NOT_FOUND_MESSAGE)
