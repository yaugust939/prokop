"""Тесты RoutedTransport: fallback, бюджет, стоимость, usage (без сети)."""

from __future__ import annotations

import asyncio

import pytest

from prokop.config import Config
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.budget import BudgetExhaustedError, read_ledger
from prokop.routing.classifier import TaskRequest
from prokop.routing.router import build_routing_session
from prokop.routing.routed_transport import RoutedTransport
from prokop.transport.base import ModelResponse, TransportConfig

ENV = {"DEEPSEEK_API_KEY": "dummy-key-for-tests"}


def make_registry() -> ProviderRegistry:
    reg = ProviderRegistry()
    reg.register(
        ProviderProfile(
            name="deepseek",
            api_mode="chat_completions",
            env_vars=["DEEPSEEK_API_KEY"],
        )
    )
    reg.register(ProviderProfile(name="local", api_mode="chat_completions", env_vars=[]))
    return reg


class ScriptedTransport:
    """Фейковый транспорт: очередь исходов по имени модели."""

    def __init__(self, outcomes, log, seen):
        self.outcomes = {k: list(v) for k, v in outcomes.items()}
        self.log = log
        self.seen = seen
        self.closed = False

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.log.append(config.model)
        self.seen.append(config)
        queue = self.outcomes.get(config.model) or []
        if not queue:
            return ModelResponse(content="пусто")
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def close(self) -> None:
        self.closed = True


def _spec(in_per_1k=1.0, out_per_1k=2.0, **extra):
    data = {"provider": "deepseek", "input_per_1k": in_per_1k, "output_per_1k": out_per_1k}
    data.update(extra)
    return data


def make_session(
    tmp_path,
    *,
    outcomes,
    models=None,
    routes=None,
    budget=None,
    env=None,
    fallback_on=None,
):
    models = models or {
        "primary-model": _spec(1.0, 2.0),
        "fallback-model": _spec(0.5, 1.0),
    }
    routes = routes or {"text": ["primary-model", "fallback-model"]}
    section = {"enabled": True, "models": models, "routes": routes}
    if budget is not None:
        section["budget"] = budget
    if fallback_on is not None:
        section["fallback_on"] = fallback_on
    config = Config.from_dict({"router": section})
    log: list[str] = []
    seen: list[TransportConfig] = []
    factory_calls: list[tuple[str, object]] = []
    timeouts: list[object] = []

    def factory(profile, api_key=None, timeout=None, **kwargs):
        factory_calls.append((profile.name, api_key))
        timeouts.append(timeout)
        return ScriptedTransport(outcomes, log, seen)

    session = build_routing_session(
        config,
        make_registry(),
        ENV if env is None else env,
        tmp_path,
        transport_factory=factory,
        config_tz="UTC",
    )
    assert session is not None
    session._test_timeouts = timeouts  # type: ignore[attr-defined]
    return session, log, seen, factory_calls


def call_cfg(model: str) -> TransportConfig:
    return TransportConfig(model=model, messages=[{"role": "user", "content": "привет"}])


def test_fallback_429_to_second_model_and_usage(tmp_path):
    session, log, seen, factory_calls = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("429 rate limit")],
            "fallback-model": [
                ModelResponse(content="ответ", tokens_in=1000, tokens_out=500)
            ],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    assert decision.model == "primary-model"
    transport = RoutedTransport(decision, session=session)
    response = asyncio.run(transport.call(call_cfg(decision.model)))

    assert response.content == "ответ"
    assert response.model == "fallback-model"
    assert response.provider == "deepseek"
    # 1000 * 0.5/1000 + 500 * 1.0/1000 = 1.0
    assert response.cost == pytest.approx(1.0)
    assert log == ["primary-model", "fallback-model"]
    assert len(factory_calls) == 1, "транспорт кешируется по провайдеру"

    usage = transport.usage_snapshot()
    assert usage["calls"] == 2
    assert usage["tokens_in"] == 1000
    assert usage["tokens_out"] == 500
    assert usage["cost"] == pytest.approx(1.0)
    assert usage["cost_known"] is True
    assert set(usage["models"]) == {"primary-model", "fallback-model"}
    assert usage["models"]["fallback-model"]["calls"] == 1
    assert usage["models"]["fallback-model"]["tokens_in"] == 1000
    assert usage["models"]["fallback-model"]["cost"] == pytest.approx(1.0)
    assert usage["models"]["primary-model"]["calls"] == 1
    assert usage["fallbacks"] == [
        {"from": "primary-model", "to": "fallback-model", "error_kind": "transient"}
    ]

    # Известная цена списана в дневной ledger.
    assert read_ledger(session.budget.ledger_path)["spent"] == pytest.approx(1.0)


def test_fallback_billing_402(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("402 payment required: billing")],
            "fallback-model": [ModelResponse(content="после 402", tokens_in=10, tokens_out=5)],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    response = asyncio.run(transport.call(call_cfg(decision.model)))

    assert response.content == "после 402"
    assert response.model == "fallback-model"
    assert log == ["primary-model", "fallback-model"]
    assert transport.usage_snapshot()["fallbacks"][0]["error_kind"] == "billing"


def test_invalid_request_does_not_fallback(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("400 bad request: invalid")],
            "fallback-model": [ModelResponse(content="не должен вызваться")],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(RuntimeError, match="400"):
        asyncio.run(transport.call(call_cfg(decision.model)))

    assert log == ["primary-model"]
    usage = transport.usage_snapshot()
    assert usage["calls"] == 1
    assert usage["fallbacks"] == []
    assert not session.budget.ledger_path.exists(), "неуспешный вызов не пишет ledger"


def test_local_error_is_propagated_without_fallback(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [ValueError("локальная ошибка")],
            "fallback-model": [ModelResponse(content="не должен вызваться")],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(ValueError):
        asyncio.run(transport.call(call_cfg(decision.model)))
    assert log == ["primary-model"]


def test_fallback_on_limits_switchable_kinds(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("429 rate limit")],
            "fallback-model": [ModelResponse(content="не должен вызваться")],
        },
        fallback_on=["billing"],
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(RuntimeError, match="429"):
        asyncio.run(transport.call(call_cfg(decision.model)))
    assert log == ["primary-model"]


def test_all_candidates_failed_raises_last_error(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("429 первая модель")],
            "fallback-model": [RuntimeError("429 вторая модель")],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(RuntimeError, match="вторая модель"):
        asyncio.run(transport.call(call_cfg(decision.model)))

    assert log == ["primary-model", "fallback-model"]
    usage = transport.usage_snapshot()
    assert usage["calls"] == 2
    assert usage["tokens_in"] == 0
    assert usage["tokens_out"] == 0
    assert len(usage["fallbacks"]) == 1
    assert set(usage["models"]) == {"primary-model", "fallback-model"}


def test_unknown_price_gives_none_cost_and_no_ledger(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        models={"primary-model": {"provider": "deepseek"}},
        routes={"text": ["primary-model"]},
        outcomes={
            "primary-model": [
                ModelResponse(content="ответ", tokens_in=1000, tokens_out=500)
            ]
        },
    )
    decision = session.decide(TaskRequest("привет"))
    assert decision.priced is False
    transport = RoutedTransport(decision, session=session)
    response = asyncio.run(transport.call(call_cfg(decision.model)))

    assert response.content == "ответ"
    assert response.model == "primary-model"
    assert response.provider == "deepseek"
    assert response.cost is None
    usage = transport.usage_snapshot()
    assert usage["cost"] is None
    assert usage["cost_known"] is False
    assert usage["models"]["primary-model"]["cost"] is None
    assert usage["models"]["primary-model"]["cost_known"] is False
    assert not session.budget.ledger_path.exists(), "неизвестная цена не меняет ledger"


def test_budget_refuse_blocks_before_transport_with_zero_calls(tmp_path):
    session, log, _, factory_calls = make_session(
        tmp_path,
        budget={"session_limit": 1.0, "on_exhausted": "refuse"},
        outcomes={
            "primary-model": [ModelResponse(content="не должен вызваться")],
            "fallback-model": [ModelResponse(content="не должен вызваться")],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    assert decision.model == "primary-model"

    # расход исчерпывает лимит до вызова транспорта
    session.budget.consume(1.0)
    spent_before = read_ledger(session.budget.ledger_path)["spent"]
    assert spent_before == pytest.approx(1.0)

    transport = RoutedTransport(decision, session=session)
    with pytest.raises(BudgetExhaustedError) as exc:
        asyncio.run(transport.call(call_cfg(decision.model)))

    assert "бюджет исчерпан" in str(exc.value)
    assert log == [], "транспорт не вызывался"
    assert factory_calls == [], "фабрика транспорта не вызывалась"
    assert transport.usage_snapshot()["calls"] == 0
    assert read_ledger(session.budget.ledger_path)["spent"] == pytest.approx(1.0)


def test_budget_downgrade_switches_to_cheapest(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        budget={"session_limit": 1.0, "on_exhausted": "downgrade"},
        outcomes={
            "primary-model": [ModelResponse(content="дорогая")],
            "fallback-model": [
                ModelResponse(content="дешёвая", tokens_in=1000, tokens_out=500)
            ],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    assert decision.model == "primary-model"
    session.budget.consume(1.0)

    transport = RoutedTransport(decision, session=session)
    response = asyncio.run(transport.call(call_cfg(decision.model)))

    assert response.content == "дешёвая"
    assert response.model == "fallback-model"
    assert response.cost == pytest.approx(1.0)
    assert log == ["fallback-model"]
    usage = transport.usage_snapshot()
    assert set(usage["models"]) == {"fallback-model"}
    assert usage["fallbacks"] == []
    # 1.0 (исходный расход) + 1.0 (цена дешёвой модели)
    assert read_ledger(session.budget.ledger_path)["spent"] == pytest.approx(2.0)


def test_budget_downgrade_refuses_when_already_cheapest(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        budget={"session_limit": 1.0, "on_exhausted": "downgrade"},
        models={"fallback-model": _spec(0.5, 1.0)},
        routes={"text": ["fallback-model"]},
        outcomes={"fallback-model": [ModelResponse(content="не должен вызваться")]},
    )
    decision = session.decide(TaskRequest("привет"))
    session.budget.consume(1.0)
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(BudgetExhaustedError):
        asyncio.run(transport.call(call_cfg(decision.model)))
    assert log == []


def test_sticky_index_does_not_return_to_failed_model(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        outcomes={
            "primary-model": [RuntimeError("429 rate limit")],
            "fallback-model": [
                ModelResponse(content="первый", tokens_in=10, tokens_out=5),
                ModelResponse(content="второй", tokens_in=20, tokens_out=10),
            ],
        },
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    first = asyncio.run(transport.call(call_cfg(decision.model)))
    second = asyncio.run(transport.call(call_cfg(decision.model)))

    assert first.content == "первый" and second.content == "второй"
    assert log == ["primary-model", "fallback-model", "fallback-model"]
    usage = transport.usage_snapshot()
    assert usage["calls"] == 3
    assert usage["tokens_in"] == 30
    assert usage["tokens_out"] == 15
    assert len(usage["fallbacks"]) == 1


def test_spec_params_applied_when_not_set_in_call_config(tmp_path):
    session, log, seen, _ = make_session(
        tmp_path,
        models={
            "primary-model": _spec(max_tokens=1234, temperature=0.3, reasoning_effort="low")
        },
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [ModelResponse(content="ок")]},
    )
    decision = session.decide(TaskRequest("привет"))
    assert decision.params == {
        "max_tokens": 1234,
        "temperature": 0.3,
        "reasoning_effort": "low",
    }
    transport = RoutedTransport(decision, session=session)
    sent = TransportConfig(model="чужое-имя", messages=[{"role": "user", "content": "x"}])
    asyncio.run(transport.call(sent))

    assert log == ["primary-model"]
    assert seen[0].model == "primary-model"
    assert seen[0].max_tokens == 1234
    assert seen[0].temperature == 0.3
    assert seen[0].reasoning_effort == "low"
    assert seen[0].messages == [{"role": "user", "content": "x"}]

    # Транспорт с профилем, поддерживающим reasoning, кладёт поле в тело;
    # без поддержки — fail-safe опускает его.
    from prokop.transport.base import ModelResponse as _MR, ModelTransport

    class _Capture(ModelTransport):
        async def call(self, config):  # pragma: no cover
            return _MR(content="ok")

    supported = _Capture(ProviderProfile(name="p", supports_reasoning=True))
    body = supported.prepare_request(
        TransportConfig(
            model="primary-model",
            messages=[{"role": "user", "content": "x"}],
            reasoning_effort="low",
        )
    )
    assert body["reasoning_effort"] == "low"

    unsupported = _Capture(ProviderProfile(name="local"))
    body_plain = unsupported.prepare_request(
        TransportConfig(
            model="primary-model",
            messages=[{"role": "user", "content": "x"}],
            reasoning_effort="low",
        )
    )
    assert "reasoning_effort" not in body_plain

    # явные параметры вызова не перетираются
    explicit = TransportConfig(
        model="primary-model",
        messages=[{"role": "user", "content": "y"}],
        max_tokens=999,
        temperature=1.0,
    )
    asyncio.run(transport.call(explicit))
    assert seen[1].max_tokens == 999
    assert seen[1].temperature == 1.0


def test_route_spec_reasoning_effort_overrides_call_config(tmp_path):
    session, log, seen, _ = make_session(
        tmp_path,
        models={"primary-model": _spec(reasoning_effort="low")},
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [ModelResponse(content="ок")]},
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    sent = TransportConfig(
        model="primary-model",
        messages=[{"role": "user", "content": "x"}],
        reasoning_effort="high",
    )
    asyncio.run(transport.call(sent))

    assert log == ["primary-model"]
    assert seen[0].reasoning_effort == "low"


def test_route_spec_none_keeps_call_config_reasoning_effort(tmp_path):
    session, log, seen, _ = make_session(
        tmp_path,
        models={"primary-model": _spec()},
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [ModelResponse(content="ок")]},
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    sent = TransportConfig(
        model="primary-model",
        messages=[{"role": "user", "content": "x"}],
        reasoning_effort="high",
    )
    asyncio.run(transport.call(sent))

    assert log == ["primary-model"]
    assert seen[0].reasoning_effort == "high"


def test_transport_factory_receives_timeout_180(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        models={"primary-model": _spec()},
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [ModelResponse(content="ок")]},
    )
    assert session.transport_timeout == 180.0
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    asyncio.run(transport.call(call_cfg(decision.model)))
    assert session._test_timeouts == [180.0]  # type: ignore[attr-defined]
    assert log == ["primary-model"]


def test_usage_snapshot_unknown_cost_for_failed_only_calls(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        models={"primary-model": {"provider": "deepseek"}},
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [RuntimeError("429 rate limit")]},
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)
    with pytest.raises(RuntimeError):
        asyncio.run(transport.call(call_cfg(decision.model)))
    usage = transport.usage_snapshot()
    assert usage["calls"] == 1
    assert usage["cost"] is None
    assert usage["cost_known"] is False
    entry = usage["models"]["primary-model"]
    assert entry["calls"] == 1
    assert entry["cost"] is None
    assert entry["cost_known"] is False
    assert log == ["primary-model"]


def test_session_build_transport_and_close(tmp_path):
    session, log, _, _ = make_session(
        tmp_path,
        models={"primary-model": _spec()},
        routes={"text": ["primary-model"]},
        outcomes={"primary-model": [ModelResponse(content="ок")]},
    )
    decision = session.decide(TaskRequest("привет"))
    transport = session.build_transport(decision)
    assert isinstance(transport, RoutedTransport)
    asyncio.run(transport.call(call_cfg(decision.model)))
    inner = transport._transports["deepseek"]
    asyncio.run(transport.close())
    assert inner.closed is True
