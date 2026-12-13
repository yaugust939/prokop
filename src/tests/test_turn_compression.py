"""Сжатие контекста в цикле хода (W4, T4).

Критерии приёмки: 59 сообщений — нет сводки, 60 — ровно одна; после сжатия
история короче, голова и хвост целы, пары «вызов → результат» не разрезаны;
sha256 системного промпта до и после сжатия совпадает; брошенный суммаризатор
не роняет ход и даёт детерминированную сводку-заглушку.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import pytest

from prokop.loop.compressor import SUMMARY_PREFIX, is_summary
from prokop.loop.messages import Message
from prokop.loop.system_prompt import build_system_prompt, prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.providers.profile import ProviderProfile
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")

FINAL_ANSWER = "ответ"
ANSWER = ModelResponse(content=FINAL_ANSWER)


class RecordingTransport(ModelTransport):
    """Транспорт, запоминающий конфигурацию каждого вызова."""

    def __init__(self, responses: Optional[list[ModelResponse]] = None) -> None:
        super().__init__(PROFILE)
        self.responses = list(responses or [])
        self.configs: list[TransportConfig] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.configs.append(config)
        if self.responses:
            return self.responses.pop(0)
        return ANSWER

    async def close(self) -> None:
        return None


def _dialog(count: int, prefix: str = "m") -> list[Message]:
    """Детерминированная история без вызовов инструментов."""
    return [
        Message(role="user" if i % 2 == 0 else "assistant", content=f"{prefix}-{i}")
        for i in range(count)
    ]


def _summaries(messages: list[Message]) -> list[Message]:
    return [message for message in messages if is_summary(message.content)]


def _run(history: list[Message], **kwargs: Any) -> tuple[AgentTurn, Any, RecordingTransport]:
    transport = RecordingTransport()
    turn = AgentTurn(
        transport=transport,
        model="fake-model",
        provider="fake",
        identity="Тестовая идентичность",
        history=history,
        **kwargs,
    )
    result = asyncio.run(turn.run("вопрос"))
    return turn, result, transport


# --- порог ----------------------------------------------------------------


def test_59_messages_produce_no_summary():
    """Ниже порога сводки нет: 58 в истории + вопрос + ответ = 60 в результате."""
    turn, result, _ = _run(_dialog(58), compress_after_messages=60)
    assert _summaries(result.messages) == []
    assert len(result.messages) == 60
    assert result.final_response == FINAL_ANSWER


def test_60_messages_produce_exactly_one_summary():
    """59 в истории + вопрос = 60 на старте итерации → ровно одна сводка."""
    turn, result, _ = _run(_dialog(59), compress_after_messages=60)
    summaries = _summaries(result.messages)
    assert len(summaries) == 1
    assert len(result.messages) < 60
    assert result.completed is True
    assert result.final_response == FINAL_ANSWER
    assert turn._compression_attempts == 1


def test_summary_is_not_repeated_on_later_iterations():
    """После сжатия история короткая: повторной сводки на следующей итерации нет."""
    responses = [
        ModelResponse(
            content=None,
            tool_calls=[{"id": "c1", "name": "missing_tool", "arguments": {}}],
        ),
        ModelResponse(content=FINAL_ANSWER),
    ]
    transport = RecordingTransport(responses)
    turn = AgentTurn(
        transport=transport,
        model="fake-model",
        provider="fake",
        history=_dialog(59),
        compress_after_messages=60,
    )
    result = asyncio.run(turn.run("вопрос"))

    assert result.api_calls == 2
    assert len(_summaries(result.messages)) == 1
    assert turn._compression_attempts == 1
    # Сжатая история реально ушла провайдеру — и в первом, и во втором вызове.
    for config in transport.configs:
        assert any(is_summary(m.get("content")) for m in config.messages)


def test_compression_disabled_by_zero_threshold():
    turn, result, _ = _run(_dialog(59), compress_after_messages=0)
    assert _summaries(result.messages) == []
    assert turn._compression_attempts == 0


def test_attempts_limit_stops_compression():
    turn = AgentTurn(
        transport=RecordingTransport(),
        model="fake-model",
        provider="fake",
        history=_dialog(59),
        compress_after_messages=60,
        compress_max_attempts=0,
    )
    result = asyncio.run(turn.run("вопрос"))
    assert _summaries(result.messages) == []
    assert turn._compression_attempts == 0


# --- границы --------------------------------------------------------------


def test_head_and_tail_are_preserved():
    history = _dialog(59)
    turn, result, _ = _run(
        history, compress_after_messages=60, compress_head=2, compress_tail=8
    )
    summaries = _summaries(result.messages)
    assert len(summaries) == 1
    summary_index = result.messages.index(summaries[0])

    assert [m.content for m in result.messages[:summary_index]] == ["m-0", "m-1"]
    # Хвост — последние 8 сообщений живой истории (включая вопрос хода),
    # в том же порядке: m-52..m-58 и сам вопрос.
    expected_tail = [f"m-{i}" for i in range(52, 59)] + ["вопрос"]
    assert [m.content for m in result.messages[summary_index + 1 : -1]] == expected_tail
    assert result.messages[-1].content == FINAL_ANSWER


def test_head_boundary_does_not_cut_tool_pair():
    """Голова заканчивается вызовом, результат — на границе: пара остаётся в голове."""
    history = [
        Message(role="user", content="старт"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c1", "name": "echo", "arguments": {}}],
        ),
        Message(role="tool", content="результат-инструмента", tool_call_id="c1"),
        *_dialog(56, prefix="d"),
    ]
    assert len(history) == 59

    turn, result, _ = _run(
        history, compress_after_messages=60, compress_head=2, compress_tail=8
    )

    assert [m.role for m in result.messages[:3]] == ["user", "assistant", "tool"]
    assert result.messages[1].tool_calls, "вызов инструмента ушёл в сводку"
    assert result.messages[2].content == "результат-инструмента"
    assert is_summary(result.messages[3].content)
    assert len(_summaries(result.messages)) == 1


def test_tail_is_not_duplicated_after_middle_shift():
    """После сдвига середины хвост считается заново: дублей сводка/хвост нет."""
    history = [
        *_dialog(4, prefix="a"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c0", "name": "echo", "arguments": {}}],
        ),
        Message(role="tool", content="первый-результат", tool_call_id="c0"),
        Message(role="assistant", content=None,
              tool_calls=[{"id": "c1", "name": "echo", "arguments": {}}]),
        Message(role="tool", content="уникальный-результат", tool_call_id="c1"),
    ]
    # История 8 + вопрос = 9; tail_protected=2 ставит boundary на 7,
    # пара (6, 7) её разрезает → сдвиг до 8, хвост пересчитывается в 1.
    turn = AgentTurn(
        transport=RecordingTransport(),
        model="fake-model",
        provider="fake",
        history=history,
        compress_after_messages=9,
        compress_head=1,
        compress_tail=2,
    )
    result = asyncio.run(turn.run("вопрос"))

    contents = [m.content for m in turn.messages]
    assert len(_summaries(result.messages)) == 1
    # Результат пары попал в сводку и не продублирован в хвосте.
    assert "уникальный-результат" not in contents
    assert turn.messages[-2].content == "вопрос"
    assert turn.messages[-1].content == FINAL_ANSWER


# --- системный промпт -----------------------------------------------------


def test_system_prompt_hash_is_stable_across_compression():
    """Сжатие не трогает системный промпт: sha256 до и после совпадает."""
    state = build_system_prompt(
        identity="Тестовая идентичность", model="fake-model", provider="fake", platform="cli"
    )
    before = state.content or ""
    turn = AgentTurn(
        transport=RecordingTransport(),
        model="fake-model",
        provider="fake",
        identity="Тестовая идентичность",
        history=_dialog(59),
        system_prompt=state,
        compress_after_messages=60,
    )
    result = asyncio.run(turn.run("вопрос"))

    assert len(_summaries(result.messages)) == 1, "подготовка: сжатие должно произойти"
    assert turn.system_prompt_state is state
    assert turn.system_prompt_state.content == before
    assert prompt_hash(turn.system_prompt_state.content or "") == prompt_hash(before)
    # И тот же ход без сжатия даёт тот же дайджест промпта.
    plain_turn, _, _ = _run(_dialog(5), compress_after_messages=60)
    assert prompt_hash(plain_turn.system_prompt_state.content or "") == prompt_hash(before)


# --- суммаризатор ---------------------------------------------------------


def test_custom_summarizer_is_used_and_sees_only_middle():
    seen: list[int] = []

    async def summarizer(messages: list[Message]) -> str:
        seen.append(len(messages))
        return "сводка от модели"

    turn, result, _ = _run(
        _dialog(59),
        compress_after_messages=60,
        compress_head=2,
        compress_tail=8,
        summarizer=summarizer,
    )
    summaries = _summaries(result.messages)
    assert len(summaries) == 1
    assert summaries[0].content == f"{SUMMARY_PREFIX}сводка от модели"
    assert seen == [50], "в сводку попадает только середина"


def test_broken_summarizer_falls_back_and_turn_completes():
    async def summarizer(messages: list[Message]) -> str:
        raise RuntimeError("суммаризатор упал")

    turn, result, _ = _run(_dialog(59), compress_after_messages=60, summarizer=summarizer)

    assert result.completed is True
    assert result.final_response == FINAL_ANSWER
    summaries = _summaries(result.messages)
    assert len(summaries) == 1
    assert "Сжато" in summaries[0].content, "ожидался детерминированный фолбэк"


def test_failing_compression_keeps_uncompressed_history(monkeypatch):
    """Исключение внутри механизма сжатия — ход на несжатой истории."""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("план сломан")

    monkeypatch.setattr("prokop.loop.turn.plan_compression", boom)
    turn, result, _ = _run(_dialog(59), compress_after_messages=60)

    assert result.completed is True
    assert result.final_response == FINAL_ANSWER
    assert _summaries(result.messages) == []
    assert len(result.messages) == 61


def test_compression_that_does_not_shrink_is_discarded(monkeypatch):
    """Сжатие, не уменьшившее историю, отбрасывается: результат не хуже исходного."""

    async def identity(messages: list[Message], summarizer=None, **kwargs: Any) -> list[Message]:
        return list(messages)

    monkeypatch.setattr("prokop.loop.turn.compress_context", identity)
    turn, result, _ = _run(_dialog(59), compress_after_messages=60)

    assert _summaries(result.messages) == []
    assert len(result.messages) == 61
    assert result.completed is True
