"""Тесты бюджета стоимости, дневного ledger и стоимости ответа в ходе."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from prokop.loop.budgets import Budgets
from prokop.loop.turn import AgentTurn
from prokop.routing import budget as budget_mod
from prokop.routing.budget import (
    BudgetExhaustedError,
    CostBudget,
    cost_ledger_path,
    read_ledger,
)
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.providers.profile import ProviderProfile


class FakeTransport(ModelTransport):
    def __init__(self, responses: list[ModelResponse]):
        super().__init__(ProviderProfile(name="fake"))
        self.responses = list(responses)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        if not self.responses:
            return ModelResponse(content="пусто")
        return self.responses.pop(0)


def _read_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- лимиты сессии и дня ---------------------------------------------------


def test_session_limit_refuses_before_next_call(tmp_path):
    budget = CostBudget(
        session_limit=2.0,
        home=tmp_path,
        today_fn=lambda: "2026-12-14",
    )
    budget.check()  # до расхода — чисто
    assert budget.consume(2.0) == 2.0
    assert budget.exceeded() == "session"
    with pytest.raises(BudgetExhaustedError) as exc:
        budget.check()
    assert "бюджет исчерпан" in str(exc.value)
    assert exc.value.scope == "session"
    assert exc.value.limit == 2.0
    assert exc.value.spent == 2.0


def test_daily_limit_across_budget_instances(tmp_path):
    today = lambda: "2026-12-14"  # noqa: E731
    first = CostBudget(daily_limit=1.5, home=tmp_path, today_fn=today)
    assert first.consume(1.0) == 1.0
    first.check()
    assert first.consume(0.5) == 0.5
    assert first.exceeded() == "daily"
    with pytest.raises(BudgetExhaustedError) as exc:
        first.check()
    assert exc.value.scope == "daily"
    assert "бюджет исчерпан" in str(exc.value)

    # новый процесс/сессия видит тот же дневной расход из ledger
    second = CostBudget(daily_limit=1.5, home=tmp_path, today_fn=today)
    assert second.session_spent == 0.0
    assert second.daily_spent() == 1.5
    with pytest.raises(BudgetExhaustedError):
        second.check()


def test_day_rollover_resets_daily_but_not_session(tmp_path):
    day = ["2026-12-14"]
    budget = CostBudget(
        session_limit=100.0,
        daily_limit=2.0,
        home=tmp_path,
        today_fn=lambda: day[0],
    )
    budget.consume(2.0)
    assert budget.exceeded() == "daily"
    assert _read_file(budget.ledger_path) == {"date": "2026-12-14", "spent": 2.0}

    day[0] = "2026-12-15"
    assert budget.exceeded() is None
    assert budget.daily_spent() == 0.0
    assert budget.session_spent == 2.0
    budget.check()
    budget.consume(1.0)
    assert _read_file(budget.ledger_path) == {"date": "2026-12-15", "spent": 1.0}


def test_session_limit_zero_usage_passes(tmp_path):
    budget = CostBudget(session_limit=0.5, daily_limit=10.0, home=tmp_path, today_fn=lambda: "2026-12-14")
    budget.check()
    budget.consume(0.25)
    budget.check()
    assert budget.exceeded() is None


def test_none_cost_is_not_consumed(tmp_path):
    budget = CostBudget(session_limit=1.0, daily_limit=1.0, home=tmp_path, today_fn=lambda: "2026-12-14")
    assert budget.consume(None) == 0.0
    assert budget.session_spent == 0.0
    assert budget.daily_spent() == 0.0
    assert not budget.ledger_path.exists(), "неизвестная цена не создаёт ledger"
    assert budget.exceeded() is None


def test_zero_and_negative_cost_are_ignored(tmp_path):
    budget = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    assert budget.consume(0.0) == 0.0
    assert budget.consume(-5.0) == 0.0
    assert not budget.ledger_path.exists()


def test_invalid_on_exhausted_raises(tmp_path):
    with pytest.raises(ValueError):
        CostBudget(on_exhausted="allow", home=tmp_path)


def test_on_exhausted_downgrade_is_kept(tmp_path):
    budget = CostBudget(on_exhausted="downgrade", home=tmp_path)
    assert budget.on_exhausted == "downgrade"
    assert budget.snapshot()["on_exhausted"] == "downgrade"


# --- ledger: формат, атомарность, путь ------------------------------------


def test_ledger_path_and_format(tmp_path):
    budget = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    budget.consume(1.25)
    path = cost_ledger_path(tmp_path)
    assert path == tmp_path / "usage" / "cost.json"
    assert budget.ledger_path == path
    assert _read_file(path) == {"date": "2026-12-14", "spent": 1.25}
    assert read_ledger(path) == {"date": "2026-12-14", "spent": 1.25}


def test_ledger_write_is_atomic_and_keeps_old_on_failure(tmp_path, monkeypatch):
    budget = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    budget.consume(1.0)
    path = budget.ledger_path
    before = path.read_text(encoding="utf-8")

    def broken_replace(src, dst):
        raise OSError("диск недоступен")

    monkeypatch.setattr(budget_mod.os, "replace", broken_replace)
    with pytest.raises(OSError):
        budget.consume(5.0)

    assert path.read_text(encoding="utf-8") == before
    leftovers = list(path.parent.glob("*.tmp"))
    assert leftovers == [], "временный файл не должен оставаться после сбоя"
    assert read_ledger(path)["spent"] == 1.0


def test_ledger_needs_no_tmp_files_after_success(tmp_path):
    budget = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    budget.consume(1.0)
    budget.consume(2.0)
    assert list(budget.ledger_path.parent.glob("*.tmp")) == []
    assert _read_file(budget.ledger_path)["spent"] == 3.0


def test_parallel_consume_does_not_lose_spendings(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def make():
        return CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: make().consume(1.0), range(8)))
    assert read_ledger(cost_ledger_path(tmp_path))["spent"] == 8.0


def test_read_ledger_handles_missing_and_broken(tmp_path):
    path = tmp_path / "usage" / "cost.json"
    assert read_ledger(path) == {"date": None, "spent": 0.0}
    path.parent.mkdir(parents=True)
    path.write_text("{не json", encoding="utf-8")
    assert read_ledger(path)["spent"] == 0.0
    path.write_text('{"date": "2026-12-14", "spent": -3}', encoding="utf-8")
    assert read_ledger(path) == {"date": "2026-12-14", "spent": 0.0}


def test_snapshot_shape(tmp_path):
    budget = CostBudget(
        session_limit=10.0,
        daily_limit=20.0,
        home=tmp_path,
        today_fn=lambda: "2026-12-14",
    )
    budget.consume(2.5)
    snap = budget.snapshot()
    assert snap["date"] == "2026-12-14"
    assert snap["active"] is True
    assert snap["session_spent"] == 2.5
    assert snap["session_limit"] == 10.0
    assert snap["session_exceeded"] is False
    assert snap["daily_spent"] == 2.5
    assert snap["daily_limit"] == 20.0
    assert snap["daily_exceeded"] is False
    assert snap["on_exhausted"] == "refuse"
    assert snap["ledger_path"] == str(tmp_path / "usage" / "cost.json")


def test_mark_downgrade_used_persists_marker_and_keeps_spent(tmp_path):
    budget = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    budget.consume(1.0)
    assert budget.downgrade_used is False
    budget.mark_downgrade_used()
    raw = _read_file(budget.ledger_path)
    assert raw == {"date": "2026-12-14", "spent": 1.0, "downgrade_used": True}
    assert read_ledger(budget.ledger_path) == {"date": "2026-12-14", "spent": 1.0}
    assert budget.downgrade_used is True

    fresh = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-14")
    assert fresh.downgrade_used is True
    fresh.consume(0.5)
    raw = _read_file(fresh.ledger_path)
    assert raw == {"date": "2026-12-14", "spent": 1.5, "downgrade_used": True}

    # Новая дата — отметка даунгрейда сбрасывается.
    next_day = CostBudget(home=tmp_path, today_fn=lambda: "2026-12-15")
    assert next_day.downgrade_used is False


def test_ignore_ledger_preview_does_not_touch_file(tmp_path):
    path = tmp_path / "usage" / "cost.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"date": "2026-12-14", "spent": 5.0}', encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    budget = CostBudget(
        session_limit=1.0,
        daily_limit=1.0,
        home=tmp_path,
        today_fn=lambda: "2026-12-14",
        ignore_ledger=True,
    )
    assert budget.exceeded() is None
    assert budget.downgrade_used is False
    budget.consume(1.0)
    budget.mark_downgrade_used()
    assert path.read_text(encoding="utf-8") == before


def test_default_today_uses_timeutil(tmp_path):
    from prokop.timeutil import now

    budget = CostBudget(home=tmp_path, timezone="UTC")
    assert budget.today() == now("UTC").date().isoformat()


# --- ModelResponse и _response_cost ---------------------------------------


def test_model_response_new_fields_default_none():
    response = ModelResponse(content="ответ")
    assert response.model is None
    assert response.provider is None
    assert response.cost is None
    # прежний позиционный конструктор совместим
    legacy = ModelResponse("текст", [], None, "stop", 10, 20)
    assert (legacy.tokens_in, legacy.tokens_out) == (10, 20)
    assert legacy.cost is None


def test_response_cost_none_uses_legacy_formula():
    turn = AgentTurn(
        transport=FakeTransport([]),
        model="m1",
        provider="fake",
        cost_per_1k_in=1.0,
        cost_per_1k_out=2.0,
    )
    response = ModelResponse(tokens_in=1000, tokens_out=500, cost=None)
    assert turn._response_cost(response) == pytest.approx(2.0)


def test_response_cost_prefers_explicit_cost():
    turn = AgentTurn(
        transport=FakeTransport([]),
        model="m1",
        provider="fake",
        cost_per_1k_in=1.0,
        cost_per_1k_out=1.0,
    )
    response = ModelResponse(tokens_in=1000, tokens_out=1000, cost=0.75)
    assert turn._response_cost(response) == 0.75


def test_turn_with_response_cost_updates_budgets():
    responses = [ModelResponse(content="ответ", tokens_in=1000, tokens_out=500, cost=2.0)]
    budgets = Budgets()
    turn = AgentTurn(
        transport=FakeTransport(responses),
        budgets=budgets,
        model="m1",
        provider="fake",
        cost_per_1k_in=0.0,
        cost_per_1k_out=0.0,
    )
    result = asyncio.run(turn.run("вопрос"))
    assert result.failed is False
    assert result.final_response == "ответ"
    assert budgets.cost_used == 2.0


def test_turn_without_response_cost_uses_legacy_rates():
    responses = [ModelResponse(content="ответ", tokens_in=1000, tokens_out=1000, cost=None)]
    budgets = Budgets()
    turn = AgentTurn(
        transport=FakeTransport(responses),
        budgets=budgets,
        model="m1",
        provider="fake",
        cost_per_1k_in=1.0,
        cost_per_1k_out=1.0,
    )
    result = asyncio.run(turn.run("вопрос"))
    assert result.failed is False
    assert budgets.cost_used == 2.0
