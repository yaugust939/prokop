"""Ход агента: пролог → основной цикл → финализация.

Обрабатывает один пользовательский ход от ввода до финального ответа.
Пролог выполняет одноразовую настройку (санитизация ввода, восстановление
или построение системного промпта, префлайт, предзагрузка памяти), цикл
итеративно вызывает модель и исполняет инструменты, финализация сбрасывает
счётчики, пишет транскрипт и запускает фоновые пост-обработчики.

Два хука встроены в цикл и не меняют его порядок:

- ``gate`` — спрашивается **до** исполнения инструмента и получает снимок
  истории; вернул запись гейта — ход встаёт на паузу, инструмент не
  исполняется, ``TurnResult.paused``/``gate_id`` сообщают причину;
- ``journal`` — событие журнала прогона (``type`` + поля), best-effort.

Исключение любого хука не роняет ход: пауза — это данные, а не сбой.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.learning.nudge import (
    NUDGE_TOOL_CALL_ID,
    NUDGE_TOOL_NAME,
    is_nudge_message,
    wrap_nudge,
)
from prokop.loop.budgets import Budgets
from prokop.loop.compressor import (
    MAX_COMPRESSION_ATTEMPTS,
    Summarizer,
    compress_context,
    plan_compression,
)
from prokop.loop.control import TurnControl
from prokop.loop.errors import classify_error, retry_transient
from prokop.loop.messages import Message, clone_messages, sanitize_text, to_api_messages
from prokop.loop.streaming import StreamCallbacks
from prokop.loop.system_prompt import SystemPromptState, build_system_prompt, is_stale
from prokop.logging_setup import get_logger
from prokop.memory.injection import inject_into_user_message
from prokop.memory.manager import MemoryManager
from prokop.tools.dispatcher import handle_function_call, mark_preapproved
from prokop.tools.registry import ToolRegistry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

#: Максимум ходов цикла на один вызов (защита от бесконечности).
DEFAULT_MAX_ITERATIONS = 50

#: Порог сжатия контекста: столько сообщений в истории включает сводку.
DEFAULT_COMPRESS_AFTER_MESSAGES = 60

#: Сколько первых сообщений защищает сжатие (голова).
DEFAULT_COMPRESS_HEAD = 2

#: Сколько последних сообщений защищает сжатие (хвост).
DEFAULT_COMPRESS_TAIL = 8

#: Предел попыток сжатия за ход (против трешинга). Источник истины —
#: `compressor.MAX_COMPRESSION_ATTEMPTS`; здесь только имя для сигнатуры.
DEFAULT_COMPRESS_MAX_ATTEMPTS = MAX_COMPRESSION_ATTEMPTS

#: Бюджет хука learning loop в финализации (секунды): медленный хук не тормозит ход.
LEARNING_HOOK_TIMEOUT = 0.02

log = get_logger("loop.turn")


def _accepts_messages(hook: Any) -> bool:
    """Принимает ли хук гейта снимок истории (иначе зовём без него)."""
    try:
        params = inspect.signature(hook).parameters
    except (TypeError, ValueError):
        return False
    if "messages" in params:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


@mark_preapproved
async def _allow_all(name: str, command: str) -> bool:
    """Одобрение для продолжения после паузы: человек уже ответил на гейт.

    Метка :func:`prokop.tools.dispatcher.mark_preapproved` говорит диспетчеру,
    что решение политики уже принято гейтом: второй ``ask`` не пишется.
    """
    return True


@dataclass
class TurnResult:
    """Результат одного хода."""

    final_response: Optional[str] = None
    messages: list[Message] = field(default_factory=list)
    api_calls: int = 0
    completed: bool = False
    interrupted: bool = False
    failed: bool = False
    error: Optional[str] = None
    retryable: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    wall_s: float = 0.0
    #: Ход встал на гейт: инструмент не исполнен, продолжение — ``resume``.
    paused: bool = False
    #: Идентификатор ожидающего гейта (если пауза).
    gate_id: Optional[str] = None
    #: Идентификатор хода (для паузы/продолжения и записи состояния).
    turn_id: Optional[str] = None


class AgentTurn:
    """Один ход агента."""

    def __init__(
        self,
        *,
        transport: ModelTransport,
        tool_registry: Optional[ToolRegistry] = None,
        memory: Optional[MemoryManager] = None,
        system_prompt: Optional[SystemPromptState] = None,
        identity: str = "Агент",
        model: str = "unknown-model",
        provider: str = "unknown-provider",
        platform: str = "cli",
        tool_schemas: Optional[list[dict[str, Any]]] = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        budgets: Optional[Budgets] = None,
        control: Optional[TurnControl] = None,
        callbacks: Optional[StreamCallbacks] = None,
        max_tokens: Optional[int] = None,
        history: Optional[list[Message]] = None,
        cost_per_1k_in: float = 0.0,
        cost_per_1k_out: float = 0.0,
        learning: Optional[Any] = None,
        compress_after_messages: int = DEFAULT_COMPRESS_AFTER_MESSAGES,
        compress_head: int = DEFAULT_COMPRESS_HEAD,
        compress_tail: int = DEFAULT_COMPRESS_TAIL,
        compress_max_attempts: int = DEFAULT_COMPRESS_MAX_ATTEMPTS,
        summarizer: Optional[Summarizer] = None,
        turn_id: Optional[str] = None,
        session_id: Optional[str] = None,
        gate: Optional[Any] = None,
        journal: Optional[Any] = None,
    ) -> None:
        self.transport = transport
        self.tool_registry = tool_registry
        self.memory = memory
        self.system_prompt_state = system_prompt or SystemPromptState()
        self.identity = identity
        self.model = model
        self.provider = provider
        self.platform = platform
        self.tool_schemas = tool_schemas or []
        self.max_iterations = max_iterations
        self.budgets = budgets or Budgets()
        self.control = control or TurnControl()
        self.callbacks = callbacks or StreamCallbacks()
        self.max_tokens = max_tokens
        #: Тарифы токенов (за 1 000): ими пополняется бюджет себестоимости
        #: хода, чтобы потолок ``Budgets.cost_budget`` работал по факту.
        self.cost_per_1k_in = max(0.0, float(cost_per_1k_in))
        self.cost_per_1k_out = max(0.0, float(cost_per_1k_out))
        #: Хук learning loop: `on_turn_end(messages)` в финализации. Результат —
        #: текст nudge; сообщение остаётся в истории, но модели не уходит.
        self.learning = learning
        #: Сжатие контекста: порог сообщений, защищённые голова/хвост, предел
        #: попыток и вспомогательная модель сводки (`None` → детерминированный
        #: фолбэк). Сводка — пользовательское сообщение в истории: системный
        #: промпт не меняется.
        self.compress_after_messages = max(0, int(compress_after_messages))
        self.compress_head = max(0, int(compress_head))
        self.compress_tail = max(0, int(compress_tail))
        self.compress_max_attempts = max(0, int(compress_max_attempts))
        self.summarizer = summarizer
        self._compression_attempts = 0
        self.messages: list[Message] = list(history or [])
        #: Идентификаторы хода и сессии: пауза и продолжение адресуют запись
        #: состояния по ним, а гейт дедуплицируется ключом с этими частями.
        self.turn_id = str(turn_id) if turn_id else uuid.uuid4().hex
        self.session_id = session_id
        #: Хук гейта: спросить перед исполнением инструмента. Возвращает запись
        #: гейта (словарь с ``id``) — ход встаёт на паузу.
        self.gate = gate
        self._gate_wants_messages = _accepts_messages(gate) if gate is not None else False
        #: Хук журнала прогона: ``callable(type, **fields)`` или объект с
        #: ``append(type, **fields)``. Сбой журнала не роняет ход.
        self.journal = journal

    # --- пролог ---------------------------------------------------------

    async def _prologue(self, user_input: str) -> str:
        """Одноразовая настройка хода. Возвращает финальный текст ввода."""
        text = sanitize_text(user_input) or ""
        self._ensure_system_prompt()

        memory_context = ""
        if self.memory is not None:
            try:
                memory_context = await self.memory.prefetch(text)
            except Exception as exc:  # noqa: BLE001 — сбой памяти не блокирует ход
                log.warning("Контекст памяти не получен; ход без памяти: %s", exc)
                memory_context = ""

        # Контекст памяти впрыскивается в пользовательское сообщение,
        # а не в системный промпт (не ломаем кэш префикса).
        return inject_into_user_message(text, memory_context)

    # --- основной цикл ----------------------------------------------------

    async def run(self, user_input: str) -> TurnResult:
        """Выполнить ход до финального ответа или остановки."""
        result = TurnResult(turn_id=self.turn_id)
        started_at = time.monotonic()
        self.budgets.start()
        self._journal("turn.start", turn_id=self.turn_id, session_id=self.session_id)

        final_input = await self._prologue(user_input)
        self.messages.append(Message(role="user", content=final_input))

        await self._loop(result)
        await self._finalize()
        return self._finish(result, started_at)

    def _ensure_system_prompt(self) -> None:
        """Собрать системный промпт, если он отсутствует или устарел.

        Одна и та же сборка на первом ходе и на продолжении: продолжение
        живёт в другом процессе, где состояния промпта нет, а модель обязана
        видеть тот же system-промпт (кэш префикса и поведение модели).
        Пользовательское сообщение и контекст памяти здесь не добавляются:
        пролог не повторяется, добавляется только системный промпт.
        """
        if self.system_prompt_state.content is not None and not is_stale(
            self.system_prompt_state,
            model=self.model,
            provider=self.provider,
            platform=self.platform,
        ):
            return
        self.system_prompt_state = build_system_prompt(
            identity=self.identity,
            model=self.model,
            provider=self.provider,
            platform=self.platform,
        )

    async def resume(
        self,
        *,
        approved: bool,
        note: str = "",
        gates: Optional[Any] = None,
    ) -> TurnResult:
        """Продолжить ход с паузы: закрыть незавершённые вызовы и вернуться в цикл.

        Контекст памяти и пользовательский ввод не пересобираются: сообщения
        восстанавливаются из истории хода. Системный промпт, наоборот,
        восстанавливается (:meth:`_ensure_system_prompt`): пауза переживает
        перезапуск процесса, и продолжение обязано уйти в модель с тем же
        промптом, что и обычный ход.

        ``gates`` — резолвер ``call_id → запись гейта``: решение берётся из
        сохранённого ответа человека, а не из флага. Одобренный гейт —
        исполнение с предодобрением; `denied`/`cancelled`/`expired` — JSON-ошибка
        «отклонено человеком» без исполнения; `pending` — повторная пауза на том
        же гейте. Вызов без записи гейта (например, второй `tool_call` того же
        assistant-сообщения) проходит через хук гейта заново: нужен гейт —
        новая пауза, иначе исполнение. Без резолвера (прямой вызов API)
        действует прежнее правило флага ``approved``.
        """
        result = TurnResult(turn_id=self.turn_id)
        started_at = time.monotonic()
        self.budgets.start()
        self._ensure_system_prompt()
        self._journal(
            "turn.resume",
            turn_id=self.turn_id,
            approved=bool(approved),
        )

        paused_gate: Optional[dict[str, Any]] = None
        for name, args, call_id in self._unfinished_calls():
            gate_row: Optional[dict[str, Any]] = None
            if gates is not None:
                try:
                    gate_row = gates(call_id)
                except Exception as exc:  # noqa: BLE001 — нет записи — спросим хук
                    log.warning("Запись гейта не прочитана (%s): %s", call_id, exc)
                    gate_row = None

            if gate_row is not None:
                status = str(gate_row.get("status") or "")
                if status == "approved":
                    await self._call_tool(name, args, call_id, approval=_allow_all)
                elif status == "pending":
                    # Ответа ещё нет — повторная пауза на том же гейте.
                    paused_gate = gate_row
                    break
                else:
                    self._reject_call(
                        name,
                        call_id,
                        str(gate_row.get("answer") or note),
                    )
                continue

            if gates is None:
                # Прямой вызов API без резолвера: решение — из флага.
                if approved:
                    await self._call_tool(name, args, call_id, approval=_allow_all)
                else:
                    self._reject_call(name, call_id, note)
                continue

            # Записи гейта нет: спросить хук (второй вызов того же сообщения).
            gate, failed = self._ask_gate(name, args, call_id)
            if gate is not None:
                self._journal(
                    "gate.pause",
                    gate_id=gate.get("id"),
                    tool_name=name,
                    tool_call_id=call_id,
                )
                paused_gate = gate
                break
            if failed and self._config_gated(name):
                # Fail-closed: гейт обязателен, но хук сломан — не исполняем.
                self._reject_call(
                    name,
                    call_id,
                    "гейт недоступен: вызов отклонён",
                    reason="вызов отклонён: гейт недоступен",
                )
                continue
            await self._call_tool(name, args, call_id)

        if paused_gate is not None:
            result.paused = True
            result.gate_id = str(paused_gate.get("id") or "") or None
            result.completed = False
            result.final_response = None
        else:
            await self._loop(result)
        await self._finalize()
        return self._finish(result, started_at)

    async def _loop(self, result: TurnResult) -> None:
        """Основной цикл: вызов модели → redirect → инструменты → ответ."""
        iterations = 0
        while True:
            if self.control.stop_requested:
                result.interrupted = True
                result.final_response = self._last_assistant_text()
                break

            if iterations >= self.max_iterations or not self.budgets.can_call_model():
                result.completed = True
                result.final_response = self._last_assistant_text()
                break

            iterations += 1
            self.budgets.consume_iteration()
            result.api_calls += 1

            await self._maybe_compress()

            response, error = await self._call_model()
            if error is not None:
                result.failed = True
                result.error = error.message
                result.retryable = error.retryable
                break

            result.tokens_in += response.tokens_in
            result.tokens_out += response.tokens_out
            # Факт списывается в бюджет сразу после вызова: следующий
            # ``can_call_model`` увидит потолок себестоимости запроса.
            self.budgets.consume_cost(self._response_cost(response))

            redirect_text = self.control.take_redirect()
            if redirect_text is not None:
                # Redirect: частичный ответ понижается до текста, коррекция
                # добавляется как пользовательское сообщение, ход повторяется.
                if response.content:
                    self.messages.append(Message(role="assistant", content=response.content))
                self.messages.append(Message(role="user", content=redirect_text))
                continue

            if response.has_tool_calls:
                result.tool_calls += len(response.tool_calls)
                self.messages.append(
                    Message(
                        role="assistant",
                        content=response.content,
                        tool_calls=response.tool_calls,
                        reasoning=response.reasoning,
                    )
                )
                paused_gate = await self._execute_tools(response.tool_calls)
                if paused_gate is not None:
                    # Пауза: инструмент не исполнен, ход закрывается штатно,
                    # продолжение — отдельным вызовом ``resume``.
                    result.paused = True
                    result.gate_id = str(paused_gate.get("id") or "") or None
                    result.completed = False
                    result.final_response = None
                    return
                note = self.budgets.wind_down_note()
                if note:
                    self.messages.append(Message(role="tool", content=note, tool_call_id="budget-note"))
                continue

            self.messages.append(
                Message(role="assistant", content=response.content, reasoning=response.reasoning)
            )
            self.callbacks.emit_text(response.content or "")
            result.final_response = response.content
            result.completed = True
            break

    def _finish(self, result: TurnResult, started_at: float) -> TurnResult:
        """Заполнить общие поля результата и записать событие журнала."""
        result.messages = self.messages
        result.wall_s = time.monotonic() - started_at
        result.turn_id = self.turn_id
        self._journal(
            "turn.end",
            turn_id=self.turn_id,
            completed=result.completed,
            paused=result.paused,
            failed=result.failed,
            api_calls=result.api_calls,
            tool_calls=result.tool_calls,
        )
        return result

    # --- гейты и журнал -----------------------------------------------------

    def _journal(self, type: str, **fields: Any) -> None:
        """Событие журнала прогона; сбой хука не роняет ход."""
        if self.journal is None:
            return
        try:
            target = self.journal
            if callable(target):
                target(type, **fields)
            else:
                target.append(type, **fields)
        except Exception as exc:  # noqa: BLE001 — журнал не отменяет ход
            log.warning("Журнал хода недоступен (%s): %s", type, exc)

    def _ask_gate(
        self, name: str, args: Any, call_id: str
    ) -> tuple[Optional[dict[str, Any]], bool]:
        """Спросить гейт; вернуть ``(запись гейта, сбой_хука)``."""
        if self.gate is None:
            return None, False
        payload: dict[str, Any] = {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "tool_name": name,
            "args": args,
            "tool_call_id": call_id,
        }
        if self._gate_wants_messages:
            payload["messages"] = list(self.messages)
        try:
            gate = self.gate(**payload)
        except Exception as exc:  # noqa: BLE001 — сбой гейта не роняет ход
            log.warning("Хук гейта упал (%s): %s", name, exc)
            return None, True
        return (gate if isinstance(gate, dict) else None), False

    def _config_gated(self, name: str) -> bool:
        """Инструмент обязан проходить гейт по настройке (``gates.tools``)?"""
        predicate = getattr(self.gate, "gated", None)
        if not callable(predicate):
            return False
        try:
            return bool(predicate(name))
        except Exception:  # noqa: BLE001 — сбой предиката не роняет ход
            return False

    def _unfinished_calls(self) -> list[tuple[str, Any, str]]:
        """Вызовы последнего assistant-сообщения без tool-результата."""
        assistant = next(
            (
                message
                for message in reversed(self.messages)
                if message.role == "assistant" and message.tool_calls
            ),
            None,
        )
        if assistant is None:
            return []
        answered = {
            message.tool_call_id
            for message in self.messages
            if message.role == "tool" and message.tool_call_id
        }
        pending: list[tuple[str, Any, str]] = []
        for call in assistant.tool_calls:
            call_id = str(call.get("id") or "")
            if call_id and call_id in answered:
                continue
            pending.append(
                (str(call.get("name") or ""), call.get("arguments") or {}, call_id)
            )
        return pending

    def _reject_call(
        self,
        name: str,
        call_id: str,
        note: str,
        *,
        reason: str = "отклонено человеком",
    ) -> None:
        """Отказ: tool-результат с ошибкой вместо исполнения."""
        content = json.dumps(
            {
                "error": reason,
                "tool_name": name,
                "tool_call_id": call_id,
                "note": note,
            },
            ensure_ascii=False,
        )
        self.messages.append(
            Message(role="tool", content=content, tool_call_id=call_id, tool_name=name)
        )
        self._journal(
            "tool.result",
            tool_name=name,
            tool_call_id=call_id,
            rejected=True,
            chars=len(content),
        )

    # --- сжатие контекста ---------------------------------------------------

    async def _maybe_compress(self) -> None:
        """Сжать историю перед вызовом модели, если она переросла порог.

        Срабатывание: сообщений не меньше `compress_after_messages`, попыток
        меньше `compress_max_attempts`, план сжатия непуст. После сжатия история
        обязана стать короче, иначе результат отбрасывается. Любое исключение —
        предупреждение и ход на несжатой истории: сбой сжатия не роняет ход.
        """
        if self.compress_after_messages <= 0:
            return
        if len(self.messages) < self.compress_after_messages:
            return
        if self._compression_attempts >= self.compress_max_attempts:
            return

        try:
            plan = plan_compression(
                self.messages,
                head_protected=self.compress_head,
                tail_protected=self.compress_tail,
            )
        except Exception as exc:  # noqa: BLE001 — сжатие не блокирует ход
            self._compression_attempts += 1
            log.warning("План сжатия контекста не построен; ход на несжатой истории: %s", exc)
            return
        if not plan.summary_positions:
            return

        self._compression_attempts += 1
        before = len(self.messages)
        try:
            compressed = await compress_context(
                self.messages,
                self.summarizer,
                head_protected=self.compress_head,
                tail_protected=self.compress_tail,
            )
        except Exception as exc:  # noqa: BLE001 — сжатие не блокирует ход
            log.warning("Сжатие контекста не удалось; ход на несжатой истории: %s", exc)
            return
        if len(compressed) >= before:
            log.warning(
                "Сжатие контекста не уменьшило историю (%s → %s); оставлена исходная",
                before,
                len(compressed),
            )
            return
        self.messages = compressed

    # --- вызов модели -------------------------------------------------------

    async def _call_model(self):
        """Один вызов модели с ретраями транзиентных ошибок."""
        config = TransportConfig(
            model=self.model,
            messages=self._api_messages(),
            tools=self.tool_schemas,
            max_tokens=self.max_tokens,
        )

        async def factory():
            return await self.transport.call(config)

        response, error = await retry_transient(factory)
        return response, error

    def _response_cost(self, response: ModelResponse) -> float:
        """Себестоимость одного вызова модели (единицы вызывающего).

        Если транспорт/роутер принёс известную стоимость в ``response.cost``,
        используется она; иначе — прежняя формула по ``cost_per_1k_in/out``.
        """
        if response.cost is not None:
            return float(response.cost)
        return (
            max(0, int(response.tokens_in)) * self.cost_per_1k_in / 1000.0
            + max(0, int(response.tokens_out)) * self.cost_per_1k_out / 1000.0
        )

    def _api_messages(self) -> list[dict[str, Any]]:
        """История для API: системный промпт + клонированные сообщения.

        Nudge-сообщения learning loop в API не попадают: провайдер их не
        видит, дополнительных вызовов модели и пересборки промпта нет.
        """
        api = []
        if self.system_prompt_state.content:
            api.append({"role": "system", "content": self.system_prompt_state.content})
        visible = [message for message in self.messages if not is_nudge_message(message)]
        api.extend(to_api_messages(visible))
        return api

    # --- исполнение инструментов ---------------------------------------------

    async def _execute_tools(
        self, tool_calls: list[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        """Исполнить вызовы; вернуть гейт, на котором ход встал на паузу."""
        for call in tool_calls:
            name = call.get("name") or ""
            args = call.get("arguments") or {}
            call_id = call.get("id") or ""
            gate, failed = self._ask_gate(name, args, call_id)
            if gate is not None:
                # Снимок истории уже включает assistant-сообщение с этим
                # вызовом: после продолжения ход увидит, чего не хватает.
                self._journal(
                    "gate.pause",
                    gate_id=gate.get("id"),
                    tool_name=name,
                    tool_call_id=call_id,
                )
                return gate
            if failed and self._config_gated(name):
                # Fail-closed: инструмент обязан пройти гейт, а хук сломан —
                # не исполняем и просим человека повторить попытку.
                self._reject_call(
                    name,
                    call_id,
                    "гейт недоступен: вызов отклонён",
                    reason="вызов отклонён: гейт недоступен",
                )
                continue
            await self._call_tool(name, args, call_id)
        return None

    async def _call_tool(
        self,
        name: str,
        args: Any,
        call_id: str,
        *,
        approval: Optional[Any] = None,
    ) -> str:
        """Вызвать один инструмент и положить результат в историю.

        ``approval`` передаётся диспетчеру: при продолжении после паузы
        человек уже ответил на гейт, и второй раз спрашивать нельзя.
        """
        self._journal("tool.call", tool_name=name, tool_call_id=call_id)
        self.callbacks.emit_tool_event("start", {"name": name})

        if self.memory is not None:
            memory_result = await self.memory.handle_tool_call(name, args)
            if memory_result is not None:
                self.messages.append(
                    Message(role="tool", content=memory_result, tool_call_id=call_id, tool_name=name)
                )
                self.callbacks.emit_tool_event("finish", {"name": name})
                self._journal(
                    "tool.result",
                    tool_name=name,
                    tool_call_id=call_id,
                    chars=len(memory_result or ""),
                )
                return memory_result

        if self.tool_registry is not None:
            output = await handle_function_call(
                name, args, registry=self.tool_registry, approval=approval
            )
        else:
            output = json.dumps(
                {"error": "реестр инструментов не подключён"}, ensure_ascii=False
            )

        steer = self.control.take_steer()
        if steer:
            output = f"{output}\n\n{steer}"

        self.messages.append(
            Message(role="tool", content=output, tool_call_id=call_id, tool_name=name)
        )
        self.callbacks.emit_tool_event("finish", {"name": name})
        self._journal(
            "tool.result",
            tool_name=name,
            tool_call_id=call_id,
            chars=len(output or ""),
        )
        return output

    # --- финализация -----------------------------------------------------------

    async def _finalize(self) -> None:
        """Сброс счётчиков, синхронизация памяти, фоновые пост-обработчики."""
        if self.memory is not None:
            user_text = next(
                (m.content for m in reversed(self.messages) if m.role == "user"), ""
            ) or ""
            assistant_text = self._last_assistant_text() or ""
            try:
                await self.memory.sync_turn(user_text, assistant_text, to_api_messages(self.messages))
            except Exception:  # noqa: BLE001 — сбой синхронизации не роняет ход
                pass

        await self._learning_nudge()

    async def _learning_nudge(self) -> None:
        """Спросить learning loop о nudge и добавить его в историю.

        Сообщение добавляется после синхронизации памяти: следующий ход его
        не увидит в API (фильтр в :meth:`_api_messages`), а оператор увидит в
        ``TurnResult.messages``. Сбой и превышение бюджета хука (20 мс) не
        роняют ход: пишется предупреждение, nudge не добавляется.
        """
        if self.learning is None:
            return
        try:
            body = self.learning.on_turn_end(self.messages)
            if inspect.isawaitable(body):
                body = await asyncio.wait_for(body, timeout=LEARNING_HOOK_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("learning loop: хук не уложился в %s с; nudge пропущен", LEARNING_HOOK_TIMEOUT)
            return
        except Exception as exc:  # noqa: BLE001 — learning не отменяет ход
            log.warning("learning loop: nudge не собран: %s", exc)
            return
        content = wrap_nudge(body or "")
        if not content:
            return
        self.messages.append(
            Message(
                role="tool",
                content=content,
                tool_call_id=NUDGE_TOOL_CALL_ID,
                tool_name=NUDGE_TOOL_NAME,
            )
        )

    def _last_assistant_text(self) -> Optional[str]:
        for message in reversed(self.messages):
            if message.role == "assistant" and message.content:
                return message.content
        return None
