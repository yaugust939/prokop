"""Тесты CLI устойчивости T09: usage-поля, фолбэк, трасса, секреты."""

from __future__ import annotations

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
