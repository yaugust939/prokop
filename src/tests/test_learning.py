"""Тесты learning loop (M-3): признаки, nudge, скраббер, кандидаты.

Сеть, модель и платные вызовы не используются: ход собирается на фейковом
транспорте, кандидаты — на временном домашнем каталоге профиля.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from pathlib import Path

import pytest

from prokop.learning.candidate import (
    CandidateError,
    build_candidate,
    candidates_dir,
    list_candidates,
    promote_candidate,
    save_candidate,
    skills_root,
    state_path,
)
from prokop.learning.nudge import (
    NUDGE_CLOSE,
    NUDGE_MAX_CHARS,
    NUDGE_OPEN,
    NUDGE_TOOL_CALL_ID,
    NUDGE_TOOL_NAME,
    NudgeHook,
    is_nudge_message,
    scrub_nudge,
    wrap_nudge,
)
from prokop.learning.redact import DIGITS_MASK, EMAIL_MASK, PHONE_MASK, redact
from prokop.learning.signals import (
    SIGNAL_THRESHOLD,
    Signals,
    analyze_messages,
    normalize_sequence,
)
from prokop.skills.metrics import metrics_path
from prokop.loop.messages import Message
from prokop.loop.system_prompt import prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.providers.profile import ProviderProfile
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")

OK_OUTPUT = '{"ok": true}'
ERROR_OUTPUT = '{"error": "[TOOL_ERROR] инструмент упал"}'


# --- вспомогательное -------------------------------------------------------


def build_messages(
    tools: list[str] | tuple[str, ...] = (),
    *,
    assistants: int = 1,
    error_positions: tuple[int, ...] = (),
) -> list[Message]:
    """История хода: пользователь, ответы модели, результаты инструментов."""
    messages = [Message(role="user", content="задача")]
    for _ in range(assistants):
        messages.append(Message(role="assistant", content=None))
    for index, name in enumerate(tools):
        content = ERROR_OUTPUT if index in error_positions else OK_OUTPUT
        messages.append(
            Message(role="tool", content=content, tool_call_id=f"c{index}", tool_name=name)
        )
    messages.append(Message(role="assistant", content="готово"))
    return messages


class EchoTransport(ModelTransport):
    """Транспорт: один финальный ответ без инструментов."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content="ответ")


class ToolLoopTransport(ModelTransport):
    """Транспорт: 5 ответов с tool-calls, затем финальный ответ (8 вызовов)."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        if self.calls <= 5:
            count = 2 if self.calls <= 3 else 1
            return ModelResponse(
                content=None,
                tool_calls=[
                    {"id": f"c{self.calls}-{index}", "name": "echo", "arguments": {"text": "x"}}
                    for index in range(count)
                ],
            )
        return ModelResponse(content="готово")


class BoomHook:
    """Хук, падающий в финализации."""

    async def on_turn_end(self, messages):  # noqa: ANN001
        raise RuntimeError("learning упал")


class SlowHook:
    """Хук, который не укладывается в бюджет финализации."""

    async def on_turn_end(self, messages):  # noqa: ANN001
        await asyncio.sleep(0.5)
        return "слишком поздно"


# --- сигналы ---------------------------------------------------------------


def test_signal_api_calls_from_five_responses():
    signals = analyze_messages(build_messages(assistants=5))
    assert signals.features == ("api_calls",)
    assert signals.score == 1


def test_signal_tool_calls_needs_eight_calls():
    signals = analyze_messages(build_messages(["echo"] * 8, assistants=1))
    assert signals.hits["tool_calls"] is True
    assert signals.tool_calls == 8


def test_signal_unique_tools_needs_three():
    signals = analyze_messages(build_messages(["read", "edit", "search"], assistants=1))
    assert signals.features == ("unique_tools",)
    assert signals.unique_tools == 3


def test_signal_recovered_error():
    signals = analyze_messages(
        build_messages(["read", "read"], assistants=1, error_positions=(0,))
    )
    assert signals.recovered_error is True
    assert signals.features == ("recovered_error",)


def test_signal_repeats_three_calls_same_tool():
    signals = analyze_messages(build_messages(["read"] * 3, assistants=1))
    assert signals.repeats == 3
    assert signals.features == ("repeats",)


def test_signal_agent_marked_only_on_success():
    marked = analyze_messages(build_messages(["skill_manage"], assistants=1))
    assert marked.agent_marked is True

    failed = analyze_messages(
        build_messages(["skill_manage"], assistants=1, error_positions=(0,))
    )
    assert failed.agent_marked is False


def test_score_threshold_two_features():
    one = Signals(api_calls=5)
    assert one.score == 1 and not one.significant

    two = Signals(api_calls=5, tool_calls=8)
    assert two.score == 2 and two.significant
    assert SIGNAL_THRESHOLD == 2


def test_normalize_sequence_collapses_consecutive_repeats():
    assert normalize_sequence(["Read", "read", "edit", ""]) == ["read", "edit"]


# --- nudge -----------------------------------------------------------------


def test_nudge_wrap_scrub_and_markers():
    wrapped = wrap_nudge("  есть что сохранить?  ")
    assert wrapped.startswith(NUDGE_OPEN) and wrapped.endswith(NUDGE_CLOSE)
    assert len(wrapped) <= NUDGE_MAX_CHARS
    assert is_nudge_message(
        Message(role="tool", content=wrapped, tool_name=NUDGE_TOOL_NAME)
    )

    # Повторная обёртка не плодит маркеры, скраббер вырезает блок.
    assert wrap_nudge(wrapped).count(NUDGE_OPEN) == 1
    assert scrub_nudge(f"до {wrapped} после") == "до  после"
    assert wrap_nudge("") == ""


def test_nudge_respects_max_chars():
    wrapped = wrap_nudge("я" * 2000)
    assert len(wrapped) <= NUDGE_MAX_CHARS


def test_nudge_message_in_history_but_not_in_api():
    turn = AgentTurn(
        transport=EchoTransport(),
        learning=NudgeHook(),
        model="fake-model",
        provider="fake",
    )
    turn.messages = build_messages(["read"] * 8, assistants=5)
    asyncio.run(turn._learning_nudge())

    last = turn.messages[-1]
    assert is_nudge_message(last)
    assert last.tool_call_id == NUDGE_TOOL_CALL_ID
    assert last.content.startswith(NUDGE_OPEN)

    api = turn._api_messages()
    assert all(message.get("name") != NUDGE_TOOL_NAME for message in api)
    assert NUDGE_OPEN not in json.dumps(api, ensure_ascii=False)


def test_nudge_disabled_means_no_message():
    turn = AgentTurn(
        transport=EchoTransport(),
        learning=None,
        model="fake-model",
        provider="fake",
    )
    turn.messages = build_messages(["read"] * 8, assistants=5)
    asyncio.run(turn._learning_nudge())
    assert not any(is_nudge_message(message) for message in turn.messages)


def test_hook_error_does_not_break_turn():
    turn = AgentTurn(
        transport=EchoTransport(),
        learning=BoomHook(),
        model="fake-model",
        provider="fake",
    )
    result = asyncio.run(turn.run("сделай"))
    assert result.completed is True
    assert result.final_response == "ответ"
    assert not any(is_nudge_message(message) for message in result.messages)


def test_slow_hook_times_out_without_breaking_turn():
    """Хук дольше 20 мс: ход не ждёт, nudge не добавляется, ошибки нет."""
    turn = AgentTurn(
        transport=EchoTransport(),
        learning=SlowHook(),
        model="fake-model",
        provider="fake",
    )
    started = time.monotonic()
    result = asyncio.run(turn.run("сделай"))
    elapsed = time.monotonic() - started

    assert result.completed is True
    assert result.final_response == "ответ"
    assert not any(is_nudge_message(message) for message in result.messages)
    assert elapsed < 0.4, elapsed


def test_full_turn_appends_nudge_after_final_answer():
    from prokop.tools.registry import ToolRegistry, register

    registry = ToolRegistry()
    register(
        "echo",
        "core",
        {"description": "эхо", "parameters": {"type": "object", "properties": {}}},
        lambda **_: OK_OUTPUT,
        registry=registry,
    )
    turn = AgentTurn(
        transport=ToolLoopTransport(),
        tool_registry=registry,
        learning=NudgeHook(),
        model="fake-model",
        provider="fake",
    )
    result = asyncio.run(turn.run("повтори работу"))
    assert result.api_calls == 6
    assert is_nudge_message(result.messages[-1])
    # Финальный ответ остаётся до nudge: он не влияет на выдачу.
    assert result.final_response == "готово"


def test_learning_keeps_prompt_hash_stable():
    def run_once() -> AgentTurn:
        turn = AgentTurn(
            transport=EchoTransport(),
            learning=NudgeHook(),
            model="fake-model",
            provider="fake",
        )
        asyncio.run(turn.run("привет"))
        return turn

    first, second = run_once(), run_once()
    assert prompt_hash(first.system_prompt_state.content or "") == prompt_hash(
        second.system_prompt_state.content or ""
    )


def test_finalize_does_not_write_candidates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    turn = AgentTurn(
        transport=EchoTransport(),
        learning=NudgeHook(),
        model="fake-model",
        provider="fake",
    )
    asyncio.run(turn.run("привет"))
    assert list(tmp_path.rglob("*.json")) == []
    assert not (tmp_path / "learning").exists()


def test_learning_overhead_under_20ms():
    hook = NudgeHook()
    messages = build_messages(["read"] * 8, assistants=5)
    samples = []
    for _ in range(30):
        started = time.perf_counter()
        asyncio.run(hook.on_turn_end(messages))
        samples.append((time.perf_counter() - started) * 1000)
    assert statistics.median(samples) <= 20.0, statistics.median(samples)


# --- скраббер --------------------------------------------------------------


def test_redact_masks_secrets_email_phone_and_long_digits():
    text = (
        "key sk-abcdefghijklmnopqrst, почта a.b@example.com, "
        "телефон +7 (999) 123-45-67, счёт 1234567890123456"
    )
    cleaned = redact(text)
    assert "sk-abcdefghijklmnopqrst" not in cleaned
    assert "a.b@example.com" not in cleaned
    assert "123-45-67" not in cleaned
    assert "1234567890123456" not in cleaned
    assert EMAIL_MASK in cleaned and PHONE_MASK in cleaned and DIGITS_MASK in cleaned


def test_redact_keeps_plain_text():
    text = "Ход из 3 инструментов, сигналов 2, версия 0.1.0"
    assert redact(text) == text


# --- кандидаты -------------------------------------------------------------


def test_single_candidate_for_one_turn(home):
    from prokop.learning.candidate import collect_turn_candidate

    messages = build_messages(["read"] * 8, assistants=5)
    first = collect_turn_candidate(home, messages)
    second = collect_turn_candidate(home, messages)

    assert first is not None and second is not None
    assert first["id"] == second["id"]
    assert len(list(candidates_dir(home).glob("*.json"))) == 1


def test_dedupe_repeat_increments_seen_count(home):
    from prokop.learning.candidate import collect_turn_candidate

    messages = build_messages(["read"] * 8, assistants=5)
    collect_turn_candidate(home, messages)
    collect_turn_candidate(home, messages)

    items = list_candidates(home)
    assert len(items) == 1
    assert items[0]["seen_count"] == 2


def test_daily_limit_three_candidates(home):
    sequences = [
        ["read"] * 8,
        ["edit"] * 8,
        ["search"] * 8,
        ["grep"] * 8,
    ]
    created, stopped = [], []
    for index, tools in enumerate(sequences):
        signals = analyze_messages(build_messages(tools, assistants=5))
        candidate, was_created = save_candidate(
            home, build_candidate(signals), max_per_day=3
        )
        (created if was_created else stopped).append(candidate["id"])

    assert len(created) == 3
    assert len(stopped) == 1
    assert len(list(candidates_dir(home).glob("*.json"))) == 3

    state = json.loads(state_path(home).read_text(encoding="utf-8"))
    assert state["created"] == 3


def test_no_autopublish_keeps_skills_dir_empty(home):
    from prokop.learning.candidate import collect_turn_candidate

    collect_turn_candidate(home, build_messages(["read"] * 8, assistants=5))
    root = skills_root(home)
    published = list(root.rglob("SKILL.md")) if root.exists() else []
    assert published == []


def test_promote_generation_increments_and_index_has_name(home):
    from prokop.learning.candidate import collect_turn_candidate

    root = skills_root(home)
    root.mkdir(parents=True)
    (root / "skills_index.json").write_text(
        json.dumps({"generation": 4, "index": ""}), encoding="utf-8"
    )

    candidate = collect_turn_candidate(home, build_messages(["read"] * 8, assistants=5))
    info = promote_candidate(home, candidate["id"])

    skill_file = Path(info["path"])
    assert skill_file.exists()
    assert info["generation"] == 5

    snapshot = json.loads((root / "skills_index.json").read_text(encoding="utf-8"))
    assert snapshot["generation"] == 5
    assert info["name"] in snapshot["index"]

    text = skill_file.read_text(encoding="utf-8")
    assert "origin: agent" in text
    assert f"candidate_id: {candidate['id']}" in text

    metrics = json.loads(metrics_path(root).read_text(encoding="utf-8"))
    assert metrics["skills"][info["name"]]["use_count"] == 0

    promoted = json.loads(
        (candidates_dir(home) / f"{candidate['id']}.json").read_text(encoding="utf-8")
    )
    assert promoted["status"] == "promoted"


def test_promote_occupied_name_fails_without_changes(home):
    from prokop.learning.candidate import collect_turn_candidate

    candidate = collect_turn_candidate(home, build_messages(["read"] * 8, assistants=5))
    occupied = skills_root(home) / candidate["name"]
    occupied.mkdir(parents=True)
    marker = occupied / "SKILL.md"
    marker.write_text("---\nname: x\ndescription: y\n---\n", encoding="utf-8")
    before = marker.read_text(encoding="utf-8")

    with pytest.raises(CandidateError) as exc:
        promote_candidate(home, candidate["id"])
    assert "занято" in str(exc.value)
    assert marker.read_text(encoding="utf-8") == before

    stored = json.loads(
        (candidates_dir(home) / f"{candidate['id']}.json").read_text(encoding="utf-8")
    )
    assert stored["status"] == "new"


def test_promote_missing_candidate_raises(home):
    with pytest.raises(CandidateError):
        promote_candidate(home, "LC-000000000000")
    with pytest.raises(CandidateError):
        promote_candidate(home, "../../etc/passwd")


def test_promote_rolls_back_on_metrics_failure(home, monkeypatch):
    """Сбой метрик не оставляет «занятый» навык: имя свободно, повтор проходит."""
    import prokop.learning.candidate as candidate_module
    from prokop.learning.candidate import collect_turn_candidate

    candidate = collect_turn_candidate(home, build_messages(["read"] * 8, assistants=5))
    target = skills_root(home) / candidate["name"]

    def boom(*args, **kwargs):
        raise OSError("метрики недоступны")

    monkeypatch.setattr(candidate_module, "seed_metrics", boom)
    with pytest.raises(CandidateError) as exc:
        promote_candidate(home, candidate["id"])
    assert "не завершена" in str(exc.value)
    assert not target.exists()

    stored = json.loads(
        (candidates_dir(home) / f"{candidate['id']}.json").read_text(encoding="utf-8")
    )
    assert stored["status"] == "new"

    monkeypatch.undo()
    info = promote_candidate(home, candidate["id"])
    assert Path(info["path"]).exists()
    snapshot = json.loads(
        (skills_root(home) / "skills_index.json").read_text(encoding="utf-8")
    )
    assert info["name"] in snapshot["index"]
    assert info["generation"] >= 1
