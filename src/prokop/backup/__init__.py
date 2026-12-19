"""Резервные копии профиля PROKOP.

- :mod:`prokop.backup.profile` — создать ZIP-копию домашнего каталога профиля,
  проверить целостность по манифесту SHA-256 и восстановить в новый каталог.
"""

from prokop.backup.profile import (
    BACKUP_FORMAT,
    BACKUP_VERSION,
    MANIFEST_NAME,
    BackupError,
    create_backup,
    restore_backup,
    verify_backup,
)

__all__ = [
    "BACKUP_FORMAT",
    "BACKUP_VERSION",
    "MANIFEST_NAME",
    "BackupError",
    "create_backup",
    "restore_backup",
    "verify_backup",
]
