"""Тесты CLI Task Engine: ``prokop tasks ...``, коды 0/1/2/3 и ``doctor``.

Сеть не используется: исполнение задач идёт через шов
``Context.task_runner_factory`` (фейковый runner) или через штатный
``CliTaskRunner`` с фейковым ``turn_factory``/``transport_factory`` (ход через
существующий ``_turn_async``/``run_turn_resume``).
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import tasks_cmd
from prokop.cli.commands import EXIT_PAUSED, EXIT_RUNTIME, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.loop.messages import Message
from prokop.paths import TASKS_DIR
from prokop.tasks.engine import TaskRunOutcome
from prokop.tasks.store import TaskStore


# --- фейковый runner для CLI -----------------------------------------------


class ScriptRunner:
    """Runner-заглушка: записывает вызовы и отдаёт исход по id."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.resumes: list[dict] = []
        self.run_script: dict = {}
        self.resume_script: dict = {}
        self.default_run = TaskRunOutcome(status="done", response="ответ задачи")
        self.default_resume = TaskRunOutcome(status="done", response="продолжено")
        self.factory_calls: list[dict] = []

    def run(self, task) -> TaskRunOutcome:
        self.calls.append(
            {
                "task_id": task.task_id,
                "status": task.status,
                "budget": task.budget,
                "max_wall_s": getattr(task, "max_wall_s", None),
                "goal_file": getattr(task, "prompt_path", None),
            }
        )
        item = self.run_script.get(task.task_id, self.default_run)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(task)
        return item

    def resume(self, task, *, approved: bool = True, note: str = "") -> TaskRunOutcome:
        self.resumes.append(
            {
                "task_id": task.task_id,
                "approved": approved,
                "note": note,
                "status": task.status,
                "turn_id": task.turn_id,
                "max_wall_s": getattr(task, "max_wall_s", None),
            }
        )
        item = self.resume_script.get(task.task_id, self.default_resume)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(task)
        return item

    def factory(self, ctx, provider=None, model=None):
        self.factory_calls.append({"provider": provider, "model": model})
        return self


def tasks_section(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "enabled": True,
        "max_parallel": 1,
        "max_attempts": 1,
        "max_wall_s": 1800,
        "review": False,
        "max_tasks": 1000,
        "retention_days": 30,
        "stale_after_s": 3600,
    }
    data.update(overrides)
    return data


def make_config(
    tasks: Any = None, *, gates: bool = False, model: bool = True
) -> Config:
    config = Config()
    if model:
        config.model.provider = "deepseek"
        config.model.model = "deepseek-chat"
    config.gates.enabled = gates
    config.tasks = tasks_section() if tasks is None else tasks
    return config


def make_ctx(
    tmp_path: Path,
    *,
    tasks: Any = None,
    runner: Optional[ScriptRunner] = None,
    config: Optional[Config] = None,
    env: Optional[dict[str, str]] = None,
    real_runner: bool = False,
    **overrides: Any,
) -> Context:
    cfg = config or make_config(tasks)
    runner = runner if runner is not None else ScriptRunner()
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: cfg,
        task_runner_factory=None if real_runner else runner.factory,
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def out_json(ctx: Context) -> dict[str, Any]:
    return json.loads(out(ctx))


def run_cli(
    ctx: Context, argv: list[str], *, json_mode: bool = True
) -> tuple[int, Optional[dict[str, Any]], str, str]:
    ctx.stdout = io.StringIO()
    ctx.stderr = io.StringIO()
    args = (["--json"] + argv) if json_mode else list(argv)
    code = main(args, context=ctx)
    payload = None
    if json_mode and out(ctx).strip():
        payload = json.loads(out(ctx))
    return code, payload, out(ctx), err(ctx)


def store_for(ctx: Context) -> TaskStore:
    return TaskStore(root=Path(ctx.home) / TASKS_DIR)


# --- фейковый ход для штатного CliTaskRunner --------------------------------


@dataclass
class FakeTurnResult:
    final_response: Optional[str] = None
    messages: list[Any] = field(default_factory=list)
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    wall_s: float = 0.0
    paused: bool = False
    gate_id: Optional[str] = None
    turn_id: Optional[str] = None


class FakeTransport:
    def __init__(self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0):
        self.profile = profile
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeTurn:
    """Фейковый цикл хода для штатного ``CliTaskRunner``."""

    mode = "ok"
    last_kwargs: Optional[dict[str, Any]] = None
    prompts: list[str] = []
    resume_calls: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        FakeTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> FakeTurnResult:
        FakeTurn.prompts.append(prompt)
        if FakeTurn.mode == "paused":
            return FakeTurnResult(
                paused=True,
                gate_id="g-cli-1",
                turn_id=self.kwargs.get("turn_id"),
                messages=[Message(role="user", content=prompt)],
                api_calls=1,
                completed=False,
            )
        if FakeTurn.mode == "failed":
            return FakeTurnResult(failed=True, error="сбой хода", completed=False)
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=[Message(role="user", content=prompt)],
            tokens_in=11,
            tokens_out=22,
            tool_calls=2,
            wall_s=0.25,
            api_calls=1,
            turn_id=self.kwargs.get("turn_id"),
        )

    async def resume(
        self, *, approved: bool = True, note: str = "", gates: Any = None
    ) -> FakeTurnResult:
        FakeTurn.resume_calls.append({"approved": approved, "note": note})
        return FakeTurnResult(
            final_response="после гейта",
            messages=[Message(role="user", content="продолжение")],
            tokens_in=5,
            tokens_out=6,
            api_calls=1,
            turn_id=self.kwargs.get("turn_id"),
        )


@pytest.fixture(autouse=True)
def _reset_fake_turn():
    FakeTurn.mode = "ok"
    FakeTurn.last_kwargs = None
    FakeTurn.prompts = []
    FakeTurn.resume_calls = []
    yield
    FakeTurn.mode = "ok"
    FakeTurn.last_kwargs = None
    FakeTurn.prompts = []
    FakeTurn.resume_calls = []


def make_real_ctx(
    tmp_path: Path,
    *,
    tasks: Any = None,
    gates: bool = False,
    env: Optional[dict[str, str]] = None,
) -> Context:
    cfg = make_config(tasks, gates=gates)
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": "k"},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: cfg,
        transport_factory=FakeTransport,
        turn_factory=FakeTurn,
    )


# --- каркас, add/list/show ---------------------------------------------------


def test_tasks_subcommand_required_and_unknown(tmp_path):
    ctx = make_ctx(tmp_path)
    code, _, _, error = run_cli(ctx, ["tasks"], json_mode=False)
    assert code == EXIT_USAGE
    assert "укажите подкоманду" in error
    code, _, _, error = run_cli(ctx, ["tasks", "bogus"], json_mode=False)
    assert code == EXIT_USAGE


def test_add_list_show_json_and_text(tmp_path):
    ctx = make_ctx(tmp_path)
    goal = "Собрать отчёт по продажам"
    code, payload, _, _ = run_cli(
        ctx,
        [
            "tasks",
            "add",
            goal,
            "--id",
            "t1",
            "--priority",
            "3",
            "--json",
        ],
    )
    assert code == EXIT_OK, err(ctx)
    assert payload["generated_id"] is False
    task = payload["task"]
    assert task["task_id"] == "t1"
    assert task["status"] == "planned"
    assert task["title"] == "Задача t1"
    assert task["priority"] == 3
    assert task["executor"] == "turn"
    assert task["needs"] == []
    assert task["max_wall_s"] is None
    # текст цели — только в prompts/<id>.txt, не в реестре
    assert (Path(ctx.home) / "tasks" / "prompts" / "t1.txt").read_text(
        encoding="utf-8"
    ) == goal
    assert goal not in (Path(ctx.home) / "tasks" / "tasks.json").read_text(
        encoding="utf-8"
    )

    code, payload, text, _ = run_cli(ctx, ["tasks", "list", "--json"])
    assert code == EXIT_OK
    assert set(payload) == {"count", "tasks"}
    assert payload["count"] == 1
    assert payload["tasks"][0]["task_id"] == "t1"
    assert goal not in text

    code, payload, text, _ = run_cli(ctx, ["tasks", "show", "t1", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["task_id"] == "t1"
    assert set(payload) == {"task"}

    # текстовый режим: show показывает хеш/путь, но не сырой текст цели
    code, _, text, _ = run_cli(ctx, ["tasks", "show", "t1"], json_mode=False)
    assert code == EXIT_OK
    assert "Хеш цели:" in text
    assert "Статус: planned" in text
    assert goal not in text
    # текстовый list
    code, _, text, _ = run_cli(ctx, ["tasks", "list"], json_mode=False)
    assert code == EXIT_OK
    assert "t1" in text and "planned" in text and goal not in text


def test_add_generated_id_title_and_options(tmp_path):
    ctx = make_ctx(tmp_path, tasks=tasks_section(review=True, max_attempts=2))
    code, payload, _, _ = run_cli(
        ctx,
        [
            "tasks",
            "add",
            "Сделать работу\nвторая строка",
            "--max-wall-s",
            "42",
            "--max-cost",
            "2.5",
            "--acceptance",
            "готово",
            "--json",
        ],
    )
    assert code == EXIT_OK, err(ctx)
    task = payload["task"]
    assert payload["generated_id"] is True
    assert re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", task["task_id"])
    assert task["title"] == f"Задача {task['task_id']}"
    assert task["max_wall_s"] == 42
    assert task["budget"] == 2.5
    assert task["acceptance"] == "готово"
    assert task["review"] is True  # из секции tasks.review
    assert task["max_attempts"] == 2  # из секции tasks.max_attempts
    assert task["priority"] == 0

    code, payload, _, _ = run_cli(
        ctx,
        [
            "tasks",
            "add",
            "Вторая",
            "--id",
            "t2",
            "--title",
            "Мой заголовок",
            "--budget",
            "1.25",
            "--json",
        ],
    )
    assert code == EXIT_OK
    assert payload["task"]["title"] == "Мой заголовок"
    assert payload["task"]["budget"] == 1.25
    assert payload["task"]["review"] is True  # config.review

    code, payload, _, _ = run_cli(
        ctx,
        ["tasks", "add", "Третья", "--id", "t3", "--review", "--json"],
    )
    # store_true default None + config.review True → остаётся True
    assert code == EXIT_OK
    assert payload["task"]["review"] is True


def test_add_validation_errors_keep_registry(tmp_path):
    ctx = make_ctx(tmp_path)
    code, _, _, _ = run_cli(ctx, ["tasks", "add", "База", "--id", "base", "--json"])
    assert code == EXIT_OK
    registry = Path(ctx.home) / "tasks" / "tasks.json"
    before = registry.read_text(encoding="utf-8")

    bad_cases = [
        ["tasks", "add", "Дубль", "--id", "base"],
        ["tasks", "add", "Плохой id", "--id", "../x"],
        ["tasks", "add", "Плохой id", "--id", "bad/id"],
        ["tasks", "add", "Неизвестная зависимость", "--id", "t1", "--needs", "ghost"],
        ["tasks", "add", "Самозависимость", "--id", "self", "--needs", "self"],
        ["tasks", "add", "Дубль зависимости", "--id", "t2", "--needs", "base,base"],
    ]
    for argv in bad_cases:
        code, _, _, error = run_cli(ctx, argv + ["--json"])
        assert code == EXIT_USAGE, f"{argv}: {error}"
        assert "ошибка" in error
        assert registry.read_text(encoding="utf-8") == before
    # негативный приоритет — тоже 1, реестр не изменён
    code, _, _, _ = run_cli(
        ctx, ["tasks", "add", "Негатив", "--id", "neg", "--priority", "-1", "--json"]
    )
    assert code == EXIT_USAGE
    assert registry.read_text(encoding="utf-8") == before


def test_show_unknown_and_list_bad_status(tmp_path):
    ctx = make_ctx(tmp_path)
    code, _, _, error = run_cli(ctx, ["tasks", "show", "missing"], json_mode=False)
    assert code == EXIT_USAGE
    assert "не найдена" in error
    code, _, _, _ = run_cli(ctx, ["tasks", "list", "--status", "bogus", "--json"])
    assert code == EXIT_USAGE
    # пустой список
    code, payload, text, _ = run_cli(ctx, ["tasks", "list", "--json"])
    assert code == EXIT_OK
    assert payload == {"count": 0, "tasks": []}
    assert text


# --- зависимости ------------------------------------------------------------


def test_needs_run_b_before_a_and_run_next(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    assert run_cli(ctx, ["tasks", "add", "Цель A", "--id", "a", "--json"])[0] == 0
    code, payload, _, _ = run_cli(
        ctx, ["tasks", "add", "Цель B", "--id", "b", "--needs", "a", "--json"]
    )
    assert code == 0
    assert payload["task"]["status"] == "created"

    code, _, _, error = run_cli(ctx, ["tasks", "run", "b"], json_mode=False)
    assert code == EXIT_USAGE
    assert "created" in error
    assert store_for(ctx).get("b").status == "created"
    assert runner.calls == []

    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "a", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["status"] == "completed"
    assert store_for(ctx).get("b").status == "planned"

    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "--next", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["task_id"] == "b"
    assert payload["task"]["status"] == "completed"
    assert [c["task_id"] for c in runner.calls] == ["a", "b"]


# --- enabled=false, коды, run -------------------------------------------------


def test_enabled_false_add_list_show_ok_run_resume_code_1(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, tasks=tasks_section(enabled=False), runner=runner)
    code, payload, _, _ = run_cli(ctx, ["tasks", "add", "Цель", "--id", "t1", "--json"])
    assert code == EXIT_OK
    assert run_cli(ctx, ["tasks", "list", "--json"])[0] == EXIT_OK
    assert run_cli(ctx, ["tasks", "show", "t1", "--json"])[0] == EXIT_OK

    for argv in (
        ["tasks", "run", "t1"],
        ["tasks", "run", "--next"],
        ["tasks", "resume", "t1"],
    ):
        code, _, _, error = run_cli(ctx, argv + ["--json"])
        assert code == EXIT_USAGE, argv
        assert "tasks.enabled" in error
    assert runner.calls == [] and runner.resumes == []
    assert store_for(ctx).get("t1").status == "planned"


def test_run_success_json_text_and_result_file(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(
        ctx,
        [
            "tasks",
            "add",
            "Цель",
            "--id",
            "t1",
            "--max-wall-s",
            "55",
            "--max-cost",
            "3.5",
            "--json",
        ],
    )
    code, payload, text, _ = run_cli(
        ctx, ["tasks", "run", "t1", "--model", "deepseek-chat", "--json"]
    )
    assert code == EXIT_OK
    assert payload["ran"] is True and payload["reason"] is None
    assert payload["status"] == "completed"
    assert payload["task"]["status"] == "completed"
    assert payload["task"]["attempts"] == 1
    assert payload["outcome"]["status"] == "done"
    assert payload["outcome"]["response"] == "ответ задачи"
    assert payload["task"]["result_path"] == str(
        Path(ctx.home) / "tasks" / "results" / "t1.txt"
    )
    assert (
        Path(ctx.home) / "tasks" / "results" / "t1.txt"
    ).read_text(encoding="utf-8") == "ответ задачи"
    assert runner.calls[0]["max_wall_s"] == 55
    assert runner.calls[0]["budget"] == 3.5
    assert runner.factory_calls == [{"provider": None, "model": "deepseek-chat"}]


def test_run_requires_id_or_next(tmp_path):
    ctx = make_ctx(tmp_path)
    code, _, _, error = run_cli(ctx, ["tasks", "run"], json_mode=False)
    assert code == EXIT_USAGE
    assert "--next" in error
    run_cli(ctx, ["tasks", "add", "Цель", "--id", "t1", "--json"])
    code, _, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--next", "--json"])
    assert code == EXIT_USAGE


def test_runner_error_code_2_and_next_continues(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(ctx, ["tasks", "add", "Плохая", "--id", "bad", "--json"])
    run_cli(ctx, ["tasks", "add", "Хорошая", "--id", "good", "--json"])
    canary = "sk-canary-CLI-TE04-1234567890"
    runner.run_script["bad"] = RuntimeError(f"сломалось Bearer {canary}")
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "bad", "--json"])
    assert code == EXIT_RUNTIME
    assert payload["status"] == "failed"
    assert payload["task"]["status"] == "failed"
    assert payload["error"]
    assert "RuntimeError" in payload["error"]
    assert canary not in out(ctx)
    assert canary not in err(ctx)
    assert store_for(ctx).get("bad").status == "failed"

    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "--next", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["task_id"] == "good"
    assert payload["task"]["status"] == "completed"


def test_run_next_empty_and_limit_and_recover(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, tasks=tasks_section(max_parallel=1), runner=runner)
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "--next", "--json"])
    assert code == EXIT_OK
    assert payload == {
        "ran": False,
        "reason": "empty",
        "status": None,
        "task": None,
        "outcome": None,
    }

    run_cli(ctx, ["tasks", "add", "Цель", "--id", "t1", "--json"])
    store = store_for(ctx)
    store.claim("t1", lease_until="2099-01-01T00:00:00+00:00")
    # живая аренда занимает слот
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "--next", "--json"])
    assert code == EXIT_OK
    assert payload["ran"] is False and payload["reason"] == "limit"
    assert payload["task"] is None
    assert runner.calls == []

    run_cli(ctx, ["tasks", "add", "Вторая", "--id", "t2", "--json"])
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t2", "--json"])
    assert code == EXIT_OK
    assert payload["ran"] is False and payload["reason"] == "limit"
    assert payload["task"]["task_id"] == "t2"
    assert store.get("t2").status == "planned"
    assert runner.calls == []

    # протухшая аренда: правим lease_until напрямую (t1 уже running)
    data = json.loads(store.registry_path.read_text(encoding="utf-8"))
    for item in data["tasks"]:
        if item["task_id"] == "t1":
            item["lease_until"] = "2000-01-01T00:00:00+00:00"
    store.registry_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    code, payload, _, _ = run_cli(ctx, ["tasks", "recover", "--json"])
    assert code == EXIT_OK
    assert payload == {"recovered": ["t1"], "count": 1}
    assert store.get("t1").status == "failed" and store.get("t1").error == "interrupted"
    code, payload, _, _ = run_cli(ctx, ["tasks", "recover", "--json"])
    assert payload == {"recovered": [], "count": 0}
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "--next", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["task_id"] == "t2"
    assert payload["task"]["status"] == "completed"


def test_busy_running_and_waiting_review_code_3(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(ctx, ["tasks", "add", "Цель", "--id", "t1", "--json"])
    store = store_for(ctx)
    store.claim("t1", lease_until="2099-01-01T00:00:00+00:00")
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_PAUSED
    assert payload["ran"] is False and payload["reason"] == "busy"
    assert payload["status"] == "running"
    assert payload["task"]["task_id"] == "t1"
    assert runner.calls == []


def test_deadline_past_code_2_without_runner(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(
        ctx,
        [
            "tasks",
            "add",
            "Просрочена",
            "--id",
            "t1",
            "--deadline",
            "2000-01-01T00:00:00+00:00",
            "--json",
        ],
    )
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_RUNTIME
    assert payload["status"] == "failed"
    assert payload["reason"] == "deadline_exceeded"
    assert payload["task"]["error"] == "deadline_exceeded"
    assert runner.calls == []


def test_review_accept_reject_and_busy(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(ctx, ["tasks", "add", "На проверку", "--id", "a", "--review", "--json"])
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "a", "--json"])
    assert code == EXIT_PAUSED
    assert payload["status"] == "review"
    assert payload["command"] == "prokop tasks accept a"

    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "a", "--json"])
    assert code == EXIT_PAUSED
    assert payload["reason"] == "busy"
    assert payload["status"] == "review"

    code, payload, _, _ = run_cli(
        ctx, ["tasks", "accept", "a", "--note", "принято", "--json"]
    )
    assert code == EXIT_OK
    assert payload["task"]["status"] == "completed"
    assert payload["task"]["note"] == "принято"
    # accept не из review → 1
    code, _, _, _ = run_cli(ctx, ["tasks", "accept", "a", "--json"])
    assert code == EXIT_USAGE

    run_cli(ctx, ["tasks", "add", "Отклонить", "--id", "r", "--review", "--json"])
    assert run_cli(ctx, ["tasks", "run", "r", "--json"])[0] == EXIT_PAUSED
    code, payload, _, _ = run_cli(
        ctx, ["tasks", "reject", "r", "--reason", "не то", "--json"]
    )
    assert code == EXIT_OK
    assert payload["task"]["status"] == "failed"
    assert payload["task"]["error"] == "не то"


def test_pause_cancel_retry_codes(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, tasks=tasks_section(max_attempts=2), runner=runner)
    run_cli(ctx, ["tasks", "add", "Пауза", "--id", "p", "--json"])
    code, payload, _, _ = run_cli(ctx, ["tasks", "pause", "p", "--json"])
    assert code == EXIT_OK and payload["task"]["status"] == "paused"
    code, payload, _, _ = run_cli(
        ctx, ["tasks", "cancel", "p", "--note", "не нужно", "--json"]
    )
    assert code == EXIT_OK and payload["task"]["status"] == "cancelled"

    run_cli(ctx, ["tasks", "add", "Провал", "--id", "f", "--json"])
    runner.run_script["f"] = TaskRunOutcome(status="failed", error="раз")
    assert run_cli(ctx, ["tasks", "run", "f", "--json"])[0] == EXIT_RUNTIME
    code, payload, _, _ = run_cli(ctx, ["tasks", "retry", "f", "--json"])
    assert code == EXIT_OK and payload["task"]["status"] == "planned"
    assert run_cli(ctx, ["tasks", "run", "f", "--json"])[0] == EXIT_RUNTIME
    # попытки исчерпаны (2/2) → retry код 1
    code, _, _, error = run_cli(ctx, ["tasks", "retry", "f", "--json"])
    assert code == EXIT_USAGE
    # retry не из failed → 1
    run_cli(ctx, ["tasks", "add", "Новая", "--id", "n", "--json"])
    assert run_cli(ctx, ["tasks", "retry", "n", "--json"])[0] == EXIT_USAGE


# --- пауза на гейте и resume (фейковый runner) -------------------------------


def test_pause_on_gate_and_resume_fake_runner(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(ctx, ["tasks", "add", "С гейтом", "--id", "t1", "--json"])
    runner.run_script["t1"] = TaskRunOutcome(
        status="paused",
        gate_id="g-1",
        turn_id="u-1",
        session_id="s-1",
        run_id="r-1",
    )
    code, payload, text, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_PAUSED
    assert payload["ran"] is True
    assert payload["status"] == "waiting"
    assert payload["gate_id"] == "g-1"
    assert payload["turn_id"] == "u-1"
    assert payload["session_id"] == "s-1"
    assert payload["command"] == "prokop tasks resume t1"
    assert payload["question"]
    assert "prokop tasks resume t1" in text
    assert payload["task"]["status"] == "waiting"

    # повторный run по waiting → 3 (busy) с полями гейта, runner не вызван
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_PAUSED
    assert payload["reason"] == "busy"
    assert payload["gate_id"] == "g-1"
    assert payload["command"] == "prokop tasks resume t1"
    assert len(runner.calls) == 1

    runner.resume_script["t1"] = TaskRunOutcome(status="done", response="продолжено")
    code, payload, _, _ = run_cli(ctx, ["tasks", "resume", "t1", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["status"] == "completed"
    assert payload["outcome"]["response"] == "продолжено"
    assert runner.resumes[0]["approved"] is True
    assert runner.resumes[0]["status"] == "running"

    # resume не из waiting → 1
    code, _, _, error = run_cli(ctx, ["tasks", "resume", "t1", "--json"])
    assert code == EXIT_USAGE
    assert "waiting" in error

    # --deny --note прокидываются в runner.resume
    run_cli(ctx, ["tasks", "add", "С гейтом 2", "--id", "t2", "--json"])
    runner.run_script["t2"] = TaskRunOutcome(status="paused", gate_id="g-2")
    assert run_cli(ctx, ["tasks", "run", "t2", "--json"])[0] == EXIT_PAUSED
    runner.resume_script["t2"] = TaskRunOutcome(status="done", response="ок")
    code, _, _, _ = run_cli(
        ctx, ["tasks", "resume", "t2", "--deny", "--note", "нельзя", "--json"]
    )
    assert code == EXIT_OK
    assert runner.resumes[-1]["approved"] is False
    assert runner.resumes[-1]["note"] == "нельзя"


def test_resume_paused_again_and_failed(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    run_cli(ctx, ["tasks", "add", "Два гейта", "--id", "t1", "--json"])
    runner.run_script["t1"] = TaskRunOutcome(status="paused", gate_id="g1")
    assert run_cli(ctx, ["tasks", "run", "t1", "--json"])[0] == EXIT_PAUSED
    runner.resume_script["t1"] = TaskRunOutcome(status="paused", gate_id="g2")
    code, payload, _, _ = run_cli(ctx, ["tasks", "resume", "t1", "--json"])
    assert code == EXIT_PAUSED
    assert payload["status"] == "waiting"
    assert payload["gate_id"] == "g2"
    runner.resume_script["t1"] = TaskRunOutcome(status="failed", error="отказ")
    code, payload, _, _ = run_cli(ctx, ["tasks", "resume", "t1", "--json"])
    assert code == EXIT_RUNTIME
    assert payload["status"] == "failed"


def test_restart_new_context_resume_works(tmp_path):
    runner1 = ScriptRunner()
    ctx1 = make_ctx(tmp_path, runner=runner1)
    run_cli(ctx1, ["tasks", "add", "Рестарт", "--id", "t1", "--json"])
    runner1.run_script["t1"] = TaskRunOutcome(
        status="paused", gate_id="g1", turn_id="u1", session_id="s1"
    )
    assert run_cli(ctx1, ["tasks", "run", "t1", "--json"])[0] == EXIT_PAUSED

    runner2 = ScriptRunner()
    runner2.resume_script["t1"] = TaskRunOutcome(status="done", response="после рестарта")
    ctx2 = make_ctx(tmp_path, runner=runner2)
    code, payload, _, _ = run_cli(ctx2, ["tasks", "resume", "t1", "--json"])
    assert code == EXIT_OK
    assert payload["task"]["status"] == "completed"
    assert runner2.resumes[0]["turn_id"] == "u1"


# --- prune и canary ---------------------------------------------------------


def test_prune_cli(tmp_path):
    ctx = make_ctx(tmp_path)
    store = store_for(ctx)
    store.add("old", "Старая", now="2000-01-01T00:00:00+00:00")
    store.claim("old", now="2000-01-01T00:00:00+00:00")
    store.complete("old", now="2000-01-01T00:00:00+00:00")
    code, payload, _, _ = run_cli(ctx, ["tasks", "prune", "--days", "30", "--json"])
    assert code == EXIT_OK
    assert payload == {"removed": ["old"], "count": 1}
    code, payload, _, _ = run_cli(ctx, ["tasks", "prune", "--json"])
    assert payload == {"removed": [], "count": 0}
    code, _, _, _ = run_cli(ctx, ["tasks", "prune", "--days", "0", "--json"])
    assert code == EXIT_USAGE


def test_canary_not_in_outputs_or_journal(tmp_path):
    runner = ScriptRunner()
    ctx = make_ctx(tmp_path, runner=runner)
    canary = "sk-canary-CLI-TE04-SECRET-9876543210"
    code, _, text, error = run_cli(
        ctx, ["tasks", "add", f"Сделай с ключом {canary}", "--id", "t1", "--json"]
    )
    assert code == EXIT_OK
    assert canary not in text and canary not in error
    runner.run_script["t1"] = TaskRunOutcome(
        status="failed", error=f"упало: Bearer {canary}"
    )
    code, payload, text, error = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_RUNTIME
    assert canary not in text and canary not in error and canary not in json.dumps(payload)
    code, _, text, error = run_cli(ctx, ["tasks", "show", "t1"], json_mode=False)
    assert code == EXIT_OK
    assert canary not in text and canary not in error
    registry = (Path(ctx.home) / "tasks" / "tasks.json").read_text(encoding="utf-8")
    journal = (Path(ctx.home) / "tasks" / "journal" / "t1.jsonl").read_text(
        encoding="utf-8"
    )
    assert canary not in registry and canary not in journal
    assert (Path(ctx.home) / "tasks" / "prompts" / "t1.txt").read_text(
        encoding="utf-8"
    ) == f"Сделай с ключом {canary}"


# --- штатный CliTaskRunner (ход через существующий _turn_async) -------------


def test_cli_runner_real_turn_wiring_and_budgets(tmp_path):
    ctx = make_real_ctx(tmp_path, tasks=tasks_section(enabled=True))
    goal = "собери отчёт"
    code, payload, _, error = run_cli(
        ctx,
        [
            "tasks",
            "add",
            goal,
            "--id",
            "t1",
            "--max-wall-s",
            "42",
            "--max-cost",
            "7.5",
            "--json",
        ],
    )
    assert code == EXIT_OK, error
    code, payload, text, error = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_OK, error
    task = payload["task"]
    assert task["status"] == "completed"
    assert task["tokens_in"] == 11
    assert task["tokens_out"] == 22
    assert task["api_calls"] == 1
    assert payload["outcome"]["status"] == "done"
    assert "эхо: собери отчёт" in payload["outcome"]["response"]
    assert (Path(ctx.home) / "tasks" / "results" / "t1.txt").read_text(
        encoding="utf-8"
    ).startswith("эхо: собери отчёт")
    assert FakeTurn.prompts == [goal]
    kwargs = FakeTurn.last_kwargs
    assert kwargs["source"] == "task"
    budgets = kwargs["budgets"]
    assert budgets.run_budget_seconds == 42.0
    assert budgets.cost_budget == 7.5


def test_cli_runner_failed_turn_code_2(tmp_path):
    ctx = make_real_ctx(tmp_path)
    run_cli(ctx, ["tasks", "add", "цель", "--id", "t1", "--json"])
    FakeTurn.mode = "failed"
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_RUNTIME
    assert payload["status"] == "failed"
    assert "сбой хода" in payload["task"]["error"]


def test_cli_runner_gate_pause_and_resume_real_wiring(tmp_path):
    ctx = make_real_ctx(tmp_path, gates=True)
    goal = "опасная команда"
    run_cli(ctx, ["tasks", "add", goal, "--id", "g1", "--json"])
    FakeTurn.mode = "paused"
    code, payload, text, error = run_cli(ctx, ["tasks", "run", "g1", "--json"])
    assert code == EXIT_PAUSED, error
    assert payload["status"] == "waiting"
    assert payload["gate_id"] == "g-cli-1"
    assert payload["turn_id"]
    assert payload["session_id"]
    assert payload["command"] == "prokop tasks resume g1"
    assert "prokop tasks resume g1" in text
    task = store_for(ctx).get("g1")
    assert task.status == "waiting"
    assert task.gate_id == "g-cli-1"
    assert task.turn_id == payload["turn_id"]

    FakeTurn.mode = "ok"
    code, payload, _, error = run_cli(
        ctx, ["tasks", "resume", "g1", "--note", "одобряю", "--json"]
    )
    assert code == EXIT_OK, error
    assert payload["task"]["status"] == "completed"
    assert payload["outcome"]["response"] == "после гейта"
    assert FakeTurn.resume_calls[-1] == {"approved": True, "note": "одобряю"}
    assert FakeTurn.last_kwargs["source"] == "task"
    assert (Path(ctx.home) / "tasks" / "results" / "g1.txt").read_text(
        encoding="utf-8"
    ) == "после гейта"


def test_cli_runner_missing_prompt_file_fails(tmp_path):
    ctx = make_real_ctx(tmp_path)
    run_cli(ctx, ["tasks", "add", "цель", "--id", "t1", "--json"])
    (Path(ctx.home) / "tasks" / "prompts" / "t1.txt").unlink()
    code, payload, _, _ = run_cli(ctx, ["tasks", "run", "t1", "--json"])
    assert code == EXIT_RUNTIME
    assert "prompts/t1.txt" in payload["task"]["error"]


# --- doctor -----------------------------------------------------------------


def _doctor_check(ctx: Context) -> dict[str, Any]:
    ctx.stdout = io.StringIO()
    ctx.stderr = io.StringIO()
    assert main(["doctor", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    checks = [c for c in payload["checks"] if c["check"] == "задачи"]
    assert len(checks) == 1
    return checks[0]


def test_doctor_tasks_disabled_and_enabled_without_registry(tmp_path):
    ctx = make_ctx(tmp_path, tasks=tasks_section(enabled=False))
    check = _doctor_check(ctx)
    assert check["ok"] is True
    assert "выключен (tasks.enabled: false)" in check["detail"]
    assert "реестр ещё не создан" in check["detail"]

    ctx = make_ctx(tmp_path, tasks=tasks_section(enabled=True))
    check = _doctor_check(ctx)
    assert check["ok"] is True
    assert "включён" in check["detail"]
    assert "реестр ещё не создан" in check["detail"]
    # текстовый вывод doctor содержит чек
    ctx.stdout = io.StringIO()
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "задачи:" in ctx.stdout.getvalue()


def test_doctor_tasks_registry_present_and_broken(tmp_path):
    ctx = make_ctx(tmp_path)
    run_cli(ctx, ["tasks", "add", "Цель", "--id", "t1", "--json"])
    check = _doctor_check(ctx)
    assert check["ok"] is True
    assert "задач: 1" in check["detail"]
    assert "tasks.json" in check["detail"]
    assert "Б" in check["detail"]

    # битый реестр: предупреждение, код 0, файл не перемещается
    registry = Path(ctx.home) / "tasks" / "tasks.json"
    registry.write_text("{не json", encoding="utf-8")
    check = _doctor_check(ctx)
    assert check["ok"] is False
    assert check["detail"].startswith("предупреждение:")
    assert "повреждён" in check["detail"]
    assert registry.exists()
    assert list(registry.parent.glob("tasks.json.broken-*")) == []


def test_doctor_tasks_broken_section_is_warning_code_zero(tmp_path):
    ctx = make_ctx(tmp_path, tasks={"bogus": 1})
    check = _doctor_check(ctx)
    assert check["ok"] is False
    assert "секция tasks некорректна" in check["detail"]


# --- границы ----------------------------------------------------------------


def test_tasks_cli_does_not_reference_access_package():
    for path in (
        Path(tasks_cmd.__file__),
        Path(__file__).resolve().parents[1]
        / "prokop"
        / "cli"
        / "main.py",
    ):
        text = path.read_text(encoding="utf-8")
        for token in ("prokop_access", "prokop.quota", "prokop.promo"):
            assert token not in text, f"{path.name}: {token}"
