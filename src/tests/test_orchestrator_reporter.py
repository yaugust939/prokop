"""Тесты режимов трекера (W9-09, W9-10).

Проверяются три режима (``off`` / ``file`` / ``mcp``), запрет записи в
read-only зеркало, отсутствие локальных id без явного флага и параллельная
запись из потоков. Сети наружу нет: MCP-трекер — стаб
``tests/fakes/fake_tracker_mcp.py`` на localhost.
"""

from __future__ import annotations

import socket
import threading
import urllib.error
import urllib.request
import json
from pathlib import Path

import pytest

from fakes.fake_tracker_mcp import FIRST_ID, FakeTracker
from prokop.orchestrator.reporter import (
    ENV_MODE,
    ENV_READONLY,
    ENV_TIMEOUT,
    ENV_TRACKER,
    ENV_URL,
    RESULT_BLOCKED,
    RESULT_SKIPPED,
    STATUS_BLOCKED,
    STATUS_DONE,
    TrackerError,
    _ID_SUFFIX_RE,
    _TRACKER_LINE_RE,
    _extract_id,
    add_task_line,
    from_tracker_status,
    report_task,
    to_tracker_status,
    tracker_mode,
)


@pytest.fixture(autouse=True)
def _isolated_tracker_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ни один тест не должен писать в настоящий ``~/.prokop/tasks.md``."""
    monkeypatch.setenv(ENV_TRACKER, str(tmp_path / "global-tasks.md"))
    for name in (ENV_MODE, ENV_READONLY, ENV_URL, ENV_TIMEOUT):
        monkeypatch.delenv(name, raising=False)
    yield


def _project(tmp_path: Path, *, tracker: bool = True) -> Path:
    project = tmp_path / "proj"
    (project / ".prokop").mkdir(parents=True, exist_ok=True)
    if tracker:
        (project / ".prokop" / "tasks.md").write_text("", encoding="utf-8")
    return project


def _tracker_file(project: Path) -> Path:
    return project / ".prokop" / "tasks.md"


def _lines(project: Path) -> list[str]:
    return _tracker_file(project).read_text(encoding="utf-8").splitlines()


# --- режим off -------------------------------------------------------------


def test_off_mode_writes_nothing(tmp_path: Path) -> None:
    project = _project(tmp_path, tracker=False)

    result = report_task(
        mode="off", project=str(project), description="конвейер", allow_local_ids=True
    )

    assert result.status == RESULT_SKIPPED
    assert result.ok is True
    assert result.task_id is None
    assert not _tracker_file(project).exists()
    assert not Path(str(tmp_path / "global-tasks.md")).exists()


def test_off_mode_does_not_touch_existing_file(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _tracker_file(project).write_text("- [x] P1 · старый · давно (#1)\n", encoding="utf-8")
    before = _tracker_file(project).read_text(encoding="utf-8")

    result = report_task(mode="off", project=str(project), description="конвейер")

    assert result.status == RESULT_SKIPPED
    assert _tracker_file(project).read_text(encoding="utf-8") == before


# --- режим file ------------------------------------------------------------


def test_file_mode_add_then_done(tmp_path: Path) -> None:
    project = _project(tmp_path)

    created = report_task(
        mode="file", project=str(project), description="конвейер", allow_local_ids=True
    )
    assert created.written is True
    assert created.task_id == 1
    assert _lines(project) == ["- [~] P1 · прокопий · конвейер (#1)"]

    done = report_task(
        mode="file",
        project=str(project),
        task_id=created.task_id,
        status=STATUS_DONE,
        description="конвейер",
    )
    assert done.written is True
    assert _lines(project) == ["- [x] P1 · прокопий · конвейер (#1)"]


def test_file_mode_blocked_status(tmp_path: Path) -> None:
    project = _project(tmp_path)
    created = report_task(
        mode="file", project=str(project), description="сломалось", allow_local_ids=True
    )

    blocked = report_task(
        mode="file",
        project=str(project),
        task_id=created.task_id,
        status=STATUS_BLOCKED,
        description="сломалось",
    )

    assert blocked.written is True
    assert _lines(project) == ["- [!] P1 · прокопий · сломалось (#1)"]


def test_file_mode_update_unknown_id_is_blocked(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _tracker_file(project).write_text("- [~] P1 · прокопий · живая (#1)\n", encoding="utf-8")
    before = _tracker_file(project).read_text(encoding="utf-8")

    result = report_task(
        mode="file", project=str(project), task_id=99, status=STATUS_DONE, description="нет такой"
    )

    assert result.status == RESULT_BLOCKED
    assert result.ok is False
    assert "99" in (result.reason or "")
    assert _tracker_file(project).read_text(encoding="utf-8") == before


# --- read-only зеркало -----------------------------------------------------


def test_readonly_refuses_file_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    _tracker_file(project).write_text("- [~] P1 · прокопий · в работе (#3)\n", encoding="utf-8")
    before = _tracker_file(project).read_text(encoding="utf-8")
    monkeypatch.setenv(ENV_READONLY, "1")

    created = report_task(
        mode="file", project=str(project), description="новая", allow_local_ids=True
    )
    updated = report_task(
        mode="file", project=str(project), task_id=3, status=STATUS_DONE, description="в работе"
    )

    assert created.status == RESULT_BLOCKED and updated.status == RESULT_BLOCKED
    assert ENV_READONLY in (created.reason or "")
    assert _tracker_file(project).read_text(encoding="utf-8") == before


def test_readonly_does_not_create_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, tracker=False)
    monkeypatch.setenv(ENV_READONLY, "1")

    result = report_task(
        mode="file", project=str(project), description="новая", allow_local_ids=True
    )

    assert result.status == RESULT_BLOCKED
    assert not _tracker_file(project).exists()


def test_readonly_blocks_mcp_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    monkeypatch.setenv(ENV_READONLY, "true")
    with FakeTracker() as tracker:
        result = report_task(mode="mcp", project=str(project), description="x", url=tracker.url)
        assert result.status == RESULT_BLOCKED
        assert tracker.methods == []


# --- режим mcp -------------------------------------------------------------


def test_mcp_mode_takes_id_from_tracker(tmp_path: Path) -> None:
    """id приходит от трекера; локальный max+1 (было бы 8) не считается."""
    project = _project(tmp_path)
    global_md = Path(str(tmp_path / "global-tasks.md"))
    global_md.write_text("- [x] P1 · старый · давно (#7)\n", encoding="utf-8")

    with FakeTracker() as tracker:
        result = report_task(
            mode="mcp", project=str(project), description="конвейер", url=tracker.url
        )
        assert result.written is True
        assert result.task_id == FIRST_ID
        assert result.task_id != 8  # max+1 по локальному файлу не применялся
        assert tracker.tools_called == ["task_add"]
        arguments = tracker.tool_arguments[0]
        assert arguments["description"] == "конвейер"
        assert arguments["status"] == "active"     # ~ → active
        assert arguments["priority"] == 1          # integer, не "1"
        assert isinstance(arguments["priority"], int)
        # Контракт MCP: оба типа в Accept и сессия из initialize.
        assert "application/json" in tracker.calls[0]["accept"]
        assert "text/event-stream" in tracker.calls[0]["accept"]
        assert tracker.methods[0] == "initialize"
        assert tracker.calls[-1]["session"] in tracker.sessions

    # Локальные трекеры не тронуты, id нигде не «додуман».
    assert global_md.read_text(encoding="utf-8") == "- [x] P1 · старый · давно (#7)\n"
    assert _tracker_file(project).read_text(encoding="utf-8") == ""


def test_mcp_mode_update_sends_task_id(tmp_path: Path) -> None:
    project = _project(tmp_path)
    with FakeTracker() as tracker:
        created = report_task(
            mode="mcp", project=str(project), description="конвейер", url=tracker.url
        )
        updated = report_task(
            mode="mcp",
            project=str(project),
            task_id=created.task_id,
            status=STATUS_DONE,
            url=tracker.url,
        )
        assert tracker.tools_called == ["task_add", "task_update"]
        assert tracker.tool_arguments[1]["task_id"] == created.task_id
        assert tracker.tool_arguments[1]["status"] == "done"
        assert updated.task_id == created.task_id
        assert updated.written is True


def test_mcp_mode_without_id_is_blocked(tmp_path: Path) -> None:
    project = _project(tmp_path)
    with FakeTracker("no_id") as tracker:
        result = report_task(
            mode="mcp", project=str(project), description="конвейер", url=tracker.url
        )

    assert result.status == RESULT_BLOCKED
    assert result.ok is False
    assert "id" in (result.reason or "")
    assert _tracker_file(project).read_text(encoding="utf-8") == ""


def test_mcp_mode_error_response_is_blocked(tmp_path: Path) -> None:
    project = _project(tmp_path)
    with FakeTracker("error") as tracker:
        result = report_task(
            mode="mcp", project=str(project), description="конвейер", url=tracker.url
        )

    assert result.status == RESULT_BLOCKED
    assert "трекер" in (result.reason or "")


def test_mcp_network_failure_returns_blocked(tmp_path: Path) -> None:
    """Оборванное соединение — результат blocked, а не исключение."""
    project = _project(tmp_path)
    with FakeTracker("drop") as tracker:
        result = report_task(
            mode="mcp", project=str(project), description="конвейер", url=tracker.url
        )

    assert result.status == RESULT_BLOCKED
    assert result.ok is False
    assert "недоступен" in (result.reason or "")


def test_mcp_unreachable_port_returns_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv(ENV_TIMEOUT, "1")

    result = report_task(
        mode="mcp",
        project=str(project),
        description="конвейер",
        url=f"http://127.0.0.1:{port}/s/fin-memory",
    )

    assert result.status == RESULT_BLOCKED
    assert "недоступен" in (result.reason or "")


def test_mcp_uses_url_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    with FakeTracker() as tracker:
        monkeypatch.setenv(ENV_URL, tracker.url)
        result = report_task(mode="mcp", project=str(project), description="из env")
        assert result.written is True
        assert result.task_id == FIRST_ID


# --- локальные id только по флагу ------------------------------------------


def test_file_mode_requires_explicit_local_ids(tmp_path: Path) -> None:
    project = _project(tmp_path)

    result = report_task(mode="file", project=str(project), description="без флага")

    assert result.status == RESULT_BLOCKED
    assert "allow_local_ids" in (result.reason or "")
    assert _tracker_file(project).read_text(encoding="utf-8") == ""


def test_add_task_line_refuses_local_id_without_flag(tmp_path: Path) -> None:
    global_md = Path(str(tmp_path / "global-tasks.md"))

    with pytest.raises(TrackerError):
        add_task_line(project=str(tmp_path / "proj"), description="без флага")

    assert not global_md.exists()


def test_add_task_line_requires_explicit_flag_even_with_tracker(tmp_path: Path) -> None:
    """Прямой вызов с явным файлом тоже требует ``allow_local_ids``."""
    path = tmp_path / "legacy.md"
    with pytest.raises(TrackerError):
        add_task_line(tracker=path, description="раз")
    assert not path.exists()

    assert add_task_line(tracker=path, description="раз", allow_local_ids=True) == 1
    assert add_task_line(tracker=path, description="два", allow_local_ids=True) == 2
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_duplicate_task_id_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path)
    report_task(mode="file", project=str(project), description="раз", allow_local_ids=True)

    result = report_task(
        mode="file",
        project=str(project),
        task_id=1,
        status=STATUS_DONE,
        description="раз",
    )
    assert result.written is True  # обновление существующей строки, не дубль
    assert len(_lines(project)) == 1

    with pytest.raises(TrackerError):
        add_task_line(tracker=_tracker_file(project), task_id=1, description="дубль")


# --- параллельная запись ---------------------------------------------------


def test_parallel_writes_keep_all_lines(tmp_path: Path) -> None:
    """N потоков под Barrier: ни одна строка не потеряна, id уникальны."""
    project = _project(tmp_path)
    threads_n, per_thread = 8, 4
    barrier = threading.Barrier(threads_n)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=15)
            for step in range(per_thread):
                report_task(
                    mode="file",
                    project=str(project),
                    description=f"поток{index}-шаг{step}",
                    allow_local_ids=True,
                )
        except BaseException as exc:  # noqa: BLE001 - нужен любой сбой потока
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    lines = _lines(project)
    assert len(lines) == threads_n * per_thread
    assert all(_TRACKER_LINE_RE.match(line) for line in lines)
    ids = [int(_ID_SUFFIX_RE.search(line).group("id")) for line in lines]
    assert len(set(ids)) == threads_n * per_thread
    assert sorted(ids) == list(range(1, threads_n * per_thread + 1))
    assert not list(_tracker_file(project).parent.glob("*.tmp"))


# --- режим из окружения ----------------------------------------------------


def test_mode_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MODE, "off")
    assert tracker_mode() == "off"
    monkeypatch.setenv(ENV_MODE, "mcp")
    assert tracker_mode() == "mcp"


def test_unknown_mode_is_error() -> None:
    with pytest.raises(TrackerError):
        tracker_mode("почти-файл")


# --- контракт живого MCP-трекера -------------------------------------------


def test_stub_rejects_request_without_sse_accept() -> None:
    """Стаб, как и живой сервер, отвечает 406 без обоих типов в Accept."""
    with FakeTracker() as tracker:
        request = urllib.request.Request(
            tracker.url,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=5)
        assert excinfo.value.code == 406
        body = excinfo.value.read().decode("utf-8")
        assert "text/event-stream" in body


def test_stub_rejects_tools_call_without_session() -> None:
    """Без ``Mcp-Session-Id`` инструмент не вызывается (HTTP 400)."""
    with FakeTracker() as tracker:
        request = urllib.request.Request(
            tracker.url,
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "task_add", "arguments": {"description": "x"}},
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=5)
        assert excinfo.value.code == 400
        assert "session" in excinfo.value.read().decode("utf-8").lower()


@pytest.mark.parametrize(
    ("local", "remote"),
    [(" ", "waiting"), ("~", "active"), ("x", "done"), ("!", "blocked")],
)
def test_status_mapping_to_tracker(
    tmp_path: Path, local: str, remote: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    with FakeTracker() as tracker:
        report_task(
            mode="mcp",
            project=str(project),
            description="конвейер",
            status=local,
            url=tracker.url,
        )
        assert tracker.tool_arguments[0]["status"] == remote

    # Обратный маппинг — для чтения ответов трекера.
    assert from_tracker_status(remote) == local
    assert to_tracker_status(f"[{local}]") == remote


def test_status_mapping_rejects_unknown() -> None:
    with pytest.raises(TrackerError):
        to_tracker_status("почти-готово")
    with pytest.raises(TrackerError):
        from_tracker_status("почти-готово")


def test_extract_id_from_tracker_reply_text() -> None:
    """Живой трекер отдаёт id текстом ``OK: #1733 …`` — его и берём."""
    reply = "OK: #1733 добавлена в «Активные» (трекер prokop): - [~] P1 · прокопий · G5 probe (#1733)"
    assert _extract_id(reply) == 1733
    assert _extract_id("ERROR: задача #999999 не найдена") == 999999


def test_global_tracker_follows_prokop_home_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Путь трекера считается от PROKOP_HOME/PROKOP_PROFILE, не от Path.home()."""
    from prokop import home as home_mod
    from prokop.orchestrator.reporter import global_tracker

    monkeypatch.delenv(ENV_TRACKER, raising=False)
    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "home"))
    try:
        monkeypatch.setenv(home_mod.ENV_PROFILE, "default")
        home_mod.reset_cache()
        assert global_tracker() == tmp_path / "home" / "tasks.md"

        monkeypatch.setenv(home_mod.ENV_PROFILE, "alt")
        home_mod.reset_cache()
        assert global_tracker() == tmp_path / "home" / "alt" / "tasks.md"
    finally:
        home_mod.reset_cache()


def test_mcp_update_unknown_task_is_blocked(tmp_path: Path) -> None:
    project = _project(tmp_path)
    with FakeTracker() as tracker:
        result = report_task(
            mode="mcp",
            project=str(project),
            task_id=999999,
            status=STATUS_DONE,
            url=tracker.url,
        )

    assert result.status == RESULT_BLOCKED
    assert "не найдена" in (result.reason or "")


# --- блокировка не взята: тело не выполняется ------------------------------


def test_locked_tracker_refuses_without_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prokop.orchestrator.reporter import locked_tracker

    monkeypatch.setattr("prokop.cron.store._FileLock.acquire", lambda self: False)
    executed: list[int] = []
    with pytest.raises(TrackerError) as excinfo:
        with locked_tracker(tmp_path / "tasks.md"):
            executed.append(1)

    assert "ACQUIRE_FAILED" in str(excinfo.value)
    assert executed == []


def test_report_task_returns_blocked_when_lock_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    monkeypatch.setattr("prokop.cron.store._FileLock.acquire", lambda self: False)

    result = report_task(
        mode="file", project=str(project), description="новая", allow_local_ids=True
    )

    assert result.status == RESULT_BLOCKED
    assert "ACQUIRE_FAILED" in (result.reason or "")
    assert _tracker_file(project).read_text(encoding="utf-8") == ""
