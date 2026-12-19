"""CLI резервных копий профиля: ``prokop backup create|verify|restore``."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from prokop.backup.profile import (
    BackupError,
    create_backup,
    restore_backup,
    verify_backup,
)
from prokop.cli.commands import EXIT_USAGE, CliError, Context, Result


def backup_create(ctx: Context, *, out: Optional[str] = None) -> Result:
    """Создать резервную копию домашнего каталога активного профиля."""
    if out:
        target = Path(out)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = Path.cwd() / f"backup-{ctx.profile}-{stamp}.zip"
    try:
        summary = create_backup(ctx.home, target, profile=ctx.profile)
    except BackupError as exc:
        raise CliError(str(exc), EXIT_USAGE) from None
    text = (
        f"Резервная копия создана: {summary['path']} "
        f"(файлов: {summary['files']}, байт: {summary['bytes']})"
    )
    return Result(data=summary, text=text)


def backup_verify(path: str) -> Result:
    """Проверить целостность резервной копии."""
    try:
        summary = verify_backup(path)
    except BackupError as exc:
        raise CliError(str(exc), EXIT_USAGE) from None
    text = (
        f"Копия корректна: {summary['path']} "
        f"(файлов: {summary['files']}, байт: {summary['bytes']}, "
        f"создана: {summary.get('created_at') or '—'})"
    )
    return Result(data=summary, text=text)


def backup_restore(ctx: Context, path: str, *, to: str) -> Result:
    """Восстановить копию в новый каталог (не поверх активного профиля)."""
    try:
        summary = restore_backup(path, to, active_home=ctx.home)
    except BackupError as exc:
        raise CliError(str(exc), EXIT_USAGE) from None
    text = (
        f"Восстановлено: {summary['dest']} "
        f"(файлов: {summary['files']}, байт: {summary['bytes']})"
    )
    return Result(data=summary, text=text)


__all__ = ["backup_create", "backup_restore", "backup_verify"]
