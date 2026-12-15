"""Тесты CLI модельного роутера: turn, models, usage, doctor (без сети)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, CliError, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.loop.turn import AgentTurn
from prokop.routing.budget import (
    BudgetExhaustedError,
    cost_ledger_path,
    read_ledger,
)
from prokop.routing.classifier import TaskRequest
from prokop.routing.routed_transport import RoutedTransport
from prokop.runs.store import RunStore
from prokop.store.sessions import SessionStore
from prokop.timeutil import now as timeutil_now
from prokop.transport.base import ModelResponse, TransportConfig

ENV = {"DEEPSEEK_API_KEY": "dummy-key-for-tests"}


class ScriptedTransport:
    def __init__(self, profile, outcomes, log):
        self.profile = profile
        self.outcomes = {k: list(v) for k, v in outcomes.items()}
        self.log = log

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.log.append(config.model)
        queue = self.outcomes.get(config.model) or []
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return ModelResponse(
            content=f"ответ {config.model}", tokens_in=10, tokens_out=5
        )

    async def close(self) -> None:
        return None


def router_section(**overrides: Any) -> dict[str, Any]:
    section: dict[str, Any] = {
        "enabled": True,
        "models": {
            "primary-model": {
                "provider": "deepseek",
                "input_per_1k": 1.0,
                "output_per_1k": 2.0,
                "context_length": 128000,
            },
            "fallback-model": {
                "provider": "deepseek",
                "input_per_1k": 0.5,
                "output_per_1k": 1.0,
            },
            "code-model": {
                "provider": "deepseek",
                "input_per_1k": 0.6,
                "output_per_1k": 1.2,
            },
            "vision-model": {
                "provider": "deepseek",
                "vision": True,
                "input_per_1k": 1.0,
                "output_per_1k": 2.0,
            },
            "long-model": {
                "provider": "deepseek",
                "context_length": 128000,
                "input_per_1k": 1.0,
                "output_per_1k": 2.0,
            },
        },
        "routes": {
            "text": ["primary-model", "fallback-model"],
            "code": ["code-model"],
            "vision": ["primary-model", "vision-model"],
            "long_context": ["long-model"],
            "tools": ["primary-model"],
            "subagent": ["primary-model"],
        },
    }
    section.update(overrides)
    return section


def make_config(
    *,
    router: Optional[dict[str, Any]] = None,
    use_router: bool = True,
    subagents: Optional[dict[str, Any]] = None,
    gates: Optional[dict[str, Any]] = None,
    toolsets: Optional[dict[str, Any]] = None,
) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "timezone": "UTC",
        "toolsets": toolsets if toolsets is not None else {"enabled": ["safe"]},
    }
    if use_router:
        data["router"] = router if router is not None else router_section()
    if subagents is not None:
        data["subagents"] = subagents
    if gates is not None:
        data["gates"] = gates
    return Config.from_dict(data)


class MinimalTurnResult:
    def __init__(self, prompt: str, **kwargs: Any) -> None:
        self.final_response = f"эхо: {prompt}"
        self.messages = []
        self.api_calls = 1
        self.completed = True
        self.failed = False
        self.error = None
        self.tokens_in = 11
        self.tokens_out = 22
        self.tool_calls = 2
        self.wall_s = 0.25


class MinimalTurn:
    last_kwargs: Optional[dict[str, Any]] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        MinimalTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> MinimalTurnResult:
        return MinimalTurnResult(prompt)


def make_ctx(
    tmp_path: Path,
    config: Config,
    *,
    env: Optional[dict[str, str]] = None,
    outcomes: Optional[dict[str, list[Any]]] = None,
    stdin_text: str = "",
    turn_factory: Any = AgentTurn,
) -> tuple[Context, list[str], list[str]]:
    log: list[str] = []
    factory_calls: list[str] = []
    timeouts: list[Any] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        factory_calls.append(profile.name)
        timeouts.append(timeout)
        return ScriptedTransport(profile, outcomes or {}, log)

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else dict(ENV),
        stdin=io.StringIO(stdin_text),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: config,
        transport_factory=factory,
        turn_factory=turn_factory,
    )
    ctx._factory_timeouts = timeouts  # type: ignore[attr-defined]
    return ctx, log, factory_calls


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def payload(ctx: Context) -> dict[str, Any]:
    return json.loads(out(ctx))


# --- resolve_turn_target ---------------------------------------------------


def test_resolve_turn_target_explicit_wins_over_router(tmp_path):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(
        ctx, config, provider="deepseek", model="explicit-model"
    )
    assert target.model_name == "explicit-model"
    assert target.route_info is None
    assert target.routing is None
    assert target.transport is None


def test_resolve_turn_target_disabled_router_keeps_old_path(tmp_path):
    config = make_config(use_router=False)
    ctx, _, _ = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(ctx, config)
    assert target.profile.name == "deepseek"
    assert target.model_name == "deepseek-chat"
    assert target.route_info is None
    assert target.routing is None
    assert target.transport is None


def test_resolve_turn_target_router_enabled(tmp_path):
    config = make_config()
    ctx, log, factory_calls = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(
        ctx, config, request=TaskRequest(text="привет")
    )
    assert target.model_name == "primary-model"
    assert target.profile.name == "deepseek"
    assert target.route_info == {
        "task_kind": "text",
        "model": "primary-model",
        "provider": "deepseek",
        "reason": "route:text#0",
    }
    assert target.routing is not None
    assert isinstance(target.transport, RoutedTransport)
    assert log == [] and factory_calls == [], "сеть/транспорт не вызываются"


def test_graph_runtime_factory_passes_routing(tmp_path):
    config = make_config(
        subagents={"enabled": True, "max_depth": 2, "child_iteration_budget": 3}
    )
    ctx, _, _ = make_ctx(tmp_path, config)
    runtime = commands._graph_runtime_factory(ctx, config)()
    try:
        assert runtime is not None
        assert runtime.routing is not None
    finally:
        import asyncio

        asyncio.run(runtime.aclose())


# --- models list / models route -------------------------------------------


def test_models_list_json_and_text(tmp_path):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["models", "list", "--json"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["enabled"] is True
    names = {row["name"] for row in data["models"]}
    assert {"primary-model", "code-model", "vision-model"} <= names
    assert data["routes"]["code"] == ["code-model"]
    assert data["budget"]["on_exhausted"] == "refuse"

    ctx2, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["models", "list"], context=ctx2) == EXIT_OK
    text = out(ctx2)
    assert "включён" in text
    assert "primary-model" in text
    assert "маршрут code: code-model" in text


def test_models_route_text_without_key(tmp_path):
    config = make_config()
    ctx, log, factory_calls = make_ctx(tmp_path, config, env={})
    assert main(["--json", "models", "route", "привет"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["task_kind"] == "text"
    assert data["model"] == "primary-model"
    assert data["provider"] == "deepseek"
    assert data["reason"] == "route:text#0"
    assert [item["model"] for item in data["chain"]] == ["fallback-model"]
    assert log == [] and factory_calls == []


def test_models_route_code_ru_en(tmp_path):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert (
        main(["--json", "models", "route", "напиши функцию на python"], context=ctx)
        == EXIT_OK
    )
    data = payload(ctx)
    assert data["task_kind"] == "code"
    assert data["model"] == "code-model"
    assert data["reason"] == "route:code#0"


@pytest.mark.parametrize(
    ("argv_extra", "expected_kind", "expected_model"),
    [
        (["--tools"], "tools", "primary-model"),
        (["--vision"], "vision", "vision-model"),
        (["--subagent"], "subagent", "primary-model"),
        (["--tokens", "30000"], "long_context", "long-model"),
    ],
)
def test_models_route_flags_change_task_kind(
    tmp_path, argv_extra, expected_kind, expected_model
):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    argv = ["--json", "models", "route", "привет", *argv_extra]
    assert main(argv, context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["task_kind"] == expected_kind
    assert data["model"] == expected_model
    if expected_kind == "vision":
        assert data["skipped"] == [
            {"model": "primary-model", "reason": "no_vision"}
        ]


def test_models_route_unknown_model_is_config_error_code1(tmp_path):
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "router": {
                "enabled": True,
                "models": {"m": {"provider": "deepseek"}},
                "routes": {"text": ["ghost"]},
            },
        }
    )
    ctx, log, _ = make_ctx(tmp_path, config, env={})
    code = main(["models", "route", "привет"], context=ctx)
    assert code == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "ghost" in err(ctx)
    assert log == []


def test_models_route_disabled_router_preview(tmp_path):
    section = router_section(enabled=False)
    config = make_config(router=section)
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["--json", "models", "route", "привет"], context=ctx) == EXIT_OK
    assert payload(ctx)["model"] == "primary-model"


# --- usage -----------------------------------------------------------------


def test_usage_json_reads_ledger(tmp_path):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    home = tmp_path / "home"
    ledger = cost_ledger_path(home)
    ledger.parent.mkdir(parents=True)
    today = timeutil_now("UTC").date().isoformat()
    ledger.write_text(
        json.dumps({"date": today, "spent": 2.5}), encoding="utf-8"
    )
    assert main(["--json", "usage"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["date"] == today
    assert data["spent"] == pytest.approx(2.5)
    assert data["ledger_path"] == str(ledger)


def test_usage_without_ledger_reports_zero(tmp_path):
    config = make_config(use_router=False)
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["--json", "usage"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["spent"] == 0.0
    assert "ledger ещё не создан" in out(ctx) or data["spent"] == 0.0
    assert main(["usage"], context=ctx) == EXIT_OK


# --- doctor: router --------------------------------------------------------


def test_doctor_router_check_disabled(tmp_path):
    config = make_config(use_router=False)
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["--json", "doctor"], context=ctx) == EXIT_OK
    checks = payload(ctx)["checks"]
    router_checks = [item for item in checks if item["check"] == "router"]
    assert len(router_checks) == 1
    assert router_checks[0]["ok"] is True
    assert "выключен" in router_checks[0]["detail"]


def test_doctor_router_check_enabled_counts_unpriced(tmp_path):
    section = router_section()
    section["models"]["free-model"] = {"provider": "deepseek"}
    config = make_config(router=section)
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["--json", "doctor"], context=ctx) == EXIT_OK
    check = next(item for item in payload(ctx)["checks"] if item["check"] == "router")
    assert check["ok"] is True
    assert "включён" in check["detail"]
    assert "без цены: 1" in check["detail"]
    assert "free-model" in check["detail"]


def test_doctor_router_invalid_config_is_warning_not_crash(tmp_path):
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "router": {"enabled": True, "routez": {}},
        }
    )
    ctx, _, _ = make_ctx(tmp_path, config, env={})
    assert main(["--json", "doctor"], context=ctx) == EXIT_OK
    check = next(item for item in payload(ctx)["checks"] if item["check"] == "router")
    assert check["ok"] is False
    assert "предупреждение" in check["detail"]


# --- turn --json с роутером ------------------------------------------------


def test_turn_json_router_fallback_and_usage(tmp_path):
    config = make_config()
    outcomes = {
        "primary-model": [RuntimeError("429 rate limit")],
        "fallback-model": [
            ModelResponse(content="ответ после fallback", tokens_in=1000, tokens_out=500)
        ],
    }
    ctx, log, _ = make_ctx(tmp_path, config, outcomes=outcomes)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    data = payload(ctx)

    assert data["response"] == "ответ после fallback"
    assert data["model"] == "primary-model"
    assert data["provider"] == "deepseek"
    assert data["route"] == {
        "task_kind": "text",
        "model": "primary-model",
        "provider": "deepseek",
        "reason": "route:text#0",
    }
    usage = data["usage"]
    # 1000 * 0.5/1000 + 500 * 1.0/1000 = 1.0
    assert usage["cost"] == pytest.approx(1.0)
    assert usage["cost_known"] is True
    assert set(usage["models"]) == {"primary-model", "fallback-model"}
    assert usage["fallbacks"] == [
        {"from": "primary-model", "to": "fallback-model", "error_kind": "transient"}
    ]
    assert usage["tokens_in"] == 1000
    assert usage["tokens_out"] == 500
    assert log == ["primary-model", "fallback-model"]

    # Дневной ledger вырос на стоимость fallback-модели.
    assert read_ledger(cost_ledger_path(ctx.home))["spent"] == pytest.approx(1.0)

    # usage в store: строка на модель с task=task_kind.
    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["tokens_in"] == 1000
        assert sessions[0]["tokens_out"] == 500
        rows = {row["model"]: row for row in store.get_usage(sessions[0]["id"])}
        assert set(rows) == {"primary-model", "fallback-model"}
        assert rows["fallback-model"]["tokens_in"] == 1000
        assert rows["fallback-model"]["tokens_out"] == 500
        assert rows["fallback-model"]["task"] == "text"
        assert rows["primary-model"]["task"] == "text"
    finally:
        store.close()


def test_turn_router_disabled_json_identical_0_10(tmp_path):
    config = make_config(use_router=False)
    ctx, _, _ = make_ctx(tmp_path, config, turn_factory=MinimalTurn)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["response"] == "эхо: привет"
    assert data["model"] == "deepseek-chat"
    assert data["provider"] == "deepseek"
    assert data["api_calls"] == 1
    assert "route" not in data
    usage = data["usage"]
    assert set(usage) == {
        "iterations",
        "tokens_in",
        "tokens_out",
        "tool_calls",
        "wall_s",
        "retries",
        "provider_switches",
        "trace_path",
    }
    assert usage == {
        "iterations": 1,
        "tokens_in": 11,
        "tokens_out": 22,
        "tool_calls": 2,
        "wall_s": 0.25,
        "retries": 0,
        "provider_switches": 0,
        "trace_path": None,
    }


def test_turn_router_unknown_model_config_error_code1(tmp_path):
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "router": {
                "enabled": True,
                "models": {"m": {"provider": "deepseek"}},
                "routes": {"text": ["ghost"]},
            },
        }
    )
    ctx, log, factory_calls = make_ctx(tmp_path, config)
    code = main(["turn", "привет"], context=ctx)
    assert code == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "ghost" in err(ctx)
    assert log == [] and factory_calls == []


def test_turn_router_budget_refuse_code2_no_transport(tmp_path):
    section = router_section(
        budget={"daily_limit": 1.0, "on_exhausted": "refuse"}
    )
    config = make_config(router=section)
    ctx, log, factory_calls = make_ctx(tmp_path, config)
    ledger = cost_ledger_path(ctx.home)
    ledger.parent.mkdir(parents=True)
    today = timeutil_now("UTC").date().isoformat()
    ledger.write_text(json.dumps({"date": today, "spent": 1.0}), encoding="utf-8")

    code = main(["turn", "привет"], context=ctx)
    assert code == EXIT_RUNTIME
    assert "бюджет исчерпан" in err(ctx)
    assert log == [] and factory_calls == [], "транспорт не вызывался"
    assert read_ledger(ledger)["spent"] == pytest.approx(1.0)


def test_turn_gated_router_emits_run_events(tmp_path):
    config = make_config()
    outcomes = {
        "primary-model": [RuntimeError("429 rate limit")],
        "fallback-model": [
            ModelResponse(content="ответ после fallback", tokens_in=100, tokens_out=50)
        ],
    }
    ctx, log, _ = make_ctx(tmp_path, config, outcomes=outcomes)
    assert main(["--json", "turn", "привет", "--gate"], context=ctx) == EXIT_OK
    data = payload(ctx)
    run_id = data["run_id"]
    store = SessionStore(ctx.home)
    try:
        run_store = RunStore(ctx.home, store)
        events, _ = run_store.read_since(run_id)
    finally:
        store.close()
    event_types = [event.get("type") for event in events]
    assert "model.route" in event_types
    assert "model.fallback" in event_types
    route_event = next(e for e in events if e.get("type") == "model.route")
    assert route_event.get("task_kind") == "text"
    assert route_event.get("model") == "primary-model"
    assert route_event.get("reason") == "route:text#0"
    fallback_event = next(e for e in events if e.get("type") == "model.fallback")
    assert fallback_event.get("from") == "primary-model"
    assert fallback_event.get("to") == "fallback-model"
    assert fallback_event.get("error_kind") == "transient"
    assert log == ["primary-model", "fallback-model"]


def test_turn_with_tools_classifies_tools(tmp_path):
    # По умолчанию (toolsets: core) у хода есть инструменты → has_tools=True.
    config = make_config(toolsets={"enabled": ["core"]})
    ctx, log, _ = make_ctx(tmp_path, config)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["route"]["task_kind"] == "tools"
    assert data["route"]["reason"] == "route:tools#0"
    assert data["model"] == "primary-model"
    assert log == ["primary-model"]


# --- major: downgrade между ходами CLI -------------------------------------


def downgrade_section() -> dict[str, Any]:
    return {
        "enabled": True,
        "models": {
            "expensive-model": {
                "provider": "deepseek",
                "input_per_1k": 2.0,
                "output_per_1k": 2.0,
            },
            "cheap-model": {
                "provider": "deepseek",
                "input_per_1k": 0.5,
                "output_per_1k": 0.5,
            },
        },
        "routes": {
            "text": ["expensive-model", "cheap-model"],
            "tools": ["expensive-model", "cheap-model"],
        },
        "budget": {"daily_limit": 1.0, "on_exhausted": "downgrade"},
    }


def _seed_exhausted_ledger(home: Path, spent: float = 2.0) -> Path:
    ledger = cost_ledger_path(home)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    today = timeutil_now("UTC").date().isoformat()
    ledger.write_text(
        json.dumps({"date": today, "spent": spent}), encoding="utf-8"
    )
    return ledger


def test_resolve_turn_target_downgrade_one_call_then_refuse(tmp_path):
    config = make_config(router=downgrade_section())
    ctx, log, _ = make_ctx(
        tmp_path,
        config,
        outcomes={
            "cheap-model": [
                ModelResponse(content="дешёвый ответ", tokens_in=1000, tokens_out=0)
            ]
        },
    )
    ledger = _seed_exhausted_ledger(ctx.home, spent=2.0)
    target = commands.resolve_turn_target(ctx, config, request=TaskRequest("привет"))
    assert target.model_name == "cheap-model"
    assert target.route_info is not None
    assert target.route_info["reason"] == "budget:downgrade"
    assert isinstance(target.transport, RoutedTransport)

    response = asyncio.run(
        target.transport.call(
            TransportConfig(model=target.model_name, messages=[])
        )
    )
    assert response.model == "cheap-model"
    assert response.content == "дешёвый ответ"
    assert log == ["cheap-model"]
    assert read_ledger(ledger)["spent"] == pytest.approx(2.5)

    # Повторный вызов на том же транспорте при исчерпанном бюджете — отказ.
    with pytest.raises(BudgetExhaustedError) as exc:
        asyncio.run(
            target.transport.call(
                TransportConfig(model=target.model_name, messages=[])
            )
        )
    assert "бюджет исчерпан" in str(exc.value)
    assert log == ["cheap-model"], "повторный вызов не дошёл до транспорта"
    assert read_ledger(ledger)["spent"] == pytest.approx(2.5)

    # Новый resolve_turn_target (как следующий ход) тоже отказывает: отметка
    # использования даунгрейда сохранена в дневном ledger.
    with pytest.raises(CliError) as cli_exc:
        commands.resolve_turn_target(ctx, config, request=TaskRequest("привет"))
    assert cli_exc.value.code == EXIT_RUNTIME
    assert "бюджет исчерпан" in str(cli_exc.value)


def test_turn_cli_downgrade_between_turns(tmp_path):
    config = make_config(router=downgrade_section())
    outcomes = {
        "cheap-model": [
            ModelResponse(content="дешёвый ответ", tokens_in=1000, tokens_out=0)
        ]
    }
    ctx1, log1, _ = make_ctx(tmp_path, config, outcomes=outcomes)
    ledger = _seed_exhausted_ledger(ctx1.home, spent=2.0)

    assert main(["--json", "turn", "привет"], context=ctx1) == EXIT_OK
    data = payload(ctx1)
    assert data["response"] == "дешёвый ответ"
    assert data["model"] == "cheap-model"
    assert data["route"]["reason"] == "budget:downgrade"
    assert log1 == ["cheap-model"]
    assert read_ledger(ledger)["spent"] == pytest.approx(2.5)

    # Следующий CLI-ход при том же исчерпании — отказ, транспорта нет.
    ctx2, log2, factory_calls2 = make_ctx(tmp_path, config, outcomes=outcomes)
    code = main(["--json", "turn", "привет"], context=ctx2)
    assert code == EXIT_RUNTIME
    assert "бюджет исчерпан" in err(ctx2)
    assert log2 == [] and factory_calls2 == []
    assert read_ledger(ledger)["spent"] == pytest.approx(2.5)


def test_routed_transport_factory_gets_timeout_180(tmp_path):
    config = make_config()
    ctx, log, _ = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(ctx, config, request=TaskRequest("привет"))
    asyncio.run(
        target.transport.call(TransportConfig(model=target.model_name, messages=[]))
    )
    assert ctx._factory_timeouts == [180.0]  # type: ignore[attr-defined]
    assert log == ["primary-model"]


def test_turn_target_repr_hides_api_key(tmp_path):
    config = make_config()
    ctx, _, _ = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(ctx, config, request=TaskRequest("привет"))
    assert "dummy-key-for-tests" not in repr(target)
    assert "dummy-key-for-tests" not in str(target)


def test_models_route_ignores_real_ledger(tmp_path):
    section = router_section(
        budget={"daily_limit": 1.0, "on_exhausted": "refuse"}
    )
    config = make_config(router=section)
    ctx, log, factory_calls = make_ctx(tmp_path, config, env={})
    ledger = _seed_exhausted_ledger(ctx.home, spent=5.0)
    before = ledger.read_text(encoding="utf-8")

    assert main(["--json", "models", "route", "привет"], context=ctx) == EXIT_OK
    data = payload(ctx)
    assert data["model"] == "primary-model"
    assert data["budget"]["on_exhausted"] == "refuse"
    assert ledger.read_text(encoding="utf-8") == before
    assert log == [] and factory_calls == []


def test_turn_router_without_key_is_usage_error(tmp_path):
    config = make_config()
    ctx, log, _ = make_ctx(tmp_path, config, env={})
    code = main(["turn", "привет"], context=ctx)
    assert code == EXIT_USAGE
    assert "no_key:deepseek" in err(ctx)
    assert "dummy-key-for-tests" not in err(ctx)
    assert log == []


# --- chat через resolve_turn_target ---------------------------------------


def test_chat_routes_each_message(tmp_path):
    config = make_config()
    ctx, log, _ = make_ctx(
        tmp_path, config, stdin_text="привет\nнапиши функцию на python\nexit\n"
    )
    assert main(["chat"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "ответ primary-model" in text
    assert "ответ code-model" in text
    assert log[:2] == ["primary-model", "code-model"]
