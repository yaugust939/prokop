"""Сборка и прогон дочернего хода.

Ребёнок получает свежий разговор (``history=[]``), свежий транспорт под свою
модель (или наследует модель родителя), собственный системный промпт из цели и
контекста, тулсеты родителя за вычетом заблокированных и бюджет из среза
``child_*``. Память родителя не подключается: ``child_memory = off`` по
умолчанию, поэтому ``turn.memory is None`` и ``sync_turn`` родителя не
вызывается. ``run_child`` переводит исход хода в статус субагента:
провал → ``FAILED``, исчерпанный бюджет без содержательного ответа → ``TRUNCATED``,
отмена → ``STOPPED``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Iterable, Optional

from prokop.loop.budgets import Budgets
from prokop.loop.system_prompt import SystemPromptState, build_tail_part, prompt_hash
from prokop.loop.turn import DEFAULT_MAX_ITERATIONS, AgentTurn, TurnResult
from prokop.providers.profile import ProviderProfile
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.isolation import build_child_system_prompt, filter_child_tools
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.tool import delegation_tool_schema
from prokop.tools.registry import ToolRegistry
from prokop.tools.toolsets import restrict_registry
from prokop.transport.base import ModelTransport
from prokop.transport.http_transport import ChatCompletionsTransport

#: Предел длины сводки ребёнка (символы); длиннее — обрезается с многоточием.
SUMMARY_MAX_CHARS = 4000

#: Идентичность ребёнка по умолчанию (уходит в промпт только при пересборке).
CHILD_IDENTITY = "Субагент"

#: Платформа ребёнка: отделяет хвост системного промпта от родительского.
CHILD_PLATFORM = "subagent"

#: Текст сводки, если бюджет исчерпан без содержательного ответа.
TRUNCATED_SUMMARY = "работа усечена по бюджету итераций"

#: Текст сводки, если ребёнок остановлен владельцем.
STOPPED_SUMMARY = "остановлен владельцем"


def build_child_transport(
    profile: ProviderProfile, *, api_key: Optional[str] = None
) -> ModelTransport:
    """Свежий транспорт ребёнка под профиль провайдера (без сети до вызова)."""
    return ChatCompletionsTransport(profile, api_key=api_key)


def build_child_turn(
    spec: ChildSpec,
    *,
    profile: ProviderProfile,
    api_key: Optional[str] = None,
    parent_model: Optional[str] = None,
    transport: Optional[ModelTransport] = None,
    parent_tools: Iterable[dict] = (),
    tool_registry: Optional[ToolRegistry] = None,
    parent_memory: Optional[Any] = None,
    identity: str = CHILD_IDENTITY,
    platform: str = CHILD_PLATFORM,
) -> AgentTurn:
    """Собрать изолированный ход ребёнка по его описанию.

    ``transport`` инжектируется в тестах; без него строится свежий транспорт под
    профиль. ``parent_memory`` принимается для явного контракта изоляции: память
    родителя к ребёнку не подключается (``child_memory = off``), ``turn.memory``
    остаётся ``None``.
    """
    del parent_memory  # изоляция памяти ребёнка: родительская память не подключается
    config = spec.config or SubagentsConfig()
    model = spec.effective_model() or parent_model or "unknown-model"
    provider_name = profile.name
    platform_name = platform

    prompt = build_child_system_prompt(
        goal=spec.goal, context=spec.context, role=spec.role
    )
    tail = build_tail_part(model=model, provider=provider_name, platform=platform_name)
    system_prompt = SystemPromptState(content=prompt, tail_hash=prompt_hash(tail))

    schemas = filter_child_tools(
        list(parent_tools),
        role=spec.role,
        orchestration_enabled=config.orchestration_enabled,
        delegation_tool=delegation_tool_schema(),
    )
    registry: Optional[ToolRegistry] = None
    if tool_registry is not None:
        registry = restrict_registry(tool_registry, schemas)

    budgets = Budgets(
        iteration_budget=config.child_iteration_budget,
        run_budget_seconds=config.child_wall_seconds,
        cost_budget=config.child_cost_budget,
    )
    max_iterations = config.child_iteration_budget or DEFAULT_MAX_ITERATIONS
    child_transport = transport or build_child_transport(profile, api_key=api_key)

    return AgentTurn(
        transport=child_transport,
        tool_registry=registry,
        memory=None,
        system_prompt=system_prompt,
        identity=identity,
        model=model,
        provider=provider_name,
        platform=platform_name,
        tool_schemas=schemas,
        max_iterations=max_iterations,
        budgets=budgets,
        history=[],
    )


def truncate_summary(text: Optional[str], limit: int = SUMMARY_MAX_CHARS) -> str:
    """Обрезать сводку до предела, сохранив многоточие."""
    body = (text or "").strip()
    if limit <= 0 or len(body) <= limit:
        return body
    return body[: max(0, limit - 1)].rstrip() + "…"


def _budget_exhausted(budgets: Budgets, result: TurnResult) -> bool:
    """Исчерпан ли бюджет ребёнка без содержательного ответа модели.

    Настенный бюджет и стоимость — усечение сразу. Итерации: если лимит выбран
    полностью, ход признаётся усечённым только когда модель не выдала финального
    ответа (в том числе после грациозного вызова) — иначе ребёнок успел закончить.
    """
    if budgets.wall_time_exceeded() or budgets.cost_exceeded():
        return True
    if budgets.iteration_budget is None:
        return False
    if budgets.iterations_used < budgets.iteration_budget:
        return False
    return not (result.final_response or "").strip()


def _last_text(result: TurnResult) -> Optional[str]:
    for message in reversed(result.messages or []):
        if message.role == "assistant" and message.content:
            return message.content
    return None


async def run_child(
    spec: ChildSpec,
    *,
    profile: ProviderProfile,
    api_key: Optional[str] = None,
    parent_model: Optional[str] = None,
    transport: Optional[ModelTransport] = None,
    parent_tools: Iterable[dict] = (),
    tool_registry: Optional[ToolRegistry] = None,
    parent_memory: Optional[Any] = None,
    subagent_id: Optional[str] = None,
) -> SubagentResult:
    """Выполнить дочерний ход и вернуть самодостаточный результат.

    Провал вызова модели → ``FAILED``; исчерпанный бюджет без содержательного
    ответа модели → ``TRUNCATED`` с частичной сводкой; отмена → ``STOPPED``.
    Память родителя не трогается, даже если передана.
    """
    turn = build_child_turn(
        spec,
        profile=profile,
        api_key=api_key,
        parent_model=parent_model,
        transport=transport,
        parent_tools=parent_tools,
        tool_registry=tool_registry,
        parent_memory=parent_memory,
    )

    try:
        result = await turn.run(spec.goal)
    except asyncio.CancelledError:
        return SubagentResult(
            goal=spec.goal,
            context=spec.context,
            role=spec.role,
            status=SubagentStatus.STOPPED.value,
            summary=STOPPED_SUMMARY,
            api_calls=turn.budgets.iterations_used,
            model=turn.model,
            subagent_id=subagent_id,
        )

    if result.failed:
        status = SubagentStatus.FAILED.value
    elif _budget_exhausted(turn.budgets, result):
        status = SubagentStatus.TRUNCATED.value
    else:
        status = SubagentStatus.DONE.value

    summary = truncate_summary(result.final_response or _last_text(result))
    if not summary and status == SubagentStatus.TRUNCATED.value:
        summary = TRUNCATED_SUMMARY
    error = result.error if status == SubagentStatus.FAILED.value else None

    return SubagentResult(
        goal=spec.goal,
        context=spec.context,
        role=spec.role,
        status=status,
        summary=summary,
        api_calls=result.api_calls,
        model=turn.model,
        error=error,
        subagent_id=subagent_id,
    )
