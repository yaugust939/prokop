"""Golden-тесты режима ``off``: поведение 0.7.0 байт-в-байт (W11-6).

Проверяют, что при ``subagents.verify = "off"`` (значение по умолчанию)
``SubagentResult.to_dict()``, ``pump.format_completion()`` и
``SessionRuntime.snapshot()`` совпадают с эталоном 0.7.0: verify-полей и ключа
``verify`` нет, набор ключей ``usage.subagents`` — ровно ``USAGE_KEYS``.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from prokop.config import Config
from prokop.providers.profile import ProviderProfile
from prokop.subagents.model import SubagentResult, SubagentStatus
from prokop.subagents.pump import format_completion
from prokop.subagents.runtime import USAGE_KEYS, SessionRuntime
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")


#: Эталон словаря результата 0.7.0 (девять ключей, без верификации).
GOLDEN_RESULT_DICT = {
    "goal": "найди ошибку",
    "context": "модуль X",
    "role": "leaf",
    "status": "done",
    "summary": "итог",
    "api_calls": 1,
    "model": "m",
    "error": None,
    "subagent_id": "ab12",
}

#: Эталон снимка ``usage.subagents`` 0.7.0 для пустого runtime.
GOLDEN_SNAPSHOT = {
    "spawned": 0,
    "api_calls": 0,
    "tokens_in": 0,
    "tokens_out": 0,
    "cost": 0.0,
    "wall_s": 0.0,
    "max_depth_reached": 0,
    "statuses": {},
    "delivered": 0,
    "lost": 0,
}


class OneShotTransport(ModelTransport):
    """Транспорт ребёнка: один ответ, без сети."""

    def __init__(self, profile: ProviderProfile = PROFILE) -> None:
        super().__init__(profile)

    async def call(self, config: TransportConfig) -> ModelResponse:
        return ModelResponse(content="итог", tokens_in=1, tokens_out=1)


def make_runtime(config: Optional[Config] = None) -> SessionRuntime:
    return SessionRuntime(
        config or Config(),
        profile=PROFILE,
        parent_model="m",
        transport_factory=lambda profile, api_key=None: OneShotTransport(profile),
    )


# --- 1. результат ------------------------------------------------------------


def test_result_to_dict_off_matches_golden():
    result = SubagentResult(
        goal="найди ошибку",
        context="модуль X",
        role="leaf",
        status="done",
        summary="итог",
        api_calls=1,
        model="m",
        subagent_id="ab12",
    )
    assert result.to_dict() == GOLDEN_RESULT_DICT


# --- 2. доставка -------------------------------------------------------------


def test_format_completion_off_matches_golden():
    result = SubagentResult(
        goal="найди ошибку",
        status=SubagentStatus.DONE.value,
        summary="итог",
        subagent_id="ab12",
    )
    assert (
        format_completion(result)
        == "Субагент ab12 завершён (done): найди ошибку\nитог"
    )


def test_format_completion_off_error_matches_golden():
    result = SubagentResult(
        goal="g",
        status=SubagentStatus.FAILED.value,
        summary="",
        error="boom",
    )
    assert format_completion(result) == "Субагент — завершён (failed): g\nОшибка: boom"


# --- 3. снимок usage ---------------------------------------------------------


def test_snapshot_off_matches_golden():
    runtime = make_runtime()
    snapshot = runtime.snapshot()
    assert snapshot == GOLDEN_SNAPSHOT
    assert set(snapshot) == set(USAGE_KEYS)
    assert "verify" not in snapshot


def test_snapshot_off_after_child_has_no_verify_key():
    async def scenario():
        runtime = make_runtime(
            Config.from_dict(
                {"subagents": {"enabled": True, "max_depth": 2}}
            )
        )
        await runtime.engine.delegate(goal="g")
        await runtime.wait_children()
        await runtime.wait_completion(timeout=5)
        return runtime.snapshot()

    snapshot = asyncio.run(scenario())
    assert set(snapshot) == set(USAGE_KEYS)
    assert "verify" not in snapshot
    assert snapshot["spawned"] == 1
    assert snapshot["statuses"] == {SubagentStatus.DONE.value: 1}


# --- 4. ChildSpec по умолчанию не включает проверку --------------------------


def test_child_spec_defaults_are_off_and_work():
    from prokop.subagents.model import ChildSpec

    spec = ChildSpec(goal="g")
    assert spec.verify is None
    assert spec.purpose == "work"
    assert spec.allow_tools is True
