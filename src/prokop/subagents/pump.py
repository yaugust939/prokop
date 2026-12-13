"""Сессионный насос доставки сводок субагентов.

Сводка завершённого делегирования доставляется родителю отдельным ходом: текст
сводки становится **пользовательским** сообщением нового хода, системный промпт
не меняется (кэш префикса цел). Очередь вычерпывается только когда агент
свободен, поэтому сводка никогда не вклинивается между сообщением ассистента с
``tool_calls`` и результатом инструмента.

Два режима: ``deliver_pending`` — забрать готовые сводки (интерактивная сессия
между ходами), ``deliver_waiting`` — подождать дерево ограниченное время
(одноразовый ``prokop turn``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Optional

from prokop.subagents.model import SubagentResult
from prokop.subagents.runtime import SessionRuntime
from prokop.subagents.verify import VerifyVerdict, format_verify_block

#: Колбэк хода доставки: (текст сводки, история) -> результат хода.
RunTurn = Callable[[str, list[Any]], Awaitable[Any]]


def format_completion(result: SubagentResult) -> str:
    """Текст сводки для пользовательского сообщения хода-доставки."""
    who = result.subagent_id or "—"
    goal = (result.goal or "").strip()
    header = f"Субагент {who} завершён ({result.status})"
    if goal:
        header = f"{header}: {goal}"
    parts = [header]
    summary = (result.summary or "").strip()
    if summary:
        parts.append(summary)
    # Блок проверки — только при вердикте: при ``off`` текст байт-в-байт как в
    # 0.7.0. Отказ не блокирует доставку и не меняет статус субагента.
    if result.verified is not None:
        verdict = VerifyVerdict(
            ok=bool(result.verified),
            issues=tuple(result.verify_issues or ()),
            corrected=(result.verify_correction or None),
        )
        block = format_verify_block(result.verify_mode, verdict)
        if block:
            parts.append(block)
    error = (result.error or "").strip()
    if error:
        parts.append(f"Ошибка: {error}")
    return "\n".join(parts)


def _apply_history(history: list[Any], turn_result: Any) -> None:
    """Обновить историю сессии сообщениями хода-доставки (на месте)."""
    messages = getattr(turn_result, "messages", None)
    if messages is not None:
        history[:] = list(messages)


async def deliver_pending(
    runtime: SessionRuntime,
    run_turn: RunTurn,
    history: list[Any],
    limit: int,
) -> list[Any]:
    """Вычерпать готовые сводки и доставить их ходами (не больше ``limit``).

    Лишние сводки возвращаются в очередь: они будут доставлены позже, когда
    сессия снова освободится. Возвращает результаты доставленных ходов.
    """
    try:
        budget = max(0, int(limit))
    except (TypeError, ValueError):
        budget = 0
    if budget <= 0:
        return []
    pending = runtime.drain_nowait()
    if not pending:
        return []
    extra = pending[budget:]
    if extra:
        runtime.requeue(extra)
    delivered: list[Any] = []
    for result in pending[:budget]:
        prompt = format_completion(result)
        turn_result = await run_turn(prompt, list(history))
        _apply_history(history, turn_result)
        runtime.note_delivered()
        delivered.append(turn_result)
    return delivered


async def deliver_waiting(
    runtime: SessionRuntime,
    run_turn: RunTurn,
    history: list[Any],
    limit: int,
    timeout: Optional[float] = None,
) -> list[Any]:
    """Подождать завершения детей до ``timeout`` и доставить сводки.

    Ждём, пока есть живые дети или готовые сводки; суммарно не дольше
    ``timeout`` секунд и не больше ``limit`` ходов-доставок.
    """
    try:
        budget = max(0, int(limit))
    except (TypeError, ValueError):
        budget = 0
    if budget <= 0:
        return []
    deadline = None if timeout is None else runtime.clock() + max(0.0, float(timeout))
    delivered: list[Any] = []
    while len(delivered) < budget:
        if runtime.pending():
            delivered.extend(
                await deliver_pending(
                    runtime, run_turn, history, budget - len(delivered)
                )
            )
            continue
        if runtime.active_children() == 0:
            # Ребёнок мог только что завершиться, а движок ещё не положил
            # сводку в очередь: уступаем цикл и перепроверяем.
            await asyncio.sleep(0)
            if not runtime.pending():
                break
            continue
        remaining = None if deadline is None else max(0.0, deadline - runtime.clock())
        if remaining is not None and remaining <= 0:
            break
        result = await runtime.wait_completion(remaining)
        if result is None:
            break
        prompt = format_completion(result)
        turn_result = await run_turn(prompt, list(history))
        _apply_history(history, turn_result)
        runtime.note_delivered()
        delivered.append(turn_result)
    return delivered
