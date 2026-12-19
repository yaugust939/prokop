"""Резервные копии профиля: create, verify, restore и защита от zip-slip."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from prokop.backup import (
    BACKUP_FORMAT,
    MANIFEST_NAME,
    BackupError,
    create_backup,
    restore_backup,
    verify_backup,
)
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_USAGE, main
from prokop.store.sessions import SessionStore


def _ctx(home: Path, profile: str = "test") -> Context:
    return Context(
        home=home,
        profile=profile,
        env={},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )


def _profile(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    store = SessionStore(home)
    store.create_session(session_id="sess-backup", source="cli")
    store.close()
    (home / "memory").mkdir(exist_ok=True)
    (home / "memory" / "notes.jsonl").write_text(
        '{"key":"город","value":"Отрадное"}\n', encoding="utf-8"
    )
    (home / "nested" / "deep").mkdir(parents=True, exist_ok=True)
    (home / "nested" / "deep" / "empty.bin").write_bytes(b"")
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.lock").write_text("lock", encoding="utf-8")
    (home / "cron" / "temp.tmp").write_text("tmp", encoding="utf-8")


def _snapshot(home: Path) -> dict[str, bytes]:
    return {
        path.relative_to(home).as_posix(): path.read_bytes()
        for path in home.rglob("*")
        if path.is_file() and not path.name.endswith((".lock", ".tmp", "-wal", "-shm"))
    }


def test_create_verify_restore_roundtrip(tmp_path):
    home = tmp_path / "profile"
    _profile(home)
    archive = tmp_path / "backup.zip"

    created = create_backup(home, archive, profile="test")
    assert created["files"] >= 3
    assert archive.is_file()
    assert not [p for p in tmp_path.glob(".prokop-backup-*")]

    manifest = json.loads(zipfile.ZipFile(archive).read(MANIFEST_NAME).decode("utf-8"))
    paths = [item["path"] for item in manifest["files"]]
    assert "state.db" in paths
    assert "memory/notes.jsonl" in paths
    assert "cron/jobs.lock" not in paths
    assert "cron/temp.tmp" not in paths
    assert not any(p.endswith(("-wal", "-shm")) for p in paths)

    summary = verify_backup(archive)
    assert summary["files"] == created["files"]
    assert summary["bytes"] == created["bytes"]
    assert summary["profile"] == "test"

    # Портим профиль и восстанавливаем копию в новый каталог.
    expected = _snapshot(home)
    restored_dir = tmp_path / "restored"
    (home / "memory" / "notes.jsonl").write_text("испорчено", encoding="utf-8")
    result = restore_backup(archive, restored_dir, active_home=home)
    assert result["files"] == created["files"]
    restored_files = _snapshot(restored_dir)
    assert set(restored_files) == set(expected)
    for name, data in expected.items():
        if name == "state.db":
            continue  # SQLite-снимок согласован, но байты файла могут отличаться
        assert restored_files[name] == data
    restored_store = SessionStore(restored_dir)
    assert [row["id"] for row in restored_store.list_sessions()] == ["sess-backup"]
    restored_store.close()
    assert (restored_dir / "memory" / "notes.jsonl").read_text(encoding="utf-8") == (
        '{"key":"город","value":"Отрадное"}\n'
    )
    assert (restored_dir / "nested" / "deep" / "empty.bin").read_bytes() == b""
    assert not (restored_dir / "cron" / "jobs.lock").exists()


def test_verify_detects_corrupted_payload(tmp_path):
    home = tmp_path / "profile"
    _profile(home)
    archive = tmp_path / "backup.zip"
    create_backup(home, archive)
    verify_backup(archive)

    tampered = tmp_path / "tampered.zip"
    with (
        zipfile.ZipFile(archive) as source,
        zipfile.ZipFile(tampered, "w", compression=zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename.endswith("notes.jsonl"):
                data = data.replace(
                    "Отрадное".encode("utf-8"), "Другое".encode("utf-8")
                )
            target.writestr(info.filename, data)

    with pytest.raises(BackupError) as excinfo:
        verify_backup(tampered)
    assert "контрольная сумма" in str(excinfo.value) or "размер" in str(excinfo.value)
    dest = tmp_path / "restored-bad"
    with pytest.raises(BackupError):
        restore_backup(tampered, dest)
    assert not dest.exists()
    assert not list(tmp_path.glob(".prokop-restore-*"))


def _crafted_archive(path: Path, entries: dict[str, bytes], manifest: dict) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        archive.writestr(MANIFEST_NAME, json.dumps(manifest))


def test_crafted_zip_slip_rejected(tmp_path):
    payload = b"evil"
    digest = __import__("hashlib").sha256(payload).hexdigest()
    archive = tmp_path / "slip.zip"
    _crafted_archive(
        archive,
        {"files/../evil.txt": payload},
        {
            "format": BACKUP_FORMAT,
            "version": 1,
            "profile": "test",
            "created_at": "2026-01-01T00:00:00+00:00",
            "file_count": 1,
            "total_bytes": len(payload),
            "files": [{"path": "../evil.txt", "size": len(payload), "sha256": digest}],
        },
    )
    with pytest.raises(BackupError):
        verify_backup(archive)
    dest = tmp_path / "out"
    with pytest.raises(BackupError):
        restore_backup(archive, dest)
    assert not (tmp_path / "evil.txt").exists()
    assert not dest.exists()


def test_extra_or_missing_entries_rejected(tmp_path):
    home = tmp_path / "profile"
    _profile(home)
    archive = tmp_path / "backup.zip"
    create_backup(home, archive)

    extra = tmp_path / "extra.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(extra, "w") as target:
        for info in source.infolist():
            target.writestr(info.filename, source.read(info.filename))
        target.writestr("files/stray.txt", b"x")
    with pytest.raises(BackupError):
        verify_backup(extra)

    missing = tmp_path / "missing.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(missing, "w") as target:
        for info in source.infolist():
            if info.filename == MANIFEST_NAME:
                manifest = json.loads(source.read(info.filename).decode("utf-8"))
                manifest["files"].append(
                    {"path": "ghost.txt", "size": 1, "sha256": "0" * 64}
                )
                target.writestr(info.filename, json.dumps(manifest))
            else:
                target.writestr(info.filename, source.read(info.filename))
    with pytest.raises(BackupError):
        verify_backup(missing)


def test_restore_refuses_nonempty_and_active_profile(tmp_path):
    home = tmp_path / "profile"
    _profile(home)
    archive = tmp_path / "backup.zip"
    create_backup(home, archive)

    with pytest.raises(BackupError) as excinfo:
        restore_backup(archive, home, active_home=home)
    assert "активного профиля" in str(excinfo.value)
    with pytest.raises(BackupError):
        restore_backup(archive, home / "subdir", active_home=home)

    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("не трогать", encoding="utf-8")
    with pytest.raises(BackupError) as excinfo:
        restore_backup(archive, occupied, active_home=home)
    assert "не пуст" in str(excinfo.value)
    assert (occupied / "keep.txt").read_text(encoding="utf-8") == "не трогать"

    empty = tmp_path / "empty"
    empty.mkdir()
    restored = restore_backup(archive, empty, active_home=home)
    assert restored["files"] >= 3
    assert (empty / "state.db").is_file()


def test_bad_archives_rejected(tmp_path):
    with pytest.raises(BackupError):
        verify_backup(tmp_path / "missing.zip")
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip")
    with pytest.raises(BackupError):
        verify_backup(broken)
    without_manifest = tmp_path / "no-manifest.zip"
    with zipfile.ZipFile(without_manifest, "w") as archive:
        archive.writestr("files/a.txt", b"x")
    with pytest.raises(BackupError):
        verify_backup(without_manifest)
    bad_version = tmp_path / "bad-version.zip"
    _crafted_archive(
        bad_version,
        {},
        {"format": BACKUP_FORMAT, "version": 99, "files": []},
    )
    with pytest.raises(BackupError) as excinfo:
        verify_backup(bad_version)
    assert "версия" in str(excinfo.value)


def test_cli_backup_create_verify_restore(tmp_path):
    home = tmp_path / "profile"
    _profile(home)
    archive = tmp_path / "cli-backup.zip"

    creator = _ctx(home)
    assert (
        main(["--json", "backup", "create", "--out", str(archive)], context=creator)
        == EXIT_OK
    )
    created = json.loads(creator.stdout.getvalue())
    assert created["path"] == str(archive)
    assert created["files"] >= 3
    assert archive.is_file()

    verifier = _ctx(home)
    assert (
        main(["--json", "backup", "verify", str(archive)], context=verifier) == EXIT_OK
    )
    verified = json.loads(verifier.stdout.getvalue())
    assert verified["files"] == created["files"]

    target = tmp_path / "restored-cli"
    restorer = _ctx(home)
    assert (
        main(
            ["--json", "backup", "restore", str(archive), "--to", str(target)],
            context=restorer,
        )
        == EXIT_OK
    )
    restored = json.loads(restorer.stdout.getvalue())
    assert restored["dest"] == str(target.resolve())
    assert (target / "memory" / "notes.jsonl").is_file()

    bad = _ctx(home)
    assert (
        main(["backup", "verify", str(tmp_path / "нет.zip")], context=bad) == EXIT_USAGE
    )
    assert "не найден" in bad.stderr.getvalue()

    active = _ctx(home)
    assert (
        main(["backup", "restore", str(archive), "--to", str(home)], context=active)
        == EXIT_USAGE
    )
    assert "активного профиля" in active.stderr.getvalue()

    assert main(["backup"], context=_ctx(home)) == EXIT_USAGE
