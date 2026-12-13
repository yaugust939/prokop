"""Тесты репортера трекера: формат строки и обновление статуса.

Регрессия 0.1.1: ``_build_line`` давал ``PP1`` (двойной префикс), из-за чего
``_TRACKER_LINE_RE`` не находил строку и ``update_task_line`` молча возвращал
``False`` — задачи навсегда оставались «в работе».
"""

from __future__ import annotations

from pathlib import Path

from prokop.orchestrator.reporter import (
    _TRACKER_LINE_RE,
    add_task_line,
    next_task_id,
    resolve_tracker,
    update_task_line,
)


def _tracker(tmp_path: Path) -> Path:
    return tmp_path / "tasks.md"


def test_add_task_line_uses_single_priority_prefix(tmp_path: Path) -> None:
    path = _tracker(tmp_path)
    task_id = add_task_line(
        tracker=path,
        status="~",
        priority="P1",
        executor="hermes",
        description="проверка формата",
        allow_local_ids=True,
    )
    text = path.read_text(encoding="utf-8")
    assert text == f"- [~] P1 · hermes · проверка формата (#{task_id})\n"
    assert "PP1" not in text


def test_update_task_line_finds_and_updates(tmp_path: Path) -> None:
    path = _tracker(tmp_path)
    task_id = add_task_line(
        tracker=path,
        status="~",
        priority="P0",
        executor="hermes",
        description="в работе",
        allow_local_ids=True,
    )
    assert update_task_line(tracker=path, task_id=task_id, status="x") is True
    line = path.read_text(encoding="utf-8").strip()
    assert line == f"- [x] P0 · hermes · в работе (#{task_id})"


def test_update_task_line_keeps_description_when_not_given(tmp_path: Path) -> None:
    path = _tracker(tmp_path)
    task_id = add_task_line(
        tracker=path,
        status="~",
        priority="P2",
        executor="договор",
        description="сверка",
        allow_local_ids=True,
    )
    assert update_task_line(tracker=path, task_id=task_id, status="!") is True
    assert "сверка" in path.read_text(encoding="utf-8")


def test_legacy_double_prefix_line_is_parsed_and_fixed(tmp_path: Path) -> None:
    """Исторические строки ``PP1`` должны читаться и переписываться в ``P1``."""
    path = _tracker(tmp_path)
    path.write_text("- [~] PP1 · orchestrator:agent · старое (#7)\n", encoding="utf-8")
    assert _TRACKER_LINE_RE.match("- [~] PP1 · x · y (#7)") is not None
    assert update_task_line(tracker=path, task_id=7, status="x") is True
    line = path.read_text(encoding="utf-8").strip()
    assert line == "- [x] P1 · orchestrator:agent · старое (#7)"


def test_priority_without_prefix_is_accepted(tmp_path: Path) -> None:
    path = _tracker(tmp_path)
    task_id = add_task_line(
        tracker=path,
        status=" ",
        priority="0",
        executor="hermes",
        description="без префикса",
        allow_local_ids=True,
    )
    assert f"- [ ] P0 · hermes · без префикса (#{task_id})" in path.read_text(encoding="utf-8")


def test_next_task_id_uses_max_plus_one(tmp_path: Path) -> None:
    path = _tracker(tmp_path)
    path.write_text("- [x] P1 · a · раз (#3)\n- [x] P2 · b · два (#9)\n", encoding="utf-8")
    assert next_task_id(path) == 10


def test_resolve_tracker_honours_env_override(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "custom.md"
    monkeypatch.setenv("PROKOP_TRACKER", str(override))
    assert resolve_tracker(None) == override
    assert resolve_tracker(str(tmp_path)) == override


def test_resolve_tracker_prefers_project_prokop_dir(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    (project / ".prokop").mkdir(parents=True)
    local = project / ".prokop" / "tasks.md"
    local.write_text("", encoding="utf-8")
    monkeypatch.setenv("PROKOP_TRACKER", str(tmp_path / "global.md"))
    assert resolve_tracker(str(project)) == local
