"""Резервное копирование профиля: ZIP с манифестом SHA-256.

Копируются регулярные файлы домашнего каталога профиля (без симлинков,
lock- и tmp-файлов). SQLite-базы (``*.db``) снимаются через API backup —
согласованно с WAL; не-SQLite или повреждённые ``*.db`` копируются как файл.
Восстановление идёт только в новый пустой каталог и никогда — поверх
активного профиля; после записи файлы сверяются с манифестом.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import quote

BACKUP_FORMAT = "prokop-profile-backup"
BACKUP_VERSION = 1
MANIFEST_NAME = "manifest.json"
FILES_PREFIX = "files/"
_CHUNK = 1024 * 1024
_SKIP_SUFFIXES = (".lock", ".tmp")
_SKIP_DB_COMPANIONS = ("-wal", "-shm")

#: Сколько секунд backup SQLite может не продвигаться (BUSY/LOCKED), прежде
#: чем вернуть BackupError, а не ждать вечно.
SQLITE_BACKUP_TIMEOUT_SECONDS = 2.0


class _BackupBusy(Exception):
    """SQLite backup не продвигается: база занята другим соединением."""


class BackupError(ValueError):
    """Резервная копия повреждена, неполна или недопустима."""


def _safe_relative(value: Any) -> PurePosixPath:
    """Проверить относительный путь внутри профиля (защита от zip-slip)."""
    if not isinstance(value, str) or not value.strip():
        raise BackupError("некорректный путь в манифесте: пустое значение")
    if "\\" in value or "\x00" in value:
        raise BackupError("некорректный путь в манифесте: разделитель или NUL")
    path = PurePosixPath(value)
    if path.is_absolute() or any(
        part in ("", ".", "..") or ":" in part for part in path.parts
    ):
        raise BackupError("некорректный путь в манифесте: выход за пределы профиля")
    return path


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_profile_files(root: Path, *, exclude: Optional[Path] = None):
    """Регулярные файлы профиля в детерминированном порядке (без симлинков)."""
    excluded = exclude.resolve() if exclude is not None else None
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            name for name in dirnames if not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            full = current / name
            if full.is_symlink() or not full.is_file():
                continue
            if name.endswith(_SKIP_SUFFIXES):
                continue
            if name.endswith(_SKIP_DB_COMPANIONS) and name[:-4].endswith(".db"):
                continue
            if excluded is not None and full.resolve() == excluded:
                continue
            yield full, full.relative_to(root).as_posix()


def _sqlite_snapshot(source: Path, staged: Path) -> None:
    """Согласованная копия SQLite (WAL); не-SQLite файл копируется как есть.

    API ``backup`` при ``SQLITE_BUSY/LOCKED`` повторяет попытки внутри C-кода,
    поэтому прогресс контролируется callback'ом: если ``remaining`` не
    уменьшается дольше :data:`SQLITE_BACKUP_TIMEOUT_SECONDS`, копирование
    прерывается и поднимается ``BackupError``.
    """
    try:
        uri = "file:" + quote(source.as_posix(), safe="/:") + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=0.2)
    except sqlite3.Error:
        shutil.copyfile(source, staged)
        return
    started = time.monotonic()
    state: dict[str, Any] = {"remaining": None, "activity": started}

    def progress(status: int, remaining: int, total: int) -> None:
        now = time.monotonic()
        if state["remaining"] != remaining:
            state["remaining"] = remaining
            state["activity"] = now
            return
        if now - state["activity"] > SQLITE_BACKUP_TIMEOUT_SECONDS:
            raise _BackupBusy(status)

    try:
        try:
            dst = sqlite3.connect(str(staged))
            try:
                src.backup(dst, pages=-1, progress=progress, sleep=0.05)
            finally:
                dst.close()
        except _BackupBusy as exc:
            raise BackupError(
                f"база занята во время копирования: {source.name}"
            ) from exc
        except sqlite3.Error as exc:
            message = str(exc).lower()
            if isinstance(exc, sqlite3.OperationalError) and (
                "locked" in message or "busy" in message
            ):
                raise BackupError(
                    f"база занята во время копирования: {source.name}"
                ) from exc
            try:
                staged.unlink()
            except OSError:
                pass
            shutil.copyfile(source, staged)
    finally:
        src.close()


def create_backup(
    profile_home: Path | str, out_path: Path | str, *, profile: str = ""
) -> dict[str, Any]:
    """Создать резервную копию домашнего каталога профиля в ZIP-файл."""
    root = Path(profile_home).expanduser().resolve()
    if not root.is_dir():
        raise BackupError("домашний каталог профиля не найден")
    out = Path(out_path).expanduser()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out_resolved = out.resolve()
    except OSError as exc:
        raise BackupError(
            f"не удалось создать каталог копии: {exc.__class__.__name__}"
        ) from exc
    files: list[dict[str, Any]] = []
    total = 0
    created_at = datetime.now().astimezone().isoformat(timespec="seconds")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(out.parent), prefix=".prokop-backup-", suffix=".zip.tmp"
    )
    os.close(fd)
    try:
        with zipfile.ZipFile(
            tmp_name, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
        ) as archive:
            with tempfile.TemporaryDirectory(prefix="prokop-backup-") as work:
                for full, rel in _iter_profile_files(root, exclude=out_resolved):
                    _safe_relative(rel)
                    if full.suffix.lower() == ".db":
                        staged = Path(work) / "snapshot.db"
                        _sqlite_snapshot(full, staged)
                        size = staged.stat().st_size
                        digest = _hash_file(staged)
                        archive.write(staged, FILES_PREFIX + rel)
                        staged.unlink()
                    else:
                        size = full.stat().st_size
                        digest = _hash_file(full)
                        archive.write(full, FILES_PREFIX + rel)
                    files.append({"path": rel, "size": size, "sha256": digest})
                    total += size
            manifest = {
                "format": BACKUP_FORMAT,
                "version": BACKUP_VERSION,
                "profile": profile,
                "created_at": created_at,
                "file_count": len(files),
                "total_bytes": total,
                "files": files,
            }
            archive.writestr(
                MANIFEST_NAME,
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        os.replace(tmp_name, out)
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(
            f"не удалось записать копию: {exc.__class__.__name__}"
        ) from exc
    except zipfile.BadZipFile as exc:  # pragma: no cover - защита от сбоя записи
        raise BackupError("не удалось сформировать архив копии") from exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return {
        "path": str(out),
        "profile": profile,
        "files": len(files),
        "bytes": total,
        "created_at": created_at,
    }


def _verify_archive(path: Path | str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Проверить архив и вернуть манифест и нормализованные записи файлов."""
    target = Path(path).expanduser()
    if not target.is_file():
        raise BackupError("файл резервной копии не найден")
    try:
        archive = zipfile.ZipFile(target, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise BackupError(
            f"повреждённый архив резервной копии: {exc.__class__.__name__}"
        ) from exc
    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise BackupError("в архиве есть дублирующиеся записи")
        try:
            raw = archive.read(MANIFEST_NAME)
        except KeyError as exc:
            raise BackupError("в архиве нет manifest.json") from exc
        except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
            raise BackupError(
                f"manifest.json не читается: {exc.__class__.__name__}"
            ) from exc
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise BackupError("manifest.json повреждён") from exc
        if not isinstance(manifest, dict):
            raise BackupError("manifest.json повреждён")
        if manifest.get("format") != BACKUP_FORMAT:
            raise BackupError("неизвестный формат резервной копии")
        if manifest.get("version") != BACKUP_VERSION:
            raise BackupError("неподдерживаемая версия резервной копии")
        raw_files = manifest.get("files")
        if not isinstance(raw_files, list):
            raise BackupError("manifest.json повреждён: нет списка файлов")
        entries: list[dict[str, Any]] = []
        expected_arc: set[str] = {MANIFEST_NAME}
        # Ключ без учёта регистра: иначе на Windows ``A.txt`` и ``a.txt``
        # затрут друг друга при восстановлении.
        seen: set[str] = set()
        total = 0
        for item in raw_files:
            if not isinstance(item, dict):
                raise BackupError("manifest.json повреждён: запись файла")
            rel = _safe_relative(item.get("path"))
            key = rel.as_posix().casefold()
            if key in seen:
                raise BackupError(
                    f"дублирующийся файл в манифесте: {rel.as_posix()}"
                )
            seen.add(key)
            size = item.get("size")
            digest = item.get("sha256")
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise BackupError(f"некорректный размер файла: {rel}")
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest.lower())
            ):
                raise BackupError(f"некорректная контрольная сумма: {rel}")
            arc = FILES_PREFIX + rel.as_posix()
            expected_arc.add(arc)
            try:
                info = archive.getinfo(arc)
            except KeyError as exc:
                raise BackupError(f"в архиве отсутствует файл: {rel}") from exc
            if info.file_size != size:
                raise BackupError(f"размер файла не совпадает: {rel}")
            hasher = hashlib.sha256()
            read = 0
            try:
                with archive.open(info) as handle:
                    for chunk in iter(lambda: handle.read(_CHUNK), b""):
                        read += len(chunk)
                        hasher.update(chunk)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise BackupError(
                    f"файл не читается ({rel}): {exc.__class__.__name__}"
                ) from exc
            if read != size or hasher.hexdigest() != digest.lower():
                raise BackupError(f"контрольная сумма не совпадает: {rel}")
            entries.append({"path": rel, "size": size, "sha256": digest.lower()})
            total += size
        extras = [name for name in names if name not in expected_arc]
        if extras:
            raise BackupError("в архиве есть лишние записи")
        declared_count = manifest.get("file_count")
        if isinstance(declared_count, bool) or declared_count != len(entries):
            raise BackupError("число файлов в манифесте не совпадает")
        declared_total = manifest.get("total_bytes")
        if isinstance(declared_total, bool) or declared_total != total:
            raise BackupError("итоговый размер в манифесте не совпадает")
    return manifest, entries


def verify_backup(path: Path | str) -> dict[str, Any]:
    """Проверить целостность резервной копии; вернуть сводку манифеста."""
    manifest, entries = _verify_archive(path)
    return {
        "path": str(Path(path).expanduser()),
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "profile": manifest.get("profile") or "",
        "created_at": manifest.get("created_at"),
        "files": len(entries),
        "bytes": sum(item["size"] for item in entries),
    }


def restore_backup(
    path: Path | str,
    dest: Path | str,
    *,
    active_home: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Проверить и восстановить копию в новый пустой каталог ``dest``."""
    manifest, entries = _verify_archive(path)
    dest_path = Path(dest).expanduser()
    try:
        dest_resolved = dest_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise BackupError("не удалось разрешить каталог восстановления") from exc
    if active_home is not None:
        try:
            active = Path(active_home).expanduser().resolve()
        except (OSError, RuntimeError):
            active = None
        if active is not None and (
            dest_resolved == active
            or active in dest_resolved.parents
            or dest_resolved in active.parents
        ):
            raise BackupError(
                "нельзя восстанавливать поверх или внутрь активного профиля: "
                "укажите новый каталог"
            )
    if dest_resolved.exists():
        if not dest_resolved.is_dir():
            raise BackupError("цель восстановления не является каталогом")
        try:
            if any(dest_resolved.iterdir()):
                raise BackupError("каталог восстановления не пуст")
        except OSError as exc:
            raise BackupError(
                f"каталог восстановления недоступен: {exc.__class__.__name__}"
            ) from exc
    try:
        dest_resolved.parent.mkdir(parents=True, exist_ok=True)
        work = Path(
            tempfile.mkdtemp(prefix=".prokop-restore-", dir=str(dest_resolved.parent))
        )
    except OSError as exc:
        raise BackupError(
            f"не удалось подготовить каталог восстановления: {exc.__class__.__name__}"
        ) from exc
    try:
        work_resolved = work.resolve()
        total = 0
        try:
            with zipfile.ZipFile(Path(path).expanduser(), "r") as archive:
                for item in entries:
                    rel = item["path"]
                    target = (work_resolved / rel).resolve()
                    if work_resolved not in target.parents:
                        raise BackupError(f"путь вне каталога восстановления: {rel}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(FILES_PREFIX + rel.as_posix()) as src:
                        # "xb": существующий файл (например, коллизия регистра)
                        # не перезаписывается молча.
                        with open(target, "xb") as out:
                            shutil.copyfileobj(src, out, _CHUNK)
                    if (
                        target.stat().st_size != item["size"]
                        or _hash_file(target) != item["sha256"]
                    ):
                        raise BackupError(f"файл восстановлен с расхождением: {rel}")
                    total += item["size"]
        except BackupError:
            raise
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            raise BackupError(
                f"ошибка восстановления: {exc.__class__.__name__}"
            ) from exc
        if dest_resolved.exists():
            try:
                dest_resolved.rmdir()
            except OSError as exc:
                raise BackupError(
                    f"каталог восстановления изменился: {exc.__class__.__name__}"
                ) from exc
        try:
            os.replace(str(work_resolved), str(dest_resolved))
        except OSError as exc:
            raise BackupError(
                f"не удалось перенести восстановленные файлы: {exc.__class__.__name__}"
            ) from exc
        work = None  # type: ignore[assignment]
    finally:
        if work is not None and work.exists():
            shutil.rmtree(work, ignore_errors=True)
    return {
        "dest": str(dest_resolved),
        "profile": manifest.get("profile") or "",
        "created_at": manifest.get("created_at"),
        "files": len(entries),
        "bytes": total,
    }
