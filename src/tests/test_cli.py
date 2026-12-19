"""Тесты командной строки `prokop`.

Сеть и ключи модели не используются: транспорт и цикл хода подменяются
фейками через поля-фабрики :class:`prokop.cli.commands.Context`.
"""

from __future__ import annotations

import io
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, CliError, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.cron.store import JobStore
from prokop.memory.store import SCHEMA_VERSION


# --- вспомогательное ------------------------------------------------------


@dataclass
class FakeTurnResult:
    """Минимальный результат хода для фейкового цикла."""

    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    wall_s: float = 0.0

    def __post_init__(self) -> None:
        if self.messages is None:
            self.messages = []


class FakeTransport:
    """Транспорт-заглушка (закрывается без сети)."""

    def __init__(self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0) -> None:
        self.profile = profile
        self.api_key = api_key
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeTurn:
    """Цикл хода-заглушка: эхо запроса."""

    last_history: Any = None
    last_kwargs: Any = None
    fail_with: Optional[str] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        FakeTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> FakeTurnResult:
        FakeTurn.last_history = self.kwargs.get("history")
        if FakeTurn.fail_with:
            return FakeTurnResult(failed=True, error=FakeTurn.fail_with, completed=False)
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=[{"role": "user", "content": prompt}],
            tokens_in=11,
            tokens_out=22,
            tool_calls=2,
            wall_s=0.25,
        )


def fake_config_loader(home: Path) -> Config:
    config = Config()
    config.model.provider = "deepseek"
    config.model.model = "deepseek-chat"
    return config


def make_ctx(
    tmp_path: Path,
    *,
    stdin_text: str = "",
    env: Optional[dict[str, str]] = None,
    **overrides: Any,
) -> Context:
    """Контекст с временным профилем, подменёнными потоками и фабриками."""
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(stdin_text),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=fake_config_loader,
        transport_factory=FakeTransport,
        turn_factory=FakeTurn,
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


@pytest.fixture(autouse=True)
def _reset_fakes():
    FakeTurn.fail_with = None
    FakeTurn.last_history = None
    FakeTurn.last_kwargs = None
    yield
    FakeTurn.fail_with = None
    FakeTurn.last_history = None
    FakeTurn.last_kwargs = None


# --- каркас: версия, справка, разбор аргументов ---------------------------


def test_version_returns_zero(tmp_path):
    assert main(["--version"]) == EXIT_OK


def test_help_without_arguments(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main([], context=ctx) == EXIT_OK
    assert "usage: prokop" in out(ctx)
    assert "sessions" in out(ctx)


def test_unknown_command_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["nope"], context=ctx) == EXIT_USAGE
    assert "ошибка" in err(ctx)


def test_missing_required_argument_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["sessions", "show"], context=ctx) == EXIT_USAGE
    assert "session_id" in err(ctx)


def test_missing_subcommand_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["sessions"], context=ctx) == EXIT_USAGE
    assert "укажите подкоманду" in err(ctx)


def test_console_script_is_declared():
    pyproject = Path(commands.__file__).resolve().parents[2] / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    assert "[project.scripts]" in text
    assert 'prokop = "prokop.cli.main:main"' in text


# --- форматы вывода -------------------------------------------------------


def test_json_output_is_valid_and_keeps_cyrillic(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["cron", "add", "--name", "проверка", "--schedule", "каждые 2ч",
                 "--prompt", "скажи привет", "--target", "opencode"], context=ctx) == EXIT_OK

    ctx2 = make_ctx(tmp_path, env={})
    assert main(["--json", "cron", "list"], context=ctx2) == EXIT_OK
    payload = json.loads(out(ctx2))
    assert payload["count"] == 1
    assert payload["jobs"][0]["name"] == "проверка"
    assert "проверка" in out(ctx2), "кириллица не должна экранироваться"
    assert "\\u" not in out(ctx2)


def test_json_flag_works_after_subcommand(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["providers", "list", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert any(p["name"] == "deepseek" for p in payload["providers"])


def test_text_mode_is_default(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["providers", "list"], context=ctx) == EXIT_OK
    assert "deepseek" in out(ctx)
    with pytest.raises(json.JSONDecodeError):
        json.loads(out(ctx))


# --- локальные команды (без сети и ключа) ---------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor"],
        ["config", "show"],
        ["sessions", "list"],
        ["skills", "list"],
        ["providers", "list"],
        ["models", "list"],
        ["usage"],
        ["cron", "list"],
        ["cron", "tick"],
        ["gateway", "status"],
    ],
)
def test_local_commands_work_without_key(tmp_path, argv):
    ctx = make_ctx(tmp_path, env={})
    assert main(argv, context=ctx) == EXIT_OK, err(ctx)


def test_config_show_reports_profile(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["config", "show"], context=ctx) == EXIT_OK
    assert str(tmp_path / "home") in out(ctx)
    assert "test" in out(ctx)


def test_doctor_reports_checks(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "python" in out(ctx)
    assert "профиль" in out(ctx)


def test_doctor_reports_memory_provider_and_size(tmp_path):
    """doctor показывает провайдера памяти, путь файла и его размер."""
    memory_dir = tmp_path / "home" / "memory"
    memory_dir.mkdir(parents=True)
    memory_file = memory_dir / "memory.jsonl"
    memory_file.write_text(
        '{"kind": "fact", "key": "стек", "value": "Python"}\n', encoding="utf-8"
    )

    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "память" in text
    assert "file" in text
    assert str(memory_file) in text
    assert "Б" in text  # размер файла в байтах
    assert "отключить: memory.provider: builtin" in text


def test_doctor_warns_unknown_memory_provider(tmp_path):
    def loader(home: Path) -> Config:
        config = Config()
        config.memory.provider = "нет-такого"
        return config

    ctx = make_ctx(tmp_path, config_loader=loader)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "неизвестен" in out(ctx)


def test_doctor_survives_unreadable_memory_file(tmp_path, monkeypatch):
    """Ошибка stat файла памяти не роняет doctor: размер помечается недоступным."""
    memory_dir = tmp_path / "home" / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "memory.jsonl").write_text('{"kind": "fact"}\n', encoding="utf-8")

    real_stat = Path.stat

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "memory.jsonl":
            raise OSError("нет доступа")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "размер недоступен" in out(ctx)


def test_doctor_reports_state_db(tmp_path):
    """doctor: чек «база» показывает путь state.db и версию схемы."""
    from prokop.store.sessions import SessionStore

    store = SessionStore(tmp_path / "home")
    store.create_session()
    store.close()

    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "state.db" in text
    assert "user_version=2" in text


def test_doctor_warns_about_legacy_sessions_db(tmp_path):
    """Оставшийся sessions.db — предупреждение в чеке «база», не ошибка запуска."""
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "sessions.db").write_text("legacy", encoding="utf-8")

    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "sessions.db" in out(ctx)
    assert "предупреждение" in out(ctx)


def test_doctor_reports_memory_index(tmp_path):
    """doctor: чек «память» показывает memory.db, записи, версию схемы и режим."""
    import asyncio

    from prokop.memory.file_provider import FileMemoryProvider

    home = tmp_path / "home"
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"kind": "fact", "key": "стек", "value": "Python"}\n', encoding="utf-8"
    )
    provider = FileMemoryProvider(home)
    asyncio.run(provider.prefetch("стек"))
    asyncio.run(provider.shutdown())

    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "memory.db" in text
    assert f"schema_version={SCHEMA_VERSION}" in text
    assert "режим index" in text


# --- doctor: выбранный бэкенд и Docker ------------------------------------


def _docker_backends(**docker: Any) -> dict[str, Any]:
    return {"type": "docker", "enabled": True, "docker": docker}


def test_doctor_reports_local_backend(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "OK docker: не выбран (backends.type: local)" in out(ctx)


def test_doctor_warns_when_docker_cli_missing(tmp_path):
    config = Config()
    config.backends = _docker_backends()
    ctx = make_ctx(tmp_path, config_loader=lambda home: config, env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "-- docker: предупреждение: Docker выбран, но CLI не найден" in text


def test_doctor_warns_when_docker_disabled(tmp_path):
    config = Config()
    config.backends = {"type": "docker", "enabled": False}
    ctx = make_ctx(tmp_path, config_loader=lambda home: config, env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "-- docker: предупреждение: Docker выбран, но выключен" in out(ctx)


def test_doctor_probe_does_not_hang_on_silent_cli(tmp_path):
    """Проба демона ограничена по времени: молчащий фейк не вешает doctor."""
    sleeper = tmp_path / "docker_sleep.py"
    sleeper.write_text("import time\n\ntime.sleep(60)\n", encoding="utf-8")
    config = Config()
    config.backends = _docker_backends(docker_bin=[sys.executable, str(sleeper)])
    ctx = make_ctx(tmp_path, config_loader=lambda home: config, env={"PATH": ""})

    started = time.monotonic()
    assert main(["doctor"], context=ctx) == EXIT_OK
    elapsed = time.monotonic() - started

    assert elapsed < 15
    assert "не ответил за 3 с" in out(ctx)


def test_doctor_reports_ready_docker(tmp_path):
    fake = tmp_path / "docker_ok.py"
    fake.write_text("print('27.0.0')\n", encoding="utf-8")
    config = Config()
    config.backends = _docker_backends(docker_bin=[sys.executable, str(fake)])
    ctx = make_ctx(tmp_path, config_loader=lambda home: config, env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "OK docker:" in text
    assert "демон 27.0.0" in text
    assert "уровень workspace" in text


def test_doctor_warns_about_scalar_backends_section(tmp_path):
    """Скаляр вместо секции не считается локальным режимом."""
    config = Config()
    config.backends = "docker"  # type: ignore[assignment]
    ctx = make_ctx(tmp_path, config_loader=lambda home: config, env={"PATH": ""})

    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "-- docker: предупреждение: секция backends должна быть словарём" in out(ctx)


def test_config_error_is_reported_as_usage_error(tmp_path):
    """Кривая секция конфигурации — код 1 с сообщением, а не сбой исполнения."""

    def loader(home: Path) -> Config:
        return Config.from_dict({"backends": "docker"})

    ctx = make_ctx(tmp_path, config_loader=loader)

    assert main(["config", "show"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx).lower()


def test_memory_forget_all_clears_profile(tmp_path):
    """`memory forget --all`: JSONL и индекс пусты, отчёт с числами в --json."""
    import asyncio

    from prokop.memory.file_provider import FileMemoryProvider

    home = tmp_path / "home"
    provider = FileMemoryProvider(home)
    asyncio.run(
        provider.handle_tool_call("memory_save", {"key": "город", "value": "Москва"})
    )
    asyncio.run(
        provider.handle_tool_call("memory_save", {"key": "стек", "value": "Python"})
    )
    asyncio.run(provider.shutdown())

    ctx = make_ctx(tmp_path)
    assert main(["--json", "memory", "forget", "--all"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["all"] is True
    assert payload["mode"] == "index"
    assert payload["removed"]["jsonl"] == 2
    assert payload["removed"]["index"] == 2
    assert payload["removed"]["messages"] == 0

    ctx2 = make_ctx(tmp_path)
    assert main(["--json", "memory", "list"], context=ctx2) == EXIT_OK
    assert json.loads(out(ctx2))["count"] == 0
    assert not (home / "memory" / "memory.jsonl").read_text(encoding="utf-8").strip()


def test_memory_forget_all_without_profile_is_ok(tmp_path):
    """Забывание в пустом профиле: нули и код 0, без исключений."""
    ctx = make_ctx(tmp_path)
    assert main(["--json", "memory", "forget", "--all"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["removed"] == {"jsonl": 0, "index": 0, "messages": 0}


def test_memory_list_json_has_no_index_id(tmp_path):
    """Служебный ``id`` индекса не протекает в CLI-вывод."""
    import asyncio

    from prokop.memory.file_provider import FileMemoryProvider

    home = tmp_path / "home"
    provider = FileMemoryProvider(home)
    asyncio.run(
        provider.handle_tool_call("memory_save", {"key": "город", "value": "Москва"})
    )
    asyncio.run(provider.shutdown())

    ctx = make_ctx(tmp_path)
    assert main(["--json", "memory", "list"], context=ctx) == EXIT_OK
    facts = json.loads(out(ctx))["facts"]
    assert facts and facts[0]["key"] == "город"
    assert "id" not in facts[0]
    assert "superseded_by" not in facts[0]

    ctx2 = make_ctx(tmp_path)
    assert main(["--json", "memory", "search", "город"], context=ctx2) == EXIT_OK
    records = json.loads(out(ctx2))["records"]
    assert records and "id" not in records[0]


def test_doctor_does_not_create_memory_index(tmp_path):
    """doctor читает индекс только на чтение и не создаёт его при отсутствии."""
    home = tmp_path / "home"
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"kind": "fact", "key": "стек", "value": "Python"}\n', encoding="utf-8"
    )

    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "memory.db" in out(ctx)
    assert "ещё нет" in out(ctx)
    assert not (home / "memory" / "memory.db").exists(), "doctor не создаёт индекс"


def test_memory_forget_requires_key_or_all(tmp_path):
    """Без ключа и без --all — ошибка использования, а не разрушающее действие."""
    ctx = make_ctx(tmp_path)
    assert main(["memory", "forget"], context=ctx) == EXIT_USAGE
    assert "ключ или --all" in err(ctx)



def test_sessions_show_unknown_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["sessions", "show", "нет-такой"], context=ctx) == EXIT_USAGE
    assert "не найдена" in err(ctx)


def test_cron_add_rejects_bad_schedule(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(["cron", "add", "--name", "x", "--schedule", "!!!", "--prompt", "p"],
                context=ctx)
    assert code == EXIT_USAGE
    assert "расписание" in err(ctx)


def test_cron_add_requires_payload(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(["cron", "add", "--name", "x", "--schedule", "каждые 2ч"], context=ctx)
    assert code == EXIT_USAGE


def test_cron_add_rejects_prompt_only_local_target(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(["cron", "add", "--name", "x", "--schedule", "каждые 2ч",
                 "--prompt", "p"], context=ctx)
    assert code == EXIT_USAGE
    assert "opencode" in err(ctx)


def test_cron_add_accepts_prompt_only_opencode_target(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(["cron", "add", "--name", "x", "--schedule", "каждые 2ч",
                 "--prompt", "p", "--target", "opencode:kladez"], context=ctx)
    assert code == EXIT_OK, err(ctx)


def test_cron_add_rejects_unsupported_target(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(["cron", "add", "--name", "x", "--schedule", "каждые 2ч",
                 "--script", "echo hi", "--target", "источник"], context=ctx)
    assert code == EXIT_USAGE
    assert "доставк" in err(ctx)


def test_cron_tick_reports_store_error(tmp_path):
    ctx = make_ctx(tmp_path)
    store = JobStore(ctx.home)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{broken", encoding="utf-8")
    before = store.path.read_bytes()
    assert main(["--json", "cron", "tick"], context=ctx) == EXIT_OK
    assert store.path.read_bytes() == before
    payload = json.loads(out(ctx))
    assert payload["store_error"]


def test_cron_tick_reports_exhausted_legacy_delivery(tmp_path):
    ctx = make_ctx(tmp_path)
    path = ctx.home / "cron" / "outbox" / "old-job" / "old-run.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "job_id": "old-job", "run_id": "old-run", "target": "local",
        "status": "pending", "created_at": "2000-01-01T00:00:00",
        "attempts": 1, "payload": "old output",
    }), encoding="utf-8")
    assert main(["--json", "cron", "tick"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["delivery_exhausted"] == ["old-job"]
    assert payload["delivery_pending"] == []
    assert not (ctx.home / "cron" / "outputs").exists()


def test_cron_tick_reports_recovered_from_outbox(tmp_path):
    from datetime import datetime, timedelta

    from prokop.cron.model import Job
    from prokop.cron.schedule import parse_schedule
    from prokop.cron.ticker import add_job

    ctx = make_ctx(tmp_path)
    store = JobStore(ctx.home)
    now = datetime.now()
    job = Job(id="rec-1", name="rec-1", no_agent=True, script="fake",
              schedule=parse_schedule("каждые 1ч"), delivery_target="локально")
    add_job(store, job, now=now - timedelta(hours=2))
    job = store.get(job.id)
    job.run_state = "running"
    job.run_id = "run-rec"
    job.run_owner = "dead-owner"
    job.lease_until = (now - timedelta(minutes=5)).isoformat()
    store.upsert(job)
    outbox = ctx.home / "cron" / "outbox" / job.id / "run-rec.json"
    outbox.parent.mkdir(parents=True)
    outbox.write_text(json.dumps({
        "job_id": job.id, "job_name": job.name, "run_id": "run-rec",
        "target": "локально", "payload": "saved result", "status": "pending",
        "attempts": 0, "created_at": now.isoformat(), "updated_at": now.isoformat(),
        "run_state": "done", "run_error": None,
    }), encoding="utf-8")

    assert main(["--json", "cron", "tick"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["recovered"] == [job.id]
    assert payload["interrupted"] == []
    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    entry = json.loads(outbox.read_text(encoding="utf-8"))
    assert entry["status"] == "done"


# --- ход агента -----------------------------------------------------------


def test_turn_success(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["turn", "привет"], context=ctx) == EXIT_OK
    assert "эхо: привет" in out(ctx)


def test_turn_passes_reasoning_effort_from_config_to_turn(tmp_path):
    def loader(home: Path) -> Config:
        return Config.from_dict(
            {
                "model": {
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "reasoning_effort": " HIGH ",
                }
            }
        )

    ctx = make_ctx(
        tmp_path, env={"DEEPSEEK_API_KEY": "k"}, config_loader=loader
    )
    assert main(["turn", "привет"], context=ctx) == EXIT_OK
    assert FakeTurn.last_kwargs.get("reasoning_effort") == "high"


def test_turn_omits_reasoning_effort_when_not_configured(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["turn", "привет"], context=ctx) == EXIT_OK
    assert "reasoning_effort" not in (FakeTurn.last_kwargs or {})


def test_turn_json_payload(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["response"] == "эхо: привет"
    assert payload["model"] == "deepseek-chat"
    assert payload["provider"] == "deepseek"


def test_turn_json_has_usage_block(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    # Старые поля сохраняются (обратная совместимость `--json`).
    for key in ("response", "model", "provider", "api_calls"):
        assert key in payload
    usage = payload["usage"]
    assert usage["iterations"] == payload["api_calls"] == 1
    assert usage["tokens_in"] == 11
    assert usage["tokens_out"] == 22
    assert usage["tool_calls"] == 2
    assert usage["wall_s"] == 0.25


def test_turn_records_usage_in_store(tmp_path):
    from prokop.store.sessions import SessionStore

    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK

    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["tokens_in"] == 11
        assert sessions[0]["tokens_out"] == 22
        usage = store.get_usage(sessions[0]["id"])
        assert len(usage) == 1
        assert usage[0]["tokens_in"] == 11
        assert usage[0]["tokens_out"] == 22
        assert usage[0]["calls"] == 1
    finally:
        store.close()


def test_turn_degrades_without_session_store(tmp_path):
    def broken_store(home: Path) -> Any:
        raise RuntimeError("store недоступен")

    ctx = make_ctx(
        tmp_path, env={"DEEPSEEK_API_KEY": "k"}, session_store_factory=broken_store
    )
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["response"] == "эхо: привет"
    assert payload["usage"]["tokens_in"] == 11


def test_turn_without_key_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, env={})
    assert main(["turn", "привет"], context=ctx) == EXIT_USAGE
    assert "ключ" in err(ctx)


def test_turn_failure_is_runtime_error(tmp_path):
    FakeTurn.fail_with = "модель недоступна"
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["turn", "привет"], context=ctx) == EXIT_RUNTIME
    assert "модель недоступна" in err(ctx)


def test_turn_unknown_provider_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["turn", "привет", "--provider", "нет-такого"], context=ctx) == EXIT_USAGE


def test_resolve_credentials_requires_model(tmp_path):
    def loader(home: Path) -> Config:
        return Config()  # ни провайдера, ни модели

    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"}, config_loader=loader)
    with pytest.raises(CliError) as exc:
        commands.resolve_credentials(ctx)
    assert exc.value.code == EXIT_USAGE
    assert "модель не задана" in str(exc.value)


# --- интерактивный режим --------------------------------------------------


def test_chat_processes_stream_without_tty(tmp_path):
    ctx = make_ctx(tmp_path, stdin_text="привет\nexit\n", env={"DEEPSEEK_API_KEY": "k"})
    assert main(["chat"], context=ctx) == EXIT_OK
    assert "эхо: привет" in out(ctx)


def test_chat_ends_at_eof(tmp_path):
    ctx = make_ctx(tmp_path, stdin_text="один\nдва\n", env={"DEEPSEEK_API_KEY": "k"})
    assert main(["chat"], context=ctx) == EXIT_OK
    assert "эхо: один" in out(ctx)
    assert "эхо: два" in out(ctx)


def test_chat_keeps_history_between_turns(tmp_path):
    ctx = make_ctx(tmp_path, stdin_text="один\nдва\nexit\n", env={"DEEPSEEK_API_KEY": "k"})
    assert main(["chat"], context=ctx) == EXIT_OK
    assert FakeTurn.last_history is not None


# --- гигиена --------------------------------------------------------------


def test_cli_sources_have_no_personal_paths():
    package = Path(commands.__file__).resolve().parent
    rx = re.compile(r"C:\\Users\\|C:/Users/|/home/[A-Za-z0-9._-]+/")
    offenders = []
    for file in package.rglob("*.py"):
        for num, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            if rx.search(line):
                offenders.append(f"{file.relative_to(package)}:{num}")
    assert not offenders, f"личные абсолютные пути: {offenders}"


def test_cli_sources_resolve_state_through_kernel():
    """CLI не изобретает свои пути: импортирует home/paths."""
    package = Path(commands.__file__).resolve().parent
    source = (package / "commands.py").read_text(encoding="utf-8")
    assert "from prokop.home import" in source
    assert "from prokop.paths import" in source


# --- learning loop: candidates / promote -----------------------------------


def _learning_messages() -> list[Any]:
    from prokop.loop.messages import Message

    return [
        Message(role="user", content="задача"),
        *[Message(role="assistant", content=None) for _ in range(5)],
        *[
            Message(role="tool", content='{"ok": true}', tool_call_id=f"c{i}", tool_name="read")
            for i in range(8)
        ],
        Message(role="assistant", content="готово"),
    ]


class CandidateTurn(FakeTurn):
    """Цикл-заглушка: возвращает историю, из которой собирается кандидат."""

    async def run(self, prompt: str) -> FakeTurnResult:
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=_learning_messages(),
            api_calls=6,
        )


def test_skills_candidates_empty_profile(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["--json", "skills", "candidates"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 0
    assert payload["candidates"] == []


def test_turn_json_has_learning_block(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"})
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    block = payload["learning"]
    assert block["enabled"] is True
    assert block["max_candidates_per_day"] == 3
    assert block["candidates_today"] == 0


def test_turn_collects_candidate_but_skills_list_stays_empty(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"}, turn_factory=CandidateTurn)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK

    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "candidates"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 1
    assert payload["candidates"][0]["status"] == "new"
    assert payload["candidates_today"] == 1

    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "list"], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["count"] == 0


def test_skills_promote_publishes_skill_and_bumps_generation(tmp_path):
    ctx = make_ctx(tmp_path, env={"DEEPSEEK_API_KEY": "k"}, turn_factory=CandidateTurn)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "candidates"], context=ctx) == EXIT_OK
    candidate_id = json.loads(out(ctx))["candidates"][0]["id"]

    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "promote", candidate_id], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["generation"] == 1
    assert Path(payload["path"]).exists()

    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "list"], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["count"] == 1


def test_skills_promote_unknown_candidate_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["skills", "promote", "LC-000000000000"], context=ctx) == EXIT_USAGE
    assert "не найден" in err(ctx)
    assert not (ctx.home / "skills").exists()


# --- skills curate: dry-run по умолчанию -----------------------------------


def _stale_agent_skill(home: Path, name: str = "stale-agent") -> Path:
    """Навык агента с записью метрик без использования и старым mtime."""
    import os
    import time

    from prokop.skills import metrics as metrics_store

    root = home / "skills"
    path = root / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: старый навык\n"
        "metadata:\n  prokop:\n    provenance: agent\n---\n# Тело\n",
        encoding="utf-8",
    )
    stamp = time.time() - 90 * 24 * 3600
    os.utime(path / "SKILL.md", (stamp, stamp))
    metrics_store.seed(root, name)
    return path


def test_skills_curate_dry_run_then_apply(tmp_path):
    ctx = make_ctx(tmp_path)
    skill_dir = _stale_agent_skill(ctx.home)

    assert main(["--json", "skills", "curate"], context=ctx) == EXIT_OK
    dry = json.loads(out(ctx))
    assert dry["applied"] is False
    assert dry["stale"] == ["stale-agent"]
    assert dry["archived"] == []
    assert skill_dir.exists()
    assert not (ctx.home / "skills" / ".archive").exists()

    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "curate", "--apply"], context=ctx) == EXIT_OK
    applied = json.loads(out(ctx))
    assert applied["applied"] is True
    assert applied["archived"] == ["stale-agent"]
    assert not skill_dir.exists()
    assert (ctx.home / "skills" / ".archive" / "stale-agent" / "SKILL.md").exists()


def test_skills_curate_empty_profile(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["--json", "skills", "curate"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 0
    assert payload["stale"] == []


def test_curate_apply_twice_keeps_archive_single(tmp_path):
    """Регресс блокера: архив не обнаруживается и повторный curate ничего не ломает."""
    ctx = make_ctx(tmp_path)
    _stale_agent_skill(ctx.home)
    archive = ctx.home / "skills" / ".archive" / "stale-agent" / "SKILL.md"

    assert main(["--json", "skills", "curate", "--apply"], context=ctx) == EXIT_OK
    first = json.loads(out(ctx))
    assert first["archived"] == ["stale-agent"]
    assert archive.exists()

    # Архивный навык не попадает в список навыков.
    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "list"], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["count"] == 0

    # Повторный curate: архив по-прежнему один, второго нажатия нет.
    ctx.stdout = io.StringIO()
    assert main(["--json", "skills", "curate", "--apply"], context=ctx) == EXIT_OK
    second = json.loads(out(ctx))
    assert second["archived"] == []
    assert second["count"] == 0
    assert archive.exists()
    assert list((ctx.home / "skills" / ".archive").rglob("SKILL.md")) == [archive]
    assert not (ctx.home / "skills" / ".archive" / ".archive").exists()


def test_turn_json_learning_disabled_keeps_configured_limit(tmp_path):
    config = Config()
    config.model.provider = "deepseek"
    config.model.model = "deepseek-chat"
    config.learning.enabled = False
    config.learning.max_candidates_per_day = 5
    ctx = make_ctx(
        tmp_path,
        env={"DEEPSEEK_API_KEY": "k"},
        config_loader=lambda _home: config,
    )
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    block = json.loads(out(ctx))["learning"]
    assert block["enabled"] is False
    assert block["max_candidates_per_day"] == 5
    assert block["candidates_today"] == 0
