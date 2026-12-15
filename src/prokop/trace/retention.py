"""Ретеншн трасс: удаление по возрасту и размеру.

Вызывается только при включённой трассе; каталог ``traces/`` без него не
создаётся. Активный файл (переданный ``active_path``/``keep_path``/``active``
либо самый новый по ``mtime``) не удаляется. Ошибки удаления отдельных файлов
логируются и не прерывают ход.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from prokop.logging_setup import get_logger
from prokop.trace.config import (
    DEFAULT_MAX_MB,
    DEFAULT_RETENTION_DAYS,
)

log = get_logger("trace.retention")

_MB = 1024 * 1024


def _now_ts(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    try:
        return float(now)
    except (TypeError, ValueError):
        return time.time()


def _config_value(config: Any, name: str, default: Any) -> Any:
    if config is None:
        return default
    if isinstance(config, dict):
        value = config.get(name, default)
    else:
        value = getattr(config, name, default)
    return default if value is None else value


def _same_path(left: Path, right: Optional[Path]) -> bool:
    if right is None:
        return False
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def apply_retention(
    traces_dir: Path | str,
    config: Any = None,
    now: Any = None,
    *,
    active_path: Optional[Path | str] = None,
    keep_path: Optional[Path | str] = None,
    active: Optional[Path | str] = None,
    keep: Optional[Path | str] = None,
    active_file: Optional[Path | str] = None,
    active_paths: Optional[Iterable[Path | str]] = None,
    keep_paths: Optional[Iterable[Path | str]] = None,
) -> list[Path]:
    """Удалить старые/лишние трассы; вернуть список удалённых файлов.

    - файлы старше ``config.retention_days`` (по умолчанию 30) удаляются;
    - если суммарный размер больше ``config.max_mb`` (по умолчанию 500 МБ),
      удаляются самые старые файлы, пока сумма не уложится в лимит;
    - активные файлы не затрагиваются: защищаются все переданные пути
      (``active_path``/``active_paths``/``keep_*``); если ни один путь не
      передан явно — защищается самый новый по ``mtime`` файл.
    """
    directory = Path(traces_dir)
    if not directory.exists() or not directory.is_dir():
        return []

    retention_days = float(_config_value(config, "retention_days", DEFAULT_RETENTION_DAYS))
    max_mb = float(_config_value(config, "max_mb", DEFAULT_MAX_MB))
    now_ts = _now_ts(now)

    candidates = [item for item in directory.iterdir() if item.is_file()]
    if not candidates:
        return []

    def stat_of(path: Path) -> Optional[os.stat_result]:
        try:
            return path.stat()
        except OSError:
            return None

    protected: list[Path] = []
    explicit_protection = (
        active_paths is not None or keep_paths is not None
    )
    for raw in (active_path, keep_path, active, keep, active_file):
        if raw is not None:
            explicit_protection = True
            protected.append(Path(raw))
    for group in (active_paths, keep_paths):
        if group is None:
            continue
        for raw in group:
            if raw is not None:
                protected.append(Path(raw))
    if not explicit_protection:
        # Активный файл обычно самый свежий — не трогаем его по умолчанию.
        newest: Optional[tuple[float, str, Path]] = None
        for item in candidates:
            st = stat_of(item)
            if st is None:
                continue
            key = (st.st_mtime, item.name, item)
            if newest is None or key > newest:
                newest = key
        if newest is not None:
            protected.append(newest[2])

    def is_protected(path: Path) -> bool:
        return any(_same_path(path, item) for item in protected)

    deleted: list[Path] = []

    def remove(path: Path) -> bool:
        try:
            path.unlink()
        except OSError as exc:
            log.warning("trace retention: не удалось удалить %s: %s", path, exc)
            return False
        deleted.append(path)
        return True

    # 1) Возраст.
    max_age = retention_days * 86400.0
    remaining: list[Path] = []
    for item in candidates:
        if is_protected(item):
            remaining.append(item)
            continue
        st = stat_of(item)
        if st is None:
            continue
        if now_ts - st.st_mtime > max_age:
            if not remove(item):
                remaining.append(item)
        else:
            remaining.append(item)

    # 2) Размер: удаляем самые старые, кроме активного.
    if max_mb > 0:
        max_bytes = max_mb * _MB
        entries: list[tuple[float, str, int, Path]] = []
        total = 0
        for item in remaining:
            if not item.exists():
                continue
            st = stat_of(item)
            if st is None:
                continue
            total += st.st_size
            entries.append((st.st_mtime, item.name, st.st_size, item))
        if total > max_bytes:
            entries.sort(key=lambda row: (row[0], row[1]))
            for _mtime, _name, size, item in entries:
                if total <= max_bytes:
                    break
                if is_protected(item):
                    continue
                if remove(item):
                    total -= size

    return deleted


__all__ = ["apply_retention"]
