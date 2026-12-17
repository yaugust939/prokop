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
import hashlib
import inspect
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.hooks.events import ToolResultEvent, TurnEndEvent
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
from prokop.loop.errors import ErrorKind, backoff_delay, classify_error
from prokop.loop.messages import Message, clone_messages, sanitize_text, to_api_messages
from prokop.loop.streaming import StreamCallbacks
from prokop.loop.system_prompt import SystemPromptState, build_system_prompt, is_stale
from prokop.logging_setup import get_logger
from prokop.memory.injection import inject_into_user_message
from prokop.memory.manager import MemoryManager
from prokop.providers.errors import ProviderError
from prokop.security.redact import env_secret_values, make_scrubber
from prokop.tools.dispatcher import (
    TOOL_ERROR_MARKER,
    handle_function_call,
    mark_preapproved,
)
from prokop.tools.registry import ToolRegistry
from prokop.tools.scope import bind_turn_scope, reset_turn_scope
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


async def _await_value(value: Any) -> Any:
    """Дождаться awaitable-результата (для фоновых задач hooks)."""
    return await value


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
    #: Аддитивные счётчики устойчивости (источник — транспорт, иначе 0).
    retries: int = 0
    provider_switches: int = 0
    #: Путь к JSONL-трассе хода (``None``, если трасса не включена).
    trace_path: Optional[str] = None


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
        reasoning_effort: Optional[str] = None,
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
        trace_writer: Optional[Any] = None,
        trace: Optional[Any] = None,
        trace_factory: Optional[Any] = None,
        hooks: Optional[Any] = None,
        hook_dispatcher: Optional[Any] = None,
        lifecycle_hooks: Optional[Any] = None,
        source: Optional[str] = None,
        parent_turn_id: Optional[str] = None,
        depth: int = 0,
        profile: Optional[str] = None,
        secrets: Optional[Any] = None,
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
        #: Уровень размышления модели (``low``/``medium``/``high`` или None):
        #: уходит в каждый вызов через :class:`TransportConfig`.
        self.reasoning_effort = reasoning_effort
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
        #: Источник хода для hooks/трассы (``cli``/``gateway``/``cron``/``subagent``).
        self.source = source or platform or "cli"
        self.parent_turn_id = parent_turn_id
        try:
            self.depth = max(0, int(depth))
        except (TypeError, ValueError):
            self.depth = 0
        self.profile_name = profile or provider or ""
        #: Явные секреты для редакции ответа в hooks (дополняют env/ключи).
        self._extra_secrets = list(secrets or ()) if not isinstance(secrets, str) else [secrets]
        #: Диспетчер hooks (наблюдатели) и opt-in писатель трассы.
        self.hooks = hooks or hook_dispatcher or lifecycle_hooks
        self._trace_writer = self._resolve_trace_writer(trace_writer, trace, trace_factory)
        self._trace_lock = threading.Lock()
        #: Реестр выполненных вызовов инструментов (``exec_id`` → результат).
        self._executed_exec_ids: set[str] = set()
        self._executed_results: dict[str, str] = {}
        self.executed_exec_ids = self._executed_exec_ids
        self._tool_seq = 0
        self._model_call_seq = 0
        self._transport_events_seen = 0
        self._install_hook_error_sink()

    # --- трасса и hooks ---------------------------------------------------

    def _resolve_trace_writer(
        self, trace_writer: Any, trace: Any, trace_factory: Any
    ) -> Any:
        candidate = trace_writer if trace_writer is not None else trace
        if candidate is not None:
            if callable(getattr(candidate, "emit", None)) or callable(
                getattr(candidate, "write", None)
            ):
                return candidate
            if callable(candidate):
                trace_factory = trace_factory or candidate
        if trace_factory is not None and callable(trace_factory):
            try:
                writer = trace_factory(
                    session_id=self.session_id, turn_id=self.turn_id
                )
            except TypeError:
                try:
                    writer = trace_factory()
                except Exception as exc:  # noqa: BLE001 — трасса не роняет ход
                    log.warning("trace: фабрика трассы не создала писателя: %s", exc)
                    return None
            except Exception as exc:  # noqa: BLE001
                log.warning("trace: фабрика трассы не создала писателя: %s", exc)
                return None
            if writer is not None and (
                callable(getattr(writer, "emit", None))
                or callable(getattr(writer, "write", None))
            ):
                return writer
        return None

    def _trace_event(self, event_type: str, **fields: Any) -> None:
        writer = self._trace_writer
        if writer is None:
            return
        data: dict[str, Any] = {}
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.turn_id:
            data["turn_id"] = self.turn_id
        if self.parent_turn_id is not None:
            data["parent_turn_id"] = self.parent_turn_id
        if self.depth:
            data["depth"] = self.depth
        data.update(fields)
        try:
            with self._trace_lock:
                emit = getattr(writer, "emit", None)
                if callable(emit):
                    emit(event_type, **data)
                else:
                    write = getattr(writer, "write", None)
                    if callable(write):
                        write({"type": event_type, **data})
        except Exception as exc:  # noqa: BLE001 — трасса не роняет ход
            log.warning("trace: событие %s не записано: %s", event_type, exc)

    async def _emit_hook(self, event: Any) -> None:
        if self.hooks is None:
            return
        try:
            emit = getattr(self.hooks, "emit", None)
            if not callable(emit):
                return
            result = emit(event)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 — hooks не влияют на ход
            log.warning("hooks: событие не доставлено: %s", exc)

    def _install_hook_error_sink(self) -> None:
        dispatcher = self.hooks
        writer = self._trace_writer
        if dispatcher is None or writer is None:
            return
        if not hasattr(dispatcher, "on_hook_error"):
            return
        previous = getattr(dispatcher, "on_hook_error", None)

        def _sink(record: Any = None, *args: Any, **kwargs: Any) -> None:
            hook_name: Any = None
            event_name: Any = None
            error_text: Any = None
            if isinstance(record, dict) or hasattr(record, "get"):
                hook_name = record.get("hook")
                event_name = record.get("event")
                error_text = record.get("error")
            elif args:
                hook_name = record
                event_name = args[0] if len(args) >= 1 else None
                error_text = args[1] if len(args) >= 2 else None
            elif record is not None:
                hook_name = getattr(record, "hook", None)
                event_name = getattr(record, "event", None)
                error_text = getattr(record, "error", None)
            if kwargs:
                hook_name = kwargs.get("hook", hook_name)
                event_name = kwargs.get("event", event_name)
                error_text = kwargs.get("error", error_text)
            self._trace_event(
                "hook_error",
                hook=hook_name,
                event=event_name,
                error=str(error_text if error_text is not None else "error"),
            )
            if callable(previous):
                attempts = []
                if isinstance(record, dict) or hasattr(record, "get") or record is not None:
                    attempts.append(lambda: previous(record))
                if args:
                    attempts.append(lambda: previous(record, *args, **kwargs))
                attempts.append(
                    lambda: previous(
                        hook=hook_name, event=event_name, error=error_text
                    )
                )
                for call in attempts:
                    try:
                        result = call()
                        if inspect.isawaitable(result):
                            try:
                                asyncio.get_running_loop().create_task(result)
                            except RuntimeError:
                                asyncio.run(result)
                        break
                    except Exception:
                        continue

        try:
            dispatcher.on_hook_error = _sink
        except Exception:  # noqa: BLE001
            pass

    def _trace_turn_start(self) -> None:
        self._trace_event(
            "turn_start",
            source=self.source,
            profile=self.profile_name,
            provider=self.provider,
            model=self.model,
            budgets={
                "iterations": self.budgets.iteration_budget,
                "wall_seconds": self.budgets.run_budget_seconds,
                "cost": self.budgets.cost_budget,
            },
        )

    def _transport_snapshot(self) -> dict[str, Any]:
        transport = self.transport
        snapshot: dict[str, Any] = {}
        getter = getattr(transport, "usage_snapshot", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                value = None
            if isinstance(value, dict):
                snapshot.update(value)
        for key in ("retries", "provider_switches"):
            if key not in snapshot:
                try:
                    snapshot[key] = int(getattr(transport, key, 0) or 0)
                except (TypeError, ValueError):
                    snapshot[key] = 0
        current_provider = getattr(transport, "current_provider", None)
        if current_provider is None:
            current = getattr(transport, "current_target", None)
            current_provider = getattr(current, "provider", None)
        if current_provider is not None:
            snapshot.setdefault("_current_provider", current_provider)
        return snapshot

    def _take_transport_events(self) -> list[Any]:
        transport = self.transport
        for name in ("drain_events", "take_events", "pop_events", "consume_events"):
            fn = getattr(transport, name, None)
            if callable(fn):
                try:
                    value = fn()
                except Exception:  # noqa: BLE001
                    return []
                return list(value) if isinstance(value, (list, tuple)) else []
        events = getattr(transport, "events", None)
        if isinstance(events, list):
            start = self._transport_events_seen
            new = list(events[start:])
            self._transport_events_seen = len(events)
            return new
        return []

    def _emit_transport_events(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        error: Any,
        error_category: Optional[str],
    ) -> None:
        reported_retries = 0
        reported_switches = 0
        for item in self._take_transport_events():
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("event") or "")
            if kind == "retry":
                category = (
                    item.get("category")
                    or item.get("reason")
                    or item.get("cause")
                    or error_category
                    or "transient"
                )
                delay = item.get("delay_s", item.get("delay", 0.0))
                try:
                    delay_val = float(delay or 0.0)
                except (TypeError, ValueError):
                    delay_val = 0.0
                attempt = item.get("attempt", 0)
                self._trace_event(
                    "retry",
                    category=str(category),
                    delay_s=delay_val,
                    attempt=attempt if attempt is not None else 0,
                )
                reported_retries += 1
            elif kind == "provider_switch":
                from_provider = (
                    item.get("from_provider")
                    or item.get("from")
                    or self.provider
                )
                to_provider = (
                    item.get("to_provider") or item.get("to") or self.provider
                )
                reason = item.get("reason") or error_category or "fallback"
                self._trace_event(
                    "provider_switch",
                    from_provider=str(from_provider),
                    to_provider=str(to_provider),
                    reason=str(reason),
                )
                reported_switches += 1

        before_fallbacks = before.get("fallbacks")
        after_fallbacks = after.get("fallbacks")
        if isinstance(after_fallbacks, list):
            start_index = len(before_fallbacks) if isinstance(before_fallbacks, list) else 0
            for item in after_fallbacks[start_index:]:
                if not isinstance(item, dict):
                    continue
                from_provider = (
                    item.get("from_provider")
                    or item.get("from_model")
                    or item.get("from")
                    or self.provider
                )
                to_provider = (
                    item.get("to_provider")
                    or item.get("to_model")
                    or item.get("to")
                    or self.provider
                )
                reason = item.get("reason") or item.get("error_kind") or error_category or "fallback"
                self._trace_event(
                    "provider_switch",
                    from_provider=str(from_provider),
                    to_provider=str(to_provider),
                    reason=str(reason),
                )
                reported_switches += 1

        retries_delta = max(
            0, int(after.get("retries", 0) or 0) - int(before.get("retries", 0) or 0)
        )
        switches_delta = max(
            0,
            int(after.get("provider_switches", 0) or 0)
            - int(before.get("provider_switches", 0) or 0),
        )
        switches_delta = max(switches_delta, reported_switches)
        for index in range(max(0, retries_delta - reported_retries)):
            self._trace_event(
                "retry",
                category=str(error_category or "transient"),
                delay_s=0.0,
                attempt=index + 2,
            )
        from_provider = before.get("_current_provider") or self.provider
        to_provider = after.get("_current_provider") or self.provider
        for _ in range(max(0, switches_delta - reported_switches)):
            self._trace_event(
                "provider_switch",
                from_provider=str(from_provider),
                to_provider=str(to_provider),
                reason=str(error_category or "fallback"),
            )

    def _current_key_id(self) -> Optional[str]:
        transport = self.transport
        candidates = [transport]
        for attr in ("inner", "_inner"):
            nested = getattr(transport, attr, None)
            if nested is not None:
                candidates.append(nested)
        current_target = getattr(transport, "current_target", None)
        pool = getattr(current_target, "keypool", None)
        if pool is not None:
            candidates.append(pool)
        for candidate in candidates:
            fn = getattr(candidate, "current_key_id", None)
            if callable(fn):
                try:
                    value = fn()
                except Exception:  # noqa: BLE001
                    value = None
                if isinstance(value, str) and value:
                    return value
            value = getattr(candidate, "key_id", None)
            if isinstance(value, str) and value:
                return value
            pool_attr = getattr(candidate, "keypool", None)
            if pool_attr is not None:
                fn2 = getattr(pool_attr, "current_key_id", None)
                if callable(fn2):
                    try:
                        nested_value = fn2()
                    except Exception:  # noqa: BLE001
                        nested_value = None
                    if isinstance(nested_value, str) and nested_value:
                        return nested_value
        return None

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

    def _begin_transport_turn(self) -> None:
        """Сообщить транспорту о начале нового хода (сброс индекса/счётчиков)."""
        begin = getattr(self.transport, "begin_turn", None)
        if not callable(begin):
            return
        try:
            begin()
        except Exception as exc:  # noqa: BLE001 — сброс не отменяет ход
            log.warning("транспорт: begin_turn не выполнен: %s", exc)

    async def run(self, user_input: str) -> TurnResult:
        """Выполнить ход до финального ответа или остановки."""
        result = TurnResult(turn_id=self.turn_id)
        started_at = time.monotonic()
        scope_binding = bind_turn_scope(self.turn_id, self.session_id)
        try:
            self.budgets.start()
            self._begin_transport_turn()
            self._journal("turn.start", turn_id=self.turn_id, session_id=self.session_id)
            self._trace_turn_start()

            final_input = await self._prologue(user_input)
            self.messages.append(Message(role="user", content=final_input))

            await self._loop(result)
            await self._finalize()
            result = self._finish(result, started_at)
            await self._emit_turn_end_hook(result)
            return result
        finally:
            reset_turn_scope(scope_binding)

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
        scope_binding = bind_turn_scope(self.turn_id, self.session_id)
        try:
            self.budgets.start()
            self._begin_transport_turn()
            self._ensure_system_prompt()
            self._journal(
                "turn.resume",
                turn_id=self.turn_id,
                approved=bool(approved),
            )
            self._trace_turn_start()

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
            result = self._finish(result, started_at)
            await self._emit_turn_end_hook(result)
            return result
        finally:
            reset_turn_scope(scope_binding)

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
        snapshot = self._transport_snapshot()
        result.retries = int(snapshot.get("retries", 0) or 0)
        result.provider_switches = int(snapshot.get("provider_switches", 0) or 0)
        writer = self._trace_writer
        writer_path = getattr(writer, "path", None) if writer is not None else None
        result.trace_path = str(writer_path) if writer_path is not None else None
        status = self._turn_status(result)
        self._trace_event(
            "turn_end",
            status=status,
            iterations=result.api_calls,
            wall_s=float(result.wall_s),
            tokens_in=int(result.tokens_in),
            tokens_out=int(result.tokens_out),
            tool_calls=int(result.tool_calls),
            retries=result.retries,
            provider_switches=result.provider_switches,
        )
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

    def _turn_status(self, result: TurnResult) -> str:
        if result.interrupted or result.paused:
            return "aborted"
        try:
            if self.budgets.wall_time_exceeded() or self.budgets.cost_exceeded():
                return "budget"
        except Exception:  # noqa: BLE001
            pass
        if result.failed:
            return "failed"
        return "ok"

    def _response_scrubber(self):
        """Редактор известных секретов для текста ответа в hook-событии."""
        values = list(self._extra_secrets)
        values.extend(env_secret_values())

        def _collect(obj: Any, seen: set[int]) -> None:
            if obj is None:
                return
            ident = id(obj)
            if ident in seen:
                return
            seen.add(ident)
            if isinstance(obj, str):
                if len(obj) >= 6:
                    values.append(obj)
                return
            if isinstance(obj, (list, tuple)):
                for item in obj:
                    _collect(item, seen)
                return
            if isinstance(obj, dict):
                for item in obj.values():
                    _collect(item, seen)
                return
            for attr in (
                "api_key",
                "inner",
                "_inner",
                "targets",
                "_transports",
                "transport",
                "_cached_transports",
            ):
                try:
                    value = getattr(obj, attr, None)
                except Exception:  # noqa: BLE001
                    value = None
                if value is not None:
                    _collect(value, seen)

        _collect(self.transport, set())
        return make_scrubber(values)

    async def _emit_turn_end_hook(self, result: TurnResult) -> None:
        if self.hooks is None:
            return
        scrubber = self._response_scrubber()
        raw_response = result.final_response
        response = scrubber(raw_response) if raw_response is not None else None
        event = TurnEndEvent(
            session_id=self.session_id or "",
            turn_id=self.turn_id,
            status=self._turn_status(result),
            iterations=int(result.api_calls),
            tool_calls=int(result.tool_calls),
            tokens_in=int(result.tokens_in),
            tokens_out=int(result.tokens_out),
            retries=int(result.retries),
            provider_switches=int(result.provider_switches),
            wall_s=float(result.wall_s),
            trace_path=result.trace_path,
            parent_turn_id=self.parent_turn_id,
            depth=self.depth,
            source=self.source,
            response=response,
            final_response=response,
            profile=self.profile_name,
        )
        try:
            result._turn_end_hook_emitted = True
        except Exception:  # noqa: BLE001
            pass
        await self._emit_hook(event)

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
        exec_id = self._next_exec_id(call_id)
        self._record_tool_trace(
            name=name,
            call_id=call_id,
            exec_id=exec_id,
            args={"note": note},
            output=content,
            duration_ms=0.0,
            outcome="denied",
            decision="deny",
        )
        if self.hooks is not None:
            event = ToolResultEvent(
                session_id=self.session_id or "",
                turn_id=self.turn_id,
                tool=name,
                outcome="denied",
                duration_ms=0.0,
                message_id=len(self.messages) - 1,
                parent_turn_id=self.parent_turn_id,
                depth=self.depth,
                source=self.source,
                tool_call_id=call_id,
                decision="deny",
            )
            try:
                result = self.hooks.emit(event)
                if inspect.isawaitable(result):
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None
                    if loop is not None:
                        loop.create_task(_await_value(result))
            except Exception as exc:  # noqa: BLE001
                log.warning("hooks: событие отказа не доставлено: %s", exc)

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
        self._trace_event(
            "compression",
            messages_before=before,
            messages_after=len(compressed),
            tokens=0,
        )

    # --- вызов модели -------------------------------------------------------

    async def _single_transport_call(self, config: TransportConfig) -> ModelResponse:
        """Одна попытка вызова транспорта с остатком настенного бюджета на ожидание."""
        transport = self.transport
        remaining = None
        try:
            remaining = self.budgets.wall_remaining()
        except Exception:  # noqa: BLE001
            remaining = None
        restore: list[tuple[str, Any]] = []
        if remaining is not None:
            for attr in ("_max_wait_s", "max_wait_s"):
                if hasattr(transport, attr):
                    old = getattr(transport, attr)
                    if old is None or (
                        isinstance(old, (int, float)) and not isinstance(old, bool)
                    ):
                        try:
                            restore.append((attr, old))
                            value = max(0.0, remaining)
                            if isinstance(old, (int, float)) and not isinstance(old, bool):
                                value = min(float(old), value)
                            setattr(transport, attr, value)
                        except Exception:  # noqa: BLE001
                            pass
        try:
            return await transport.call(config)
        finally:
            for attr, old in restore:
                try:
                    setattr(transport, attr, old)
                except Exception:  # noqa: BLE001
                    pass

    async def _call_model(self):
        """Один вызов модели; повторы принадлежат транспорту (``handles_retries``).

        Для старых транспортов без ``handles_retries`` сохраняется прежняя
        совместимая обёртка (до 3 попыток по retryable-ошибкам).
        """
        config = TransportConfig(
            model=self.model,
            messages=self._api_messages(),
            tools=self.tool_schemas,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort,
        )
        before = self._transport_snapshot()
        started = time.monotonic()
        self._model_call_seq += 1
        response: Optional[ModelResponse] = None
        error: Optional[Any] = None
        error_category: Optional[str] = None

        handles_retries = bool(getattr(self.transport, "handles_retries", False))
        if handles_retries:
            try:
                response = await self._single_transport_call(config)
            except Exception as exc:  # noqa: BLE001 — классифицируем
                classified = classify_error(exc)
                if classified.kind is ErrorKind.LOCAL:
                    raise
                error = classified
                error_category = (
                    exc.category
                    if isinstance(exc, ProviderError)
                    else classified.kind.value
                )
        else:
            for attempt in range(3):
                try:
                    response = await self._single_transport_call(config)
                    error = None
                    error_category = None
                    break
                except Exception as exc:  # noqa: BLE001
                    classified = classify_error(exc)
                    if classified.kind is ErrorKind.LOCAL:
                        raise
                    error = classified
                    error_category = (
                        exc.category
                        if isinstance(exc, ProviderError)
                        else classified.kind.value
                    )
                    if not classified.retryable or attempt == 2:
                        break
                    await asyncio.sleep(backoff_delay(attempt))

        duration_ms = (time.monotonic() - started) * 1000.0
        after = self._transport_snapshot()
        self._emit_transport_events(before, after, error, error_category)
        retries_delta = max(
            0, int(after.get("retries", 0) or 0) - int(before.get("retries", 0) or 0)
        )

        provider = self.provider
        model = self.model
        finish_reason = None
        tokens_in = None
        tokens_out = None
        if response is not None:
            provider = getattr(response, "provider", None) or self.provider
            model = getattr(response, "model", None) or self.model
            finish_reason = getattr(response, "finish_reason", None)
            if getattr(response, "usage_present", False):
                tokens_in = getattr(response, "tokens_in", None)
                tokens_out = getattr(response, "tokens_out", None)
        trace_fields: dict[str, Any] = {
            "provider": provider,
            "model": model,
            "key_id": self._current_key_id(),
            "attempt": 1 + retries_delta,
            "latency_ms": round(duration_ms, 3),
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "finish_reason": finish_reason,
            "error_category": error_category,
        }
        # В режиме capture: full пишем ответ модели — этого достаточно для
        # ReplayTransport; редакцию секретов выполняет TraceWriter на записи.
        writer = self._trace_writer
        capture = str(getattr(writer, "capture", "") or "").lower()
        if writer is not None and capture == "full" and response is not None:
            trace_fields["response"] = {
                "content": response.content,
                "tool_calls": list(response.tool_calls or ()),
                "reasoning": response.reasoning,
                "finish_reason": response.finish_reason,
                "tokens_in": response.tokens_in,
                "tokens_out": response.tokens_out,
                "model": getattr(response, "model", None),
                "provider": getattr(response, "provider", None),
                "usage_present": bool(getattr(response, "usage_present", False)),
            }
        self._trace_event("model_call", **trace_fields)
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

    def _next_exec_id(self, call_id: str) -> str:
        """Детерминированный ``exec_id``: ``turn_id`` + ``call_id`` или индекс."""
        self._tool_seq += 1
        suffix = call_id if call_id else f"idx-{self._tool_seq}"
        return f"{self.turn_id}:{suffix}"

    def _tool_outcome(self, output: Any) -> str:
        text = str(output or "")
        if TOOL_ERROR_MARKER in text:
            return "error"
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return "ok"
        if isinstance(parsed, dict) and parsed.get("error"):
            return "error"
        return "ok"

    def _record_tool_trace(
        self,
        *,
        name: str,
        call_id: str,
        exec_id: str,
        args: Any,
        output: str,
        duration_ms: float,
        outcome: str,
        decision: str,
    ) -> None:
        raw = str(output or "")
        data = raw.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        message_ref = len(self.messages) - 1
        self._trace_event(
            "tool_call",
            tool=name,
            call_id=call_id,
            exec_id=exec_id,
            arguments=args,
            decision=decision,
            policy=decision,
            duration_ms=round(float(duration_ms), 3),
            outcome=outcome,
            result_size=len(data),
            result_bytes=len(data),
            result_sha256=digest,
            message_id=message_ref,
            message_ref=message_ref,
        )

    async def _emit_tool_hook(
        self,
        *,
        name: str,
        call_id: str,
        outcome: str,
        duration_ms: float,
        message_id: Any,
        decision: str,
    ) -> None:
        await self._emit_hook(
            ToolResultEvent(
                session_id=self.session_id or "",
                turn_id=self.turn_id,
                tool=name,
                outcome=outcome,
                duration_ms=float(duration_ms),
                message_id=message_id,
                parent_turn_id=self.parent_turn_id,
                depth=self.depth,
                source=self.source,
                tool_call_id=call_id,
                decision=decision,
            )
        )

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
        Повторный вызов с тем же ``exec_id`` не исполняет инструмент заново:
        возвращается сохранённый результат.
        """
        exec_id = self._next_exec_id(call_id)
        if exec_id in self._executed_results:
            output = self._executed_results[exec_id]
            self.messages.append(
                Message(role="tool", content=output, tool_call_id=call_id, tool_name=name)
            )
            self._journal(
                "tool.result",
                tool_name=name,
                tool_call_id=call_id,
                cached=True,
                chars=len(output or ""),
            )
            self._record_tool_trace(
                name=name,
                call_id=call_id,
                exec_id=exec_id,
                args=args,
                output=output,
                duration_ms=0.0,
                outcome=self._tool_outcome(output),
                decision="allow",
            )
            await self._emit_tool_hook(
                name=name,
                call_id=call_id,
                outcome=self._tool_outcome(output),
                duration_ms=0.0,
                message_id=len(self.messages) - 1,
                decision="allow",
            )
            return output

        self._journal("tool.call", tool_name=name, tool_call_id=call_id)
        self.callbacks.emit_tool_event("start", {"name": name})
        started = time.monotonic()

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
                self._executed_exec_ids.add(exec_id)
                self._executed_results[exec_id] = memory_result
                duration_ms = (time.monotonic() - started) * 1000.0
                outcome = self._tool_outcome(memory_result)
                self._record_tool_trace(
                    name=name,
                    call_id=call_id,
                    exec_id=exec_id,
                    args=args,
                    output=memory_result,
                    duration_ms=duration_ms,
                    outcome=outcome,
                    decision="allow",
                )
                await self._emit_tool_hook(
                    name=name,
                    call_id=call_id,
                    outcome=outcome,
                    duration_ms=duration_ms,
                    message_id=len(self.messages) - 1,
                    decision="allow",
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
        self._executed_exec_ids.add(exec_id)
        self._executed_results[exec_id] = output
        duration_ms = (time.monotonic() - started) * 1000.0
        outcome = self._tool_outcome(output)
        self._record_tool_trace(
            name=name,
            call_id=call_id,
            exec_id=exec_id,
            args=args,
            output=output,
            duration_ms=duration_ms,
            outcome=outcome,
            decision="allow",
        )
        await self._emit_tool_hook(
            name=name,
            call_id=call_id,
            outcome=outcome,
            duration_ms=duration_ms,
            message_id=len(self.messages) - 1,
            decision="allow",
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
