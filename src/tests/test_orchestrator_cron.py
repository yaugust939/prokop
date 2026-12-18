"""Тесты связки «планировщик → оркестратор»: цель доставки ``opencode`` (W9-18).

Задание с промптом и целью ``opencode…`` не откладывается агенту: тик ставит
задачу в ``orchestrator/tasks.json``, поднимает воркер (в тестах — заглушка),
отчитывается в трекер (заглушка) и кладёт квитанцию в ``cron/outputs/``.
Ошибка постановки даёт вотчдог и ``blocked``, но тик не падает.

Реальный ``opencode`` не запускается: ``launch`` и ``report`` подменяются,
а ``worker.launch`` никогда не вызывается.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from prokop.cron.delivery import LocalDelivery, deliver_result, resolve_delivery
from prokop.cron.model import Job, new_job_id
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore
from prokop.cron.ticker import (
    NOTE_LAUNCH_FAILED,
    OrchestrationReceipt,
    Ticker,
    add_job,
    is_opencode_target,
)
from prokop.home import home_dir
from prokop.orchestrator import registry as reg
from prokop.orchestrator import reporter, tasks
from prokop.orchestrator.registry import Project


@pytest.fixture()
def store(home) -> JobStore:
    return JobStore(home)


def _job(
    store: JobStore,
    *,
    target: str = "opencode",
    prompt: str = "проверь git status",
    name: str = "крон-задача",
) -> Job:
    job = Job(
        id=new_job_id(),
        name=name,
        prompt=prompt,
        schedule=parse_schedule("каждые 1ч"),
        delivery_target=target,
    )
    return add_job(store, job)


def _tick(store: JobStore, home: Path, **kwargs) -> object:
    future = datetime.now() + timedelta(hours=2)
    return Ticker(store, home, now_fn=lambda: future, **kwargs).tick()


def _receipt(
    task_id: str = "t-1",
    project: str = "/tmp/proj",
    alias: str = "kladez",
    agent: str = "прокопий",
    pid: int = 4242,
) -> OrchestrationReceipt:
    return OrchestrationReceipt(
        task_id=task_id,
        project=project,
        alias=alias,
        agent=agent,
        pid=pid,
        launched=True,
    )


def _outputs(home: Path, job: Job) -> list[Path]:
    return sorted((home / "cron" / "outputs" / job.id).glob("*.txt"))


def _tasks_path(home: Path) -> Path:
    return Path(home) / "orchestrator" / "tasks.json"


# --- выбор ветки -----------------------------------------------------------


def test_is_opencode_target() -> None:
    assert is_opencode_target("opencode")
    assert is_opencode_target("opencode:kladez")
    assert is_opencode_target(" OpenCode/kladez ")
    assert not is_opencode_target("локально")
    assert not is_opencode_target("источник")
    assert not is_opencode_target(None)


def test_opencode_target_not_deferred_to_agent(store, home) -> None:
    """Задание с целью ``opencode`` не попадает в ``deferred_agent``."""
    job = _job(store)
    seen: list[str] = []

    def orchestrate(target_job: Job) -> OrchestrationReceipt:
        seen.append(target_job.id)
        return _receipt()

    result = _tick(store, home, orchestrate=orchestrate)

    assert seen == [job.id]
    assert job.id not in result.deferred_agent
    assert result.queued_orchestrate == [job.id]
    assert result.orchestrated == {job.id: "t-1"}
    assert result.errors == []


def test_local_target_still_defers(store, home) -> None:
    """Legacy prompt-only с обычной целью откладывается и НЕ теряет расписание."""
    job = _job(store, target="локально")
    original_next = job.next_run

    result = _tick(store, home, orchestrate=lambda _job: pytest.fail("не должно вызываться"))

    assert result.deferred_agent == [job.id]
    assert result.queued_orchestrate == []
    assert result.warnings, "предупреждение о legacy-задании должно быть видно"
    refreshed = store.get(job.id)
    assert refreshed.next_run == original_next
    assert refreshed.run_state == "idle"


def test_opencode_delivery_failure_retries_from_outbox(store, home, monkeypatch) -> None:
    """Сбой доставки квитанции не отменяет постановку и повторяется из outbox."""
    from prokop.cron import delivery as delivery_module
    from prokop.cron.delivery import DeliveryError

    job = _job(store)
    real_deliver = delivery_module.deliver_result

    def failing(job_arg, payload, *, home):
        raise DeliveryError("диск занят")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    result = _tick(
        store,
        home,
        orchestrate=lambda _job: _receipt(),
        launch=lambda task_id: 1,
        report=lambda **kwargs: None,
    )
    assert result.queued_orchestrate == [job.id]
    assert result.orchestrated == {job.id: "t-1"}
    assert job.id in result.delivery_errors
    assert job.id in result.delivery_pending
    assert not _outputs(home, job)
    assert store.get(job.id).run_state == "done"

    monkeypatch.setattr(delivery_module, "deliver_result", real_deliver)
    result2 = Ticker(
        store, home, now_fn=lambda: datetime.now() + timedelta(hours=2, minutes=5),
        orchestrate=lambda _job: pytest.fail("повторной постановки быть не должно"),
        report=lambda **kwargs: None,
    ).tick()
    assert result2.delivery_errors == []
    assert result2.delivery_pending == []
    outputs = _outputs(home, job)
    assert len(outputs) == 1
    assert "t-1" in outputs[0].read_text(encoding="utf-8")


# --- постановка настоящей задачи ------------------------------------------


def test_opencode_enqueues_task_with_project_tag(home, tmp_path) -> None:
    """Промпт + ``#project:<alias>`` → задача в tasks.json с проектом из реестра."""
    project_dir = tmp_path / "OBS_API_Kladez"
    project_dir.mkdir()
    reg.save(
        reg.Snapshot(
            projects=[
                Project(
                    path=reg.norm_path(project_dir),
                    alias="kladez",
                    name="OBS_API_Kladez",
                    project_id="p1",
                    default_agent="explore",
                )
            ],
            aliases={"kladez": reg.norm_path(project_dir)},
        )
    )

    profile_home = home_dir()
    store = JobStore(profile_home)
    job = _job(store, target="opencode:kladez", prompt="перечисли файлы")

    result = _tick(
        store,
        profile_home,
        launch=lambda task_id: 4242,
        report=lambda **kwargs: None,
    )

    stored = tasks.list(path=_tasks_path(profile_home))
    assert len(stored) == 1
    task = stored[0]
    assert result.queued_orchestrate == [job.id]
    assert result.orchestrated == {job.id: task.task_id}
    assert task.status == tasks.STATUS_QUEUED
    assert task.project == reg.norm_path(project_dir)
    assert task.agent == "explore", "агент берётся из default_agent проекта"
    prompt_text = tasks.prompt_path_for(task.task_id, path=_tasks_path(profile_home))
    assert "#project:kladez" in prompt_text.read_text(encoding="utf-8")
    assert "перечисли файлы" in prompt_text.read_text(encoding="utf-8")


def test_tag_not_duplicated_when_already_in_prompt(home) -> None:
    """Если тег уже в промпте, второй не дописывается."""
    profile_home = home_dir()
    store = JobStore(profile_home)
    _job(store, target="opencode:kladez", prompt="собери отчёт #project:ranxigs")

    _tick(store, profile_home, launch=lambda task_id: 1, report=lambda **kwargs: None)

    task = tasks.list(path=_tasks_path(profile_home))[0]
    prompt_text = tasks.prompt_path_for(task.task_id, path=_tasks_path(profile_home)).read_text(
        encoding="utf-8"
    )
    assert prompt_text.count("#project:") == 1
    assert "#project:ranxigs" in prompt_text


def test_receipt_written_to_outputs(store, home) -> None:
    """Квитанция тика лежит в ``cron/outputs/<job.id>/<stamp>.txt``."""
    job = _job(store)

    _tick(store, home, orchestrate=lambda _job: _receipt(), launch=lambda task_id: 1,
          report=lambda **kwargs: None)

    outputs = _outputs(home, job)
    assert len(outputs) == 1
    text = outputs[0].read_text(encoding="utf-8")
    assert "t-1" in text
    assert "/tmp/proj" in text
    assert "прокопий" in text
    assert "logs" in text and "t-1.ndjson" in text


# --- отчёт в трекер --------------------------------------------------------


def test_reporter_called_with_task_and_status(store, home) -> None:
    _job(store, name="ночной отчёт")
    calls: list[dict] = []

    def report(**kwargs) -> None:
        calls.append(kwargs)

    _tick(store, home, orchestrate=lambda _job: _receipt(), report=report)

    assert len(calls) == 1
    call = calls[0]
    assert call["status"] == reporter.STATUS_WAITING, "локальный маркер [ ], не 'waiting'"
    assert "t-1" in call["description"]
    assert "ночной отчёт" in call["description"]
    assert call["project"] == "/tmp/proj"
    assert call["executor"] == "прокопий"
    assert call["allow_local_ids"] is True


def test_default_reporter_writes_tracker_line(store, home, monkeypatch) -> None:
    """Без заглушки: строка о поставленной задаче появляется в трекере профиля."""
    for name in ("PROKOP_TRACKER_MODE", "PROKOP_TRACKER_READONLY", "PROKOP_TRACKER"):
        monkeypatch.delenv(name, raising=False)
    _job(store, name="строка в трекере")

    _tick(store, home, orchestrate=lambda _job: _receipt(), launch=lambda task_id: 1)

    tracker = home_dir() / "tasks.md"
    assert tracker.is_file(), "файловый трекер профиля должен получить строку"
    text = tracker.read_text(encoding="utf-8")
    assert "строка в трекере" in text
    assert "t-1" in text
    assert text.strip().startswith("- [ ]"), "ожидался маркер «ждёт», а не имя статуса"

    # Строка должна быть корректной для трекера: её можно обновить по id.
    assert reporter.update_task_line(tracker=tracker, task_id=1, status=reporter.STATUS_DONE)
    assert "- [x]" in tracker.read_text(encoding="utf-8")


def test_reporter_failure_does_not_break_tick(store, home) -> None:
    job = _job(store)

    def report(**kwargs) -> None:
        raise RuntimeError("трекер недоступен")

    result = _tick(store, home, orchestrate=lambda _job: _receipt(), report=report)

    assert result.queued_orchestrate == [job.id]
    assert result.errors == [], "сбой отчёта — не ошибка задания"
    assert len(_outputs(home, job)) == 1


# --- ошибки ----------------------------------------------------------------


def test_launch_failure_blocks_task_and_watchdog(home) -> None:
    """Воркер не поднялся → задача ``blocked``, вотчдог, тик жив."""
    profile_home = home_dir()
    store = JobStore(profile_home)
    job = _job(store, name="упавший запуск")

    def launch(task_id: str) -> int:
        raise OSError("интерпретатор недоступен")

    result = _tick(store, profile_home, launch=launch, report=lambda **kwargs: None)

    assert job.id in result.errors
    assert job.id not in result.queued_orchestrate

    stored = tasks.list(path=_tasks_path(profile_home))
    assert len(stored) == 1
    assert stored[0].status == tasks.STATUS_BLOCKED
    assert stored[0].note == NOTE_LAUNCH_FAILED

    outputs = _outputs(profile_home, job)
    assert len(outputs) == 1
    text = outputs[0].read_text(encoding="utf-8")
    assert "вотчдог" in text
    assert "воркер не запустился" in text

    refreshed = store.get(job.id)
    assert refreshed.error_count == 1
    assert refreshed.next_run is not None, "расписание не должно вставать"


def test_orchestrate_failure_is_watchdog(store, home) -> None:
    """Ошибка постановки в очередь → вотчдог, счётчик ошибок, без исключения."""
    job = _job(store, name="сломанная очередь")

    def orchestrate(_job: Job) -> OrchestrationReceipt:
        raise RuntimeError("очередь занята")

    result = _tick(store, home, orchestrate=orchestrate, report=lambda **kwargs: None)

    assert job.id in result.errors
    assert job.id not in result.queued_orchestrate
    outputs = _outputs(home, job)
    assert len(outputs) == 1
    text = outputs[0].read_text(encoding="utf-8")
    assert "вотчдог" in text and "очередь занята" in text
    assert store.get(job.id).error_count == 1
    assert store.get(job.id).next_run is not None


# --- доставка --------------------------------------------------------------


def test_resolve_delivery_opencode_is_local(tmp_path) -> None:
    assert isinstance(resolve_delivery("opencode"), LocalDelivery)
    assert isinstance(resolve_delivery("opencode:kladez"), LocalDelivery)
    assert isinstance(resolve_delivery("OpenCode/kladez"), LocalDelivery)

    job = Job(id="j1", name="x", prompt="p", delivery_target="opencode:kladez")
    path = deliver_result(job, "итог", home=tmp_path)
    assert path is not None
    assert Path(path).read_text(encoding="utf-8") == "итог"
    assert Path(path).parent == tmp_path / "cron" / "outputs" / "j1"
