"""Тесты решения о модели: Router.decide и RoutingSession (без сети)."""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.budget import BudgetExhaustedError, CostBudget
from prokop.routing.classifier import TaskRequest
from prokop.routing.config import RouterConfig, router_config_from_dict
from prokop.routing.router import (
    ModelDecision,
    ModelRef,
    Router,
    RoutingError,
    build_routing_session,
)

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
    reg.register(
        ProviderProfile(
            name="anthropic-messages",
            api_mode="anthropic_messages",
            env_vars=[],
        )
    )
    reg.register(
        ProviderProfile(name="local", api_mode="chat_completions", env_vars=[])
    )
    return reg


def model_spec(provider="deepseek", **extra):
    data = {
        "provider": provider,
        "input_per_1k": 1.0,
        "output_per_1k": 2.0,
    }
    data.update(extra)
    return data


def make_router(
    models,
    routes,
    *,
    env=None,
    budget=None,
    require_enabled=True,
    **section_extra,
):
    reg = make_registry()
    section = {
        "enabled": require_enabled,
        "models": models,
        "routes": routes,
    }
    section.update(section_extra)
    config = router_config_from_dict(section, registry=reg)
    return Router(config, reg, env=ENV if env is None else env, budget=budget), config


def test_code_route_picks_first_model_and_chain_rest():
    router, _ = make_router(
        {
            "m-code": model_spec(max_tokens=2048, temperature=0.2),
            "m-text": model_spec(),
        },
        {
            "text": ["m-text"],
            "code": ["m-code", "m-text"],
        },
    )
    decision = router.decide(TaskRequest("напиши функцию на python"))
    assert isinstance(decision, ModelDecision)
    assert decision.task_kind == "code"
    assert decision.model == "m-code"
    assert decision.provider == "deepseek"
    assert decision.reason == "route:code#0"
    assert decision.chain == (ModelRef(model="m-text", provider="deepseek"),)
    assert decision.priced is True
    assert decision.params["max_tokens"] == 2048
    assert decision.params["temperature"] == 0.2
    assert decision.params["reasoning_effort"] is None
    assert decision.skipped == []


def test_missing_kind_route_uses_text_with_default_reason():
    router, _ = make_router(
        {"m-text": model_spec()},
        {"text": ["m-text"]},
    )
    decision = router.decide(TaskRequest("напиши функцию на python"))
    assert decision.task_kind == "code"
    assert decision.model == "m-text"
    assert decision.reason == "route:default-text:code#0"
    assert decision.chain == ()


def test_plain_text_route():
    router, _ = make_router(
        {"m-text": model_spec()},
        {"text": ["m-text"]},
    )
    decision = router.decide(TaskRequest("привет"))
    assert decision.task_kind == "text"
    assert decision.reason == "route:text#0"


# --- причины пропуска ------------------------------------------------------


def test_skip_no_key_and_require_keys_false():
    router, _ = make_router(
        {"m": model_spec()},
        {"text": ["m"]},
        env={},
    )
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("привет"))
    assert exc.value.skipped == [{"model": "m", "reason": "no_key:deepseek"}]
    assert "no_key:deepseek" in str(exc.value)
    assert "dummy-key-for-tests" not in str(exc.value)

    decision = router.decide(TaskRequest("привет"), require_keys=False)
    assert decision.model == "m"
    assert decision.reason == "route:text#0"


def test_local_provider_without_env_vars_needs_no_key():
    router, _ = make_router(
        {"m-local": model_spec(provider="local")},
        {"text": ["m-local"]},
        env={},
    )
    decision = router.decide(TaskRequest("привет"))
    assert decision.model == "m-local"
    assert decision.provider == "local"


def test_skip_unsupported_api():
    router, _ = make_router(
        {"m": model_spec(provider="anthropic-messages")},
        {"text": ["m"]},
        env={},
    )
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("привет"))
    assert exc.value.skipped == [
        {"model": "m", "reason": "unsupported_api:anthropic_messages"}
    ]


def test_skip_no_vision_and_next_vision_model_wins():
    router, _ = make_router(
        {
            "m-plain": model_spec(vision=False),
            "m-vl": model_spec(vision=True),
        },
        {"text": ["m-plain"], "vision": ["m-plain", "m-vl"]},
    )
    decision = router.decide(TaskRequest("что на картинке?", has_vision=True))
    assert decision.task_kind == "vision"
    assert decision.model == "m-vl"
    assert decision.reason == "route:vision#1"
    assert decision.skipped == [{"model": "m-plain", "reason": "no_vision"}]
    assert decision.chain == ()


def test_skip_no_context_length():
    router, _ = make_router(
        {"m": model_spec()},
        {"text": ["m"], "long_context": ["m"]},
    )
    request = TaskRequest("", context_chars=72000)  # 24000 токенов
    with pytest.raises(RoutingError) as exc:
        router.decide(request)
    assert exc.value.task_kind == "long_context"
    assert exc.value.skipped == [{"model": "m", "reason": "no_context_length"}]


def test_skip_context_length_and_boundary_fits():
    router, _ = make_router(
        {"m": model_spec(context_length=1000)},
        {"text": ["m"], "long_context": ["m"]},
        long_context_tokens=1000,
    )
    # estimate_tokens(3003) == 1001 > 1000 — не вмещается
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("", context_chars=3003))
    assert exc.value.task_kind == "long_context"
    assert exc.value.skipped == [{"model": "m", "reason": "context_length"}]

    # estimate_tokens(3000) == 1000 — ровно помещается
    decision = router.decide(TaskRequest("", context_chars=3000))
    assert decision.task_kind == "long_context"
    assert decision.model == "m"
    assert decision.reason == "route:long_context#0"


def test_skip_no_price_when_budget_active(tmp_path):
    budget = CostBudget(
        session_limit=10.0, home=tmp_path, today_fn=lambda: "2026-12-14"
    )
    router, _ = make_router(
        {"free": {"provider": "deepseek"}},
        {"text": ["free"]},
        budget=budget,
    )
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("привет"))
    assert exc.value.skipped == [{"model": "free", "reason": "no_price"}]


def test_unpriced_model_allowed_when_budget_inactive():
    router, _ = make_router(
        {"free": {"provider": "deepseek"}},
        {"text": ["free"]},
    )
    decision = router.decide(TaskRequest("привет"))
    assert decision.model == "free"
    assert decision.priced is False


def test_all_skipped_lists_every_reason():
    router, _ = make_router(
        {
            "m-api": model_spec(provider="anthropic-messages"),
            "m-plain": model_spec(vision=False),
        },
        {"text": ["m-plain"], "vision": ["m-api", "m-plain"]},
    )
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("картинка", has_vision=True))
    assert exc.value.skipped == [
        {"model": "m-api", "reason": "unsupported_api:anthropic_messages"},
        {"model": "m-plain", "reason": "no_vision"},
    ]
    assert "m-api" in str(exc.value) and "m-plain" in str(exc.value)


def test_empty_route_raises_routing_error():
    reg = make_registry()
    config = RouterConfig(
        enabled=True,
        models={"m": router_config_from_dict(
            {"enabled": True, "models": {"m": model_spec()}, "routes": {"text": ["m"]}},
            registry=reg,
        ).models["m"]},
        routes={},
    )
    router = Router(config, reg, env=ENV)
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("привет"))
    assert exc.value.skipped == []


# --- выключенный роутер ----------------------------------------------------


def test_disabled_router_returns_none_session_and_decide_raises(tmp_path):
    reg = make_registry()
    empty = Config.from_dict({})
    assert build_routing_session(empty, reg, ENV, tmp_path) is None
    disabled = Config.from_dict({"router": {"enabled": False}})
    assert build_routing_session(disabled, reg, ENV, tmp_path) is None

    router = Router(router_config_from_dict({"enabled": False}), reg, env=ENV)
    with pytest.raises(RoutingError) as exc:
        router.decide(TaskRequest("привет"))
    assert "выключен" in str(exc.value)


# --- бюджет ----------------------------------------------------------------


def _exhausted_budget(tmp_path, *, mode: str, limit: float = 1.0) -> CostBudget:
    budget = CostBudget(
        session_limit=limit,
        on_exhausted=mode,
        home=tmp_path,
        today_fn=lambda: "2026-12-14",
    )
    budget.consume(limit)
    return budget


def test_refuse_raises_budget_exhausted_before_choice(tmp_path):
    budget = _exhausted_budget(tmp_path, mode="refuse")
    router, _ = make_router(
        {"m1": model_spec(), "m2": model_spec()},
        {"text": ["m1", "m2"]},
        budget=budget,
    )
    with pytest.raises(BudgetExhaustedError) as exc:
        router.decide(TaskRequest("привет"))
    assert "бюджет исчерпан" in str(exc.value)
    assert exc.value.scope == "session"


def test_downgrade_picks_cheapest_model(tmp_path):
    budget = _exhausted_budget(tmp_path, mode="downgrade")
    router, _ = make_router(
        {
            "expensive": model_spec(input_per_1k=1.0, output_per_1k=2.0),
            "cheap": model_spec(input_per_1k=0.5, output_per_1k=1.0),
        },
        {"text": ["expensive", "cheap"]},
        budget=budget,
    )
    decision = router.decide(TaskRequest("привет"))
    assert decision.model == "cheap"
    assert decision.reason == "budget:downgrade"
    assert decision.priced is True
    assert decision.chain == (ModelRef(model="expensive", provider="deepseek"),)


def test_downgrade_when_already_cheapest_raises(tmp_path):
    budget = _exhausted_budget(tmp_path, mode="downgrade")
    router, _ = make_router(
        {
            "cheap": model_spec(input_per_1k=0.5, output_per_1k=1.0),
            "expensive": model_spec(input_per_1k=1.0, output_per_1k=2.0),
        },
        {"text": ["cheap", "expensive"]},
        budget=budget,
    )
    with pytest.raises(BudgetExhaustedError):
        router.decide(TaskRequest("привет"))


def test_downgrade_ignores_unpriced_models(tmp_path):
    budget = _exhausted_budget(tmp_path, mode="downgrade")
    router, _ = make_router(
        {
            "free": {"provider": "deepseek"},
            "priced": model_spec(input_per_1k=0.5, output_per_1k=1.0),
        },
        {"text": ["free", "priced"]},
        budget=budget,
    )
    with pytest.raises(BudgetExhaustedError):
        router.decide(TaskRequest("привет"))


# --- сессия, детерминизм, отсутствие сети ---------------------------------


def test_build_routing_session_collects_parts(tmp_path):
    reg = make_registry()
    section = {
        "enabled": True,
        "models": {"m": model_spec()},
        "routes": {"text": ["m"]},
        "budget": {"session_limit": 5.0, "on_exhausted": "refuse"},
    }
    config = Config.from_dict(
        {
            "model": {"api_key_env": "DEEPSEEK_API_KEY"},
            "timezone": "UTC",
            "router": section,
        }
    )

    def factory(profile, api_key=None):
        raise AssertionError("фабрика не должна вызываться при decide")

    session = build_routing_session(
        config, reg, ENV, tmp_path, transport_factory=factory
    )
    assert session is not None
    assert session.config.enabled is True
    assert session.config.routes["text"] == ("m",)
    assert session.home == tmp_path
    assert session.api_key_env == "DEEPSEEK_API_KEY"
    assert session.config_tz == "UTC"
    assert session.router_config is session.config
    assert session.budget.session_limit == 5.0
    assert session.budget.on_exhausted == "refuse"
    decision = session.decide(TaskRequest("привет"))
    assert decision.model == "m"


def test_build_routing_session_invalid_section_raises_config_error(tmp_path):
    reg = make_registry()
    config = Config.from_dict({"router": {"enabled": True, "models": {}, "routes": {}}})
    with pytest.raises(ConfigError):
        build_routing_session(config, reg, ENV, tmp_path)


def test_routing_session_repr_hides_env_secrets(tmp_path):
    reg = make_registry()
    config = Config.from_dict(
        {
            "router": {
                "enabled": True,
                "models": {"m": model_spec()},
                "routes": {"text": ["m"]},
            }
        }
    )
    secret = "super-secret-key-value"
    session = build_routing_session(
        config, reg, {"DEEPSEEK_API_KEY": secret}, tmp_path
    )
    assert session is not None
    assert secret not in repr(session)
    assert secret not in str(session)


def test_downgrade_decision_marks_flag_and_second_decide_refuses(tmp_path):
    budget = _exhausted_budget(tmp_path, mode="downgrade")
    router, _ = make_router(
        {
            "expensive": model_spec(input_per_1k=1.0, output_per_1k=2.0),
            "cheap": model_spec(input_per_1k=0.5, output_per_1k=1.0),
        },
        {"text": ["expensive", "cheap"]},
        budget=budget,
    )
    decision = router.decide(TaskRequest("привет"))
    assert decision.model == "cheap"
    assert decision.budget_downgraded is True
    assert decision.to_dict().get("reason") == "budget:downgrade"

    budget.mark_downgrade_used()
    with pytest.raises(BudgetExhaustedError):
        router.decide(TaskRequest("привет"))


def test_decision_is_deterministic():
    router, _ = make_router(
        {
            "m-code": model_spec(),
            "m-text": model_spec(),
            "m-vl": model_spec(vision=True),
        },
        {"text": ["m-text"], "code": ["m-code", "m-text"], "vision": ["m-vl"]},
    )
    request = TaskRequest("напиши функцию на python")
    first = router.decide(request)
    second = router.decide(request)
    assert first == second
    assert first.to_dict() == second.to_dict()
    assert first.to_dict()["chain"] == [{"model": "m-text", "provider": "deepseek"}]

    vision = router.decide(TaskRequest("фото", has_vision=True))
    assert vision.model == "m-vl"
