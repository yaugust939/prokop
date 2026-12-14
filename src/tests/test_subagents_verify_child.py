"""Тесты режима ``self``: самопроверка сводки вторым ходом (W11-4).

Проверяют: ``off`` не добавляет ходов, ``self`` делает второй вызов модели с
``SELF_CHECK_PROMPT`` и оставляет сводку первого хода, ``api_calls``
суммируются, статус не меняется, а исчерпанный бюджет/неразборчивый ответ/
предфильтр дают ``verified = None``. ``reviewer`` в ребёнке не исполняется —
это работа движка.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import TRUNCATED_SUMMARY, run_child
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import ChildSpec, SubagentStatus
from prokop.subagents.verify import SELF_CHECK_PROMPT
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")


def make_config(**overrides: Any) -> SubagentsConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "max_depth": 2,
        "child_iteration_budget": 2,
        "child_wall_seconds": 30.0,
    }
    values.update(overrides)
    return SubagentsConfig(**values)


class ScriptedTransport(ModelTransport):
    """Транспорт-заглушка: отдаёт ответы по порядку, падает на исключении."""

    def __init__(self, *responses: Any) -> None:
        super().__init__(PROFILE)
        self.responses = list(responses)
        self.calls: list[TransportConfig] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls.append(config)
        if not self.responses:
            return ModelResponse(content="готово")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class AlwaysToolCallsTransport(ModelTransport):
    """Транспорт, который всегда просит инструмент: ход упирается в бюджет."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            tool_calls=[{"id": f"call-{self.calls}", "name": "echo", "arguments": {}}]
        )


def run(spec: ChildSpec, transport: ModelTransport):
    return asyncio.run(
        run_child(
            spec, profile=PROFILE, transport=transport, parent_model="m"
        )
    )


# --- 1. off: поведение 0.7.0 --------------------------------------------------


def test_off_makes_one_turn_only():
    spec = ChildSpec(goal="g", config=make_config(verify="off"))
    transport = ScriptedTransport(ModelResponse(content="итоговая сводка"))
    result = run(spec, transport)
    assert len(transport.calls) == 1
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "итоговая сводка"
    assert result.verified is None
    assert result.verify_mode == ""
    assert result.verify_issues == []
    assert result.verify_correction == ""
    assert "verified" not in result.to_dict()


def test_reviewer_mode_is_left_to_engine():
    spec = ChildSpec(goal="g", config=make_config(verify="reviewer"))
    transport = ScriptedTransport(ModelResponse(content="итоговая сводка"))
    result = run(spec, transport)
    assert len(transport.calls) == 1
    assert result.verified is None


# --- 2. self: второй ход ------------------------------------------------------


def test_self_accept_keeps_first_summary_and_sums_calls():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    transport = ScriptedTransport(
        ModelResponse(content="сводка первого хода", tokens_in=10, tokens_out=5),
        ModelResponse(content='{"ok": true}', tokens_in=3, tokens_out=2),
    )
    result = run(spec, transport)
    assert len(transport.calls) == 2
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "сводка первого хода"
    assert result.api_calls == 2
    assert result.verified is True
    assert result.verify_mode == "self"
    assert result.verify_issues == []
    assert result.verify_correction == ""


def test_self_check_prompt_is_second_user_message():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    transport = ScriptedTransport(
        ModelResponse(content="содержательная сводка"),
        ModelResponse(content='{"ok": true}'),
    )
    run(spec, transport)
    second_messages = transport.calls[1].messages
    assert second_messages[-1]["content"] == SELF_CHECK_PROMPT


def test_self_reject_keeps_summary_and_status():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    verdict = (
        '{"ok": false, "issues": ["потерян адрес", "неверная цифра"], '
        '"corrected": "адрес: ЛО, 12 шт."}'
    )
    transport = ScriptedTransport(
        ModelResponse(content="исходная сводка"), ModelResponse(content=verdict)
    )
    result = run(spec, transport)
    assert result.status == SubagentStatus.DONE.value  # отказ не меняет статус
    assert result.summary == "исходная сводка"  # сводка первого хода
    assert result.verified is False
    assert result.verify_mode == "self"
    assert result.verify_issues == ["потерян адрес", "неверная цифра"]
    assert result.verify_correction == "адрес: ЛО, 12 шт."


def test_self_unparsed_verdict_gives_none():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    transport = ScriptedTransport(
        ModelResponse(content="исходная сводка"),
        ModelResponse(content="не понял, всё хорошо"),
    )
    result = run(spec, transport)
    assert len(transport.calls) == 2
    assert result.api_calls == 2
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка"
    assert result.verified is None
    assert result.verify_mode == ""


def test_self_failed_check_gives_none():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    transport = ScriptedTransport(
        ModelResponse(content="исходная сводка"),
        RuntimeError("второй вызов упал"),
    )
    result = run(spec, transport)
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка"
    assert result.verified is None


# --- 3. пропуски: бюджет и предфильтр ---------------------------------------


def test_self_skipped_when_budget_exhausted():
    spec = ChildSpec(
        goal="g", config=make_config(verify="self", child_iteration_budget=1)
    )
    transport = ScriptedTransport(ModelResponse(content="исходная сводка"))
    result = run(spec, transport)
    assert len(transport.calls) == 1  # второй ход не запускался
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка"
    assert result.verified is None


def test_self_skipped_on_short_summary():
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    transport = ScriptedTransport(ModelResponse(content="ok"))
    result = run(spec, transport)
    assert len(transport.calls) == 1
    assert result.summary == "ok"
    assert result.verified is None


def test_self_skip_reason_logged_for_precheck(caplog):
    spec = ChildSpec(goal="g", config=make_config(verify="self"))
    with caplog.at_level(logging.INFO, logger="prokop.subagents.verify"):
        run(spec, ScriptedTransport(ModelResponse(content="ok")))
    assert "верификация пропущена (self)" in caplog.text
    assert "короче порога" in caplog.text


def test_self_skip_reason_logged_for_budget(caplog):
    spec = ChildSpec(
        goal="g", config=make_config(verify="self", child_iteration_budget=1)
    )
    with caplog.at_level(logging.INFO, logger="prokop.subagents.verify"):
        run(spec, ScriptedTransport(ModelResponse(content="исходная сводка работы")))
    assert "верификация пропущена (self)" in caplog.text
    assert "лимит итераций ребёнка исчерпан" in caplog.text


def test_self_not_run_for_truncated_or_failed():
    truncated_spec = ChildSpec(
        goal="g", config=make_config(verify="self", child_iteration_budget=1)
    )
    truncated = run(truncated_spec, AlwaysToolCallsTransport())
    assert truncated.status == SubagentStatus.TRUNCATED.value
    assert truncated.summary == TRUNCATED_SUMMARY
    assert truncated.verified is None

    failed_spec = ChildSpec(goal="g", config=make_config(verify="self"))
    failed = run(failed_spec, ScriptedTransport(RuntimeError("boom")))
    assert failed.status == SubagentStatus.FAILED.value
    assert failed.verified is None


# --- 4. явный режим в описании ребёнка ---------------------------------------


def test_spec_verify_overrides_config():
    spec = ChildSpec(goal="g", config=make_config(verify="off"), verify="self")
    transport = ScriptedTransport(
        ModelResponse(content="исходная сводка"), ModelResponse(content='{"ok": true}')
    )
    result = run(spec, transport)
    assert len(transport.calls) == 2
    assert result.verified is True
    assert result.verify_mode == "self"
