"""Тесты CLI устойчивости T09: usage-поля, фолбэк, трасса, секреты."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_RUNTIME, main
from prokop.config import Config
from prokop.providers.profile import ProviderProfile
from prokop.providers.errors import ProviderError
from prokop.providers.registry import ProviderRegistry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

KEY = "sk-cli-canary-secret-123456789"
KEY2 = "sk-cli-backup-key-987654"


class FakeTransport(ModelTransport):
    def __init__(self, profile, responses=None, *, handles_retries=True):
        super().__init__(profile)
        self.responses = list(responses or [])
        self.calls = 0
        self.configs: list[TransportConfig] = []
        self.api_key = None
        if handles_retries:
            self.handles_retries = True
        self.retries = 0
        self.provider_switches = 0
        self.closed = False

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        self.configs.append(config)
        if self.responses:
            item = self.responses.pop(0)
        else:
            item = ModelResponse(content="ответ")
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def _registry(*names: str) -> ProviderRegistry:
    registry = ProviderRegistry()
    for name in names or ("deepseek",):
        env_vars = ["DEEPSEEK_API_KEY"] if name == "deepseek" else [f"{name.upper()}_KEY"]
        registry.register(
            ProviderProfile(
                name=name,
                api_mode="chat_completions",
                env_vars=env_vars,
                base_url=f"https://{name}.example.invalid/v1",
            )
        )
    return registry


def _ctx(
    tmp_path: Path,
    config: Config,
    *,
    env: Optional[dict[str, str]] = None,
    factory: Any = None,
    turn_factory: Any = None,
) -> Context:
    calls: list[dict[str, Any]] = []

    def default_factory(profile, api_key=None, timeout=0.0, **kwargs):
        calls.append({"profile": profile.name, "api_key": api_key, "timeout": timeout})
        return FakeTransport(profile)

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": KEY},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: config,
        registry_factory=lambda: _registry("deepseek", "backup"),
        transport_factory=factory or default_factory,
        **({"turn_factory": turn_factory} if turn_factory is not None else {}),
    )
    ctx._factory_calls = calls  # type: ignore[attr-defined]
    return ctx


def _payload(ctx: Context) -> dict[str, Any]:
    return json.loads(ctx.stdout.getvalue())


def _base_config(**extra: Any) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "toolsets": {"enabled": []},
    }
    data.update(extra)
    return Config.from_dict(data)


# --- usage --json ----------------------------------------------------------


def test_turn_json_usage_has_new_fields_without_new_sections(tmp_path):
    cfg = _base_config()
    transport = FakeTransport(_registry("deepseek").get("deepseek"), [ModelResponse(content="ok")])
    ctx = _ctx(tmp_path, cfg, factory=lambda *a, **kw: transport)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = _payload(ctx)
    assert payload["response"] == "ok"
    for key in ("response", "model", "provider", "api_calls"):
        assert key in payload
    usage = payload["usage"]
    for key in ("iterations", "tokens_in", "tokens_out", "tool_calls", "wall_s"):
        assert key in usage
    assert usage["retries"] == 0
    assert usage["provider_switches"] == 0
    assert usage["trace_path"] is None
    assert not (ctx.home / "traces").exists(), "без trace секции каталог не создаётся"


def test_turn_json_usage_reports_transport_counters(tmp_path):
    cfg = _base_config()
    transport = FakeTransport(_registry("deepseek").get("deepseek"), [ModelResponse(content="ok")])
    transport.retries = 3
    transport.provider_switches = 2
    ctx = _ctx(tmp_path, cfg, factory=lambda *a, **kw: transport)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    usage = _payload(ctx)["usage"]
    assert usage["retries"] == 3
    assert usage["provider_switches"] == 2
    assert usage["trace_path"] is None


# --- фолбэк 500 -> backup --------------------------------------------------


def test_cli_turn_fallback_500_to_backup(tmp_path):
    cfg = _base_config(
        providers={
            "retry": {"max_attempts": 2, "base_s": 0.001, "cap_s": 0.002},
            "fallback": {
                "chain": [{"provider": "backup", "model": "backup-model"}]
            },
        }
    )
    transports: dict[str, FakeTransport] = {}

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        if profile.name == "deepseek":
            tr = FakeTransport(
                profile,
                [
                    ProviderError("transient", status=500, provider="deepseek", message="500"),
                    ProviderError("transient", status=500, provider="deepseek", message="500"),
                ],
                handles_retries=False,
            )
        else:
            tr = FakeTransport(
                profile,
                [ModelResponse(content="backup answer", model="backup-model", provider="backup")],
                handles_retries=False,
            )
        transports[profile.name] = tr
        return tr

    ctx = _ctx(tmp_path, cfg, factory=factory)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = _payload(ctx)
    assert payload["response"] == "backup answer"
    assert transports["deepseek"].calls == 2
    assert transports["backup"].calls == 1
    usage = payload["usage"]
    assert usage["retries"] == 1
    assert usage["provider_switches"] == 1
    assert usage["trace_path"] is None


# --- трасса и команды trace ------------------------------------------------


def test_cli_trace_enabled_writes_events_and_commands_work(tmp_path):
    cfg = _base_config(trace={"enabled": True, "capture": "redacted"})
    transport = FakeTransport(
        _registry("deepseek").get("deepseek"),
        [
            ModelResponse(
                tool_calls=[
                    {"id": "c1", "name": "unknown_tool", "arguments": {"text": KEY}}
                ],
                usage_present=False,
            ),
            ModelResponse(
                content="финал",
                finish_reason="stop",
                tokens_in=3,
                tokens_out=4,
                usage_present=True,
            ),
        ],
    )
    ctx = _ctx(tmp_path, cfg, env={"DEEPSEEK_API_KEY": KEY}, factory=lambda *a, **kw: transport)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = _payload(ctx)
    trace_path = payload["usage"]["trace_path"]
    assert trace_path and Path(trace_path).is_file()
    assert KEY not in ctx.stdout.getvalue()
    assert KEY not in ctx.stderr.getvalue()
    raw = Path(trace_path).read_text(encoding="utf-8")
    assert KEY not in raw
    assert payload["usage"]["retries"] == 0
    assert payload["usage"]["provider_switches"] == 0

    trace_id = Path(trace_path).stem
    show_ctx = _ctx(tmp_path, cfg, env={})
    code = main(
        ["--json", "trace", "show", trace_id, "--type", "tool_call"],
        context=show_ctx,
    )
    assert code == EXIT_OK
    shown = _payload(show_ctx)
    assert shown["count"] == 1
    assert shown["events"][0]["type"] == "tool_call"
    assert shown["events"][0]["tool"] == "unknown_tool"
    assert KEY not in show_ctx.stdout.getvalue()

    export_ctx = _ctx(tmp_path, cfg, env={})
    assert main(["trace", "export", trace_id, "--format", "md"], context=export_ctx) == EXIT_OK
    export_text = export_ctx.stdout.getvalue()
    assert "# Трасса" in export_text
    assert "tool_call" in export_text
    assert KEY not in export_text

    jsonl_ctx = _ctx(tmp_path, cfg, env={})
    assert main(["trace", "export", trace_id, "--format", "jsonl"], context=jsonl_ctx) == EXIT_OK
    lines = [line for line in jsonl_ctx.stdout.getvalue().splitlines() if line.strip()]
    assert lines and all(json.loads(line)["type"] for line in lines)


def test_trace_missing_returns_code_one(tmp_path):
    cfg = _base_config()
    ctx = _ctx(tmp_path, cfg, env={})
    code = main(["trace", "show", "нет-такой-сессии"], context=ctx)
    assert code == 1
    assert "не найдена" in ctx.stderr.getvalue()
    ctx2 = _ctx(tmp_path, cfg, env={})
    assert main(["trace", "export", "нет-такой-сессии"], context=ctx2) == 1


def test_trace_show_filters_by_turn(tmp_path):
    from prokop.trace.schema import make_event
    from prokop.trace.writer import TraceWriter

    traces = tmp_path / "home" / "traces"
    writer = TraceWriter(traces, session_id="sess-turns")
    for seq, turn_id in enumerate(("t1", "t2", "t2")):
        writer.write(
            make_event(
                "tool_call",
                session_id="sess-turns",
                turn_id=turn_id,
                seq=seq,
                tool=f"tool-{seq}",
                decision="allow",
                duration_ms=1.0,
                outcome="ok",
                result_size=2,
                result_sha256="aa",
                message_id=seq,
            )
        )
    writer.close()
    ctx = _ctx(tmp_path, _base_config(), env={})
    assert (
        main(["--json", "trace", "show", "sess-turns", "--turn", "t2"], context=ctx)
        == EXIT_OK
    )
    payload = _payload(ctx)
    assert payload["count"] == 2
    assert [event["tool"] for event in payload["events"]] == ["tool-1", "tool-2"]
    assert all(event["turn_id"] == "t2" for event in payload["events"])


def test_trace_show_and_export_work_without_key_or_network(tmp_path):
    from prokop.trace.schema import make_event
    from prokop.trace.writer import TraceWriter

    traces = tmp_path / "home" / "traces"
    writer = TraceWriter(traces, session_id="sess-local")
    writer.write(
        make_event(
            "tool_call",
            session_id="sess-local",
            turn_id="t1",
            seq=0,
            tool="echo",
            decision="allow",
            duration_ms=1.0,
            outcome="ok",
            result_size=2,
            result_sha256="aa",
            message_id=1,
        )
    )
    writer.close()
    cfg = _base_config()
    ctx = _ctx(tmp_path, cfg, env={})
    assert main(["--json", "trace", "show", "sess-local", "--type", "tool_call"], context=ctx) == EXIT_OK
    assert _payload(ctx)["count"] == 1
    ctx2 = _ctx(tmp_path, cfg, env={})
    assert main(["trace", "export", "sess-local", "--format", "md"], context=ctx2) == EXIT_OK
    assert "tool_call" in ctx2.stdout.getvalue()


def test_trace_scrubs_explicit_env_name_with_neutral_suffix(tmp_path):
    canary = "canary-neutral-credential-777"
    cfg = _base_config(
        providers={
            "retry": {"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002},
            "deepseek": {"keys": ["env:FOO_CRED"]},
        },
        trace={"enabled": True, "capture": "full"},
    )
    transport = FakeTransport(
        _registry("deepseek").get("deepseek"),
        [ModelResponse(content=f"итог содержит {canary}", usage_present=True, tokens_in=1, tokens_out=1)],
    )
    ctx = _ctx(
        tmp_path,
        cfg,
        env={"DEEPSEEK_API_KEY": KEY, "FOO_CRED": canary},
        factory=lambda *a, **kw: transport,
    )
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    trace_path = _payload(ctx)["usage"]["trace_path"]
    assert trace_path and Path(trace_path).is_file()
    raw = Path(trace_path).read_text(encoding="utf-8")
    assert canary not in raw
    assert "***" in raw, "явно настроенное имя env должно попадать в редакцию"


def test_health_file_written_by_turn_and_read_by_other_process(tmp_path):
    cfg = _base_config(
        providers={"retry": {"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002}},
    )
    failing = FakeTransport(
        _registry("deepseek").get("deepseek"),
        [ProviderError("transient", status=500, provider="deepseek", message="500")],
    )
    ctx = _ctx(tmp_path, cfg, factory=lambda *a, **kw: failing)
    assert main(["turn", "привет"], context=ctx) == EXIT_RUNTIME
    health_file = tmp_path / "home" / "state" / "health.json"
    assert health_file.is_file(), "рантайм обязан писать state/health.json при секции providers"
    assert KEY not in health_file.read_text(encoding="utf-8")

    reader_ctx = _ctx(tmp_path, cfg, env={})
    assert main(["--json", "providers", "health"], context=reader_ctx) == EXIT_OK
    data = json.loads(reader_ctx.stdout.getvalue())
    provider = data["providers"]["deepseek"]
    assert provider["failures"] >= 1
    assert provider["last_category"] == "transient"
    assert provider["state"] in {"cooldown", "ok"}
    assert KEY not in reader_ctx.stdout.getvalue()


def test_turn_without_providers_does_not_create_health_file(tmp_path):
    cfg = _base_config()
    transport = FakeTransport(_registry("deepseek").get("deepseek"), [ModelResponse(content="ok")])
    ctx = _ctx(tmp_path, cfg, factory=lambda *a, **kw: transport)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    assert not (tmp_path / "home" / "state" / "health.json").exists()


def test_chat_writes_trace_events_for_each_turn(tmp_path):
    from prokop.trace.reader import read_events

    cfg = _base_config(trace={"enabled": True, "capture": "redacted"})
    responses = [ModelResponse(content="раз"), ModelResponse(content="два")]

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        return FakeTransport(profile, [responses.pop(0)])

    ctx = _ctx(tmp_path, cfg, factory=factory)
    ctx.stdin = io.StringIO("раз\nдва\nexit\n")
    result = commands.chat(ctx)
    assert result.data["turns"] == 2
    files = list((tmp_path / "home" / "traces").glob("*.jsonl"))
    assert len(files) == 1
    events = read_events(files[0])
    model_calls = [e for e in events if e["type"] == "model_call"]
    turn_starts = [e for e in events if e["type"] == "turn_start"]
    assert len(model_calls) == 2 and len(turn_starts) == 2
    assert all(e["source"] == "cli" for e in turn_starts)
    assert len({e["turn_id"] for e in turn_starts}) == 2
    assert [e["seq"] for e in events] == list(range(len(events)))


def test_gateway_turn_writes_trace_with_source_gateway(tmp_path):
    from prokop.gateway.cache import AgentCache
    from prokop.trace.reader import read_events

    cfg = _base_config(trace={"enabled": True, "capture": "redacted"})
    ctx = _ctx(tmp_path, cfg, factory=lambda profile, api_key=None, timeout=0.0, **kw: FakeTransport(profile))
    target = commands.resolve_turn_target(ctx, cfg)
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=cfg,
    )
    result = asyncio.run(run_turn("telegram:dm:1", "привет"))
    assert result.completed is True
    files = list((tmp_path / "home" / "traces").glob("*.jsonl"))
    assert len(files) == 1
    events = read_events(files[0])
    starts = [e for e in events if e["type"] == "turn_start"]
    assert starts and starts[0]["source"] == "gateway"
    assert any(e["type"] == "model_call" for e in events)
    assert any(e["type"] == "turn_end" for e in events)


def test_run_turn_once_passes_trace_hooks_parent_turn_to_runtime(tmp_path):
    from types import SimpleNamespace

    from prokop.trace.writer import TraceWriter

    class CaptureTurn:
        last_kwargs: dict[str, Any] = {}

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            CaptureTurn.last_kwargs = kwargs

        async def run(self, prompt: str) -> Any:
            return SimpleNamespace(failed=False, final_response="ok", messages=[])

    cfg = _base_config(
        trace={"enabled": True, "capture": "redacted"},
        subagents={"enabled": True, "max_depth": 1},
    )
    ctx = _ctx(tmp_path, cfg, turn_factory=CaptureTurn)
    writer = TraceWriter(tmp_path / "home" / "traces", session_id="sess-parent", config=None)
    hooks = SimpleNamespace(emit=lambda event: None)
    result = asyncio.run(
        commands.run_turn_once(
            ctx,
            _registry("deepseek").get("deepseek"),
            KEY,
            "deepseek-chat",
            "привет",
            trace_writer=writer,
            hooks=hooks,
            session_id="sess-parent",
            turn_id="turn-parent",
        )
    )
    writer.close()
    runtime = result.session_runtime
    assert runtime is not None
    assert runtime.trace_writer is writer
    assert runtime.hooks is hooks
    assert runtime.parent_turn_id == "turn-parent"
    assert CaptureTurn.last_kwargs.get("turn_id") == "turn-parent"
    assert CaptureTurn.last_kwargs.get("hooks") is hooks


def test_build_gateway_runtime_wires_trace_retention_and_hooks(tmp_path):
    import os
    import time

    from prokop.gateway.config import gateway_config_from_dict

    cfg = _base_config(
        trace={"enabled": True, "retention_days": 1},
        gateway={
            "enabled": True,
            "platforms": {"telegram": {"enabled": True, "allow_all": True}},
        },
    )
    ctx = _ctx(
        tmp_path,
        cfg,
        env={
            "DEEPSEEK_API_KEY": KEY,
            "PROKOP_TELEGRAM_TOKEN": "123456:canary-telegram-token",
        },
    )
    gw = gateway_config_from_dict(cfg.gateway)
    runtime = commands._build_gateway_runtime(ctx, gw)
    assert runtime.trace_retention is not None
    assert runtime.lifecycle_hooks is not None
    old = tmp_path / "home" / "traces" / "old.jsonl"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('{"type": "turn_start"}\n', encoding="utf-8")
    old_time = time.time() - 3 * 86400
    os.utime(old, (old_time, old_time))
    runtime.trace_retention()
    assert not old.exists(), "ретеншн трасс вызывается в гейтвее"


def test_run_turn_once_without_trace_and_observers_does_not_discover_registry(tmp_path):
    from types import SimpleNamespace

    calls: list[str] = []

    def registry_factory():
        calls.append("registry")
        raise AssertionError("на горячем пути реестр провайдеров не создаётся")

    class Turn:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def run(self, prompt: str) -> Any:
            return SimpleNamespace(failed=False, final_response="ok", messages=[])

    cfg = _base_config()
    dispatcher, _ = commands._cli_hooks(cfg)
    assert dispatcher.registry.has_hooks() is False
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": KEY},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
        registry_factory=registry_factory,
        turn_factory=Turn,
        transport_factory=lambda profile, api_key=None, timeout=0.0, **kw: FakeTransport(profile),
    )
    asyncio.run(
        commands.run_turn_once(
            ctx,
            _registry("deepseek").get("deepseek"),
            KEY,
            "deepseek-chat",
            "привет",
            hooks=dispatcher,
        )
    )
    asyncio.run(
        commands.run_turn_once(
            ctx,
            _registry("deepseek").get("deepseek"),
            KEY,
            "deepseek-chat",
            "второй",
        )
    )
    assert calls == [], "секреты/реестр не должны собираться без trace и наблюдателей"
    dispatcher.close()


def test_usage_tokens_zero_without_usage_but_trace_model_call_null(tmp_path):
    from prokop.trace.reader import read_events

    cfg = _base_config(trace={"enabled": True, "capture": "redacted"})
    transport = FakeTransport(
        _registry("deepseek").get("deepseek"),
        [ModelResponse(content="ok", usage_present=False, tokens_in=0, tokens_out=0)],
    )
    ctx = _ctx(tmp_path, cfg, factory=lambda *a, **kw: transport)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = _payload(ctx)
    usage = payload["usage"]
    assert usage["tokens_in"] == 0
    assert usage["tokens_out"] == 0
    assert "usage_present" not in usage
    trace_path = usage["trace_path"]
    events = read_events(trace_path)
    model_calls = [event for event in events if event["type"] == "model_call"]
    assert model_calls
    assert model_calls[0]["tokens_in"] is None
    assert model_calls[0]["tokens_out"] is None


def test_gateway_runtime_shared_health_and_trace_on_turn(tmp_path):
    from prokop.trace.reader import read_events

    cfg = _base_config(
        providers={"retry": {"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002}},
        trace={"enabled": True, "capture": "redacted"},
        gateway={
            "enabled": True,
            "platforms": {"telegram": {"enabled": True, "allow_all": True}},
        },
    )
    ctx = _ctx(
        tmp_path,
        cfg,
        env={
            "DEEPSEEK_API_KEY": KEY,
            "PROKOP_TELEGRAM_TOKEN": "123456:canary-telegram-token",
        },
    )
    from prokop.gateway.config import gateway_config_from_dict

    gw = gateway_config_from_dict(cfg.gateway)
    runtime = commands._build_gateway_runtime(ctx, gw)
    result = asyncio.run(runtime.run_turn("telegram:dm:1", "привет"))
    assert result.failed is False
    assert result.final_response == "ответ"
    health_file = tmp_path / "home" / "state" / "health.json"
    assert health_file.is_file()
    assert KEY not in health_file.read_text(encoding="utf-8")
    files = list((tmp_path / "home" / "traces").glob("*.jsonl"))
    assert len(files) == 1
    events = read_events(files[0])
    starts = [e for e in events if e["type"] == "turn_start"]
    assert starts and starts[0]["source"] == "gateway"
