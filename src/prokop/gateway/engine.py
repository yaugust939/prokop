"""Оркестратор гейтвея.

Связывает подсистемы в единый конвейер обработки входящего события:
ключ сессии → авторизация → защита от параллельных ходов → кэш агентов →
агентный ход (инжектируемый колбэк ``run_turn``) → подготовка ответа.

Реальный запуск модельного хода не входит в ядро: он инжектируется колбэком
``run_turn(session_id, text) -> str`` (async). Если колбэк возвращает объект
хода (``TurnResult``) с полями ``tokens_in``/``tokens_out``/``failed``, движок
различает успех и сбой и передаёт факт расхода в шов ``hooks``.

Ядро не знает о тарифах, планах и лимитах. Ограничения хода подключаются
домен-нейтральным швом ``hooks`` (``prokop.gateway.hooks``): вердикт до хода,
заметка после, сигнал прерывания, периодический keepalive. Бюджеты хода
приходят фабрикой ``budget_factory``. Домен (лимиты, коды кампании) живёт в
отдельном пакете доступа и подключается снаружи.
"""

from __future__ import annotations

import asyncio
import inspect
import secrets
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from prokop.security.redact import env_secret_values, make_scrubber

from prokop.gateway.adapters import PlatformAdapter
from prokop.gateway.auth import SenderGate, UnauthorizedPolicy
from prokop.gateway.cache import AgentCache, ResponseCache
from prokop.gateway.events import (
    CONTROL_NEW,
    CONTROL_RESET,
    CONTROL_STOP,
    InboundEvent,
)
from prokop.gateway.guard import Admit, SessionGuard, TurnMode
from prokop.gateway.hooks import TurnContext, TurnVerdict
from prokop.gateway.response import prepare_response
from prokop.hooks.events import SessionEndEvent, TurnEndEvent
from prokop.logging_setup import get_logger
from prokop.loop.budgets import Budgets

log = get_logger("gateway.engine")


async def _await_hook_result(value: Any) -> None:
    """Дождаться awaitable-результата emit в фоновой задаче."""
    try:
        await value
    except Exception:  # noqa: BLE001 — hooks не роняют гейтвей
        pass

#: Текст отказа, если ``before_turn`` запретил ход без своего текста.
TURN_DENIED_TEXT = "Ход отклонён."


class HandleOutcome(str, Enum):
    """Итог обработки входящего события."""

    RESPONDED = "responded"
    IGNORED = "ignored"
    PAIRING = "pairing"
    QUEUED = "queued"
    CONTROL = "control"
    COMMAND = "command"
    CACHED = "cached"
    LIMIT = "limit"
    #: Ход начался, но модель вернула сбой (таймаут/ошибка провайдера).
    FAILED = "failed"


@dataclass
class HandleResult:
    """Результат обработки события."""

    outcome: HandleOutcome
    session_key: str
    text: Optional[str] = None
    #: Заметка после хода (в том числе «итог не зафиксирован»). ``None`` —
    #: замечаний нет; текст хода при этом не менялся.
    turn_note: Optional[str] = None


def _new_turn_id() -> str:
    return secrets.token_hex(8)


def _accepts_budgets(run_turn: Callable[..., Any]) -> bool:
    """Принимает ли колбэк хода именованный ``budgets``."""
    try:
        return "budgets" in inspect.signature(run_turn).parameters
    except (TypeError, ValueError):  # pragma: no cover — встроенные/шумные callable
        return False


@dataclass
class _TurnFacts:
    """Что движок знает о ходе после возврата колбэка."""

    text: str
    failed: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    error: Optional[str] = None
    iterations: int = 0
    tool_calls: int = 0
    retries: int = 0
    provider_switches: int = 0
    wall_s: float = 0.0
    trace_path: Optional[str] = None
    #: Ход сам опубликовал on_turn_end (через AgentTurn.hooks) — не дублируем.
    hook_emitted: bool = False


def _turn_facts(raw: Any) -> _TurnFacts:
    """Разобрать возврат колбэка: строка или объект хода."""
    if isinstance(raw, str) or raw is None:
        return _TurnFacts(text=raw or "")
    text = getattr(raw, "final_response", None)
    error = getattr(raw, "error", None)
    failed = bool(getattr(raw, "failed", False))
    if text is None:
        text = f"Не удалось выполнить ход: {error}" if error else ""
    return _TurnFacts(
        text=str(text),
        failed=failed,
        tokens_in=int(getattr(raw, "tokens_in", 0) or 0),
        tokens_out=int(getattr(raw, "tokens_out", 0) or 0),
        error=str(error) if error else None,
        iterations=int(getattr(raw, "api_calls", 0) or 0),
        tool_calls=int(getattr(raw, "tool_calls", 0) or 0),
        retries=int(getattr(raw, "retries", 0) or 0),
        provider_switches=int(getattr(raw, "provider_switches", 0) or 0),
        wall_s=float(getattr(raw, "wall_s", 0.0) or 0.0),
        trace_path=getattr(raw, "trace_path", None),
        hook_emitted=bool(getattr(raw, "_turn_end_hook_emitted", False)),
    )


class Gateway:
    """Ядро гейтвея: приём события, маршрутизация, агентный ход, ответ."""

    def __init__(
        self,
        run_turn: Callable[[str, str], Awaitable[str]],
        *,
        authorizer: Optional[SenderGate] = None,
        guard: Optional[SessionGuard] = None,
        cache: Optional[AgentCache] = None,
        agent_factory: Optional[Callable[[str], object]] = None,
        max_response_length: Optional[int] = None,
        control_handler: Optional[Callable[[str, str], str]] = None,
        event_command_handler: Optional[Callable[[InboundEvent], Optional[str]]] = None,
        command_handler: Optional[Callable[[str, str, str], Optional[str]]] = None,
        response_cache: Optional[ResponseCache] = None,
        hooks: Optional[object] = None,
        lifecycle_hooks: Optional[object] = None,
        budget_factory: Optional[Callable[[str], Optional[Budgets]]] = None,
    ) -> None:
        self.run_turn = run_turn
        self.authorizer = authorizer if authorizer is not None else SenderGate()
        self.guard = guard if guard is not None else SessionGuard()
        self.cache = cache if cache is not None else AgentCache()
        self.agent_factory = agent_factory
        self.max_response_length = max_response_length
        self.control_handler = control_handler
        #: Обработчик встроенных команд по событию (``/start``, ``/help``,
        #: ``/id``). Вызывается до legacy ``command_handler``, кэша и хода.
        self.event_command_handler = event_command_handler
        #: Обработчик команд уровня платформы. Возвращает готовый текст или
        #: ``None``, если команда не его.
        self.command_handler = command_handler
        #: Кэш ответов: попадание не запускает ход. Ключ — пользователь+текст.
        self.response_cache = response_cache
        self._turn_accepts_budgets = _accepts_budgets(run_turn)
        #: Шов ограничений хода (см. ``prokop.gateway.hooks``); ``None`` — нет.
        self.hooks = hooks
        #: Наблюдатели жизненного цикла (``HookDispatcher``); ``None`` — нет.
        if (
            lifecycle_hooks is None
            and hooks is not None
            and callable(getattr(hooks, "emit", None))
            and not any(
                callable(getattr(hooks, name, None))
                for name in ("before_turn", "after_turn", "abort_turn", "keepalive")
            )
        ):
            lifecycle_hooks = hooks
        self.lifecycle_hooks = lifecycle_hooks
        #: Фабрика бюджетов по ``user_key``; ``None`` — бюджеты не задаются.
        self.budget_factory = budget_factory
        self._session_turns: dict[str, int] = {}
        self._known_sessions: set[str] = set()
        self._evicting_control: set[str] = set()
        self._wrap_cache_evict()

    # --- hooks жизненного цикла -------------------------------------------

    def _wrap_cache_evict(self) -> None:
        cache = self.cache
        if not hasattr(cache, "on_evict"):
            return
        original = getattr(cache, "on_evict", None)

        def _on_evict(session: str, agent: Any) -> None:
            if callable(original):
                original(session, agent)
            else:
                unload = getattr(agent, "unload", None) or getattr(agent, "close", None)
                if callable(unload):
                    unload()
            if session not in self._evicting_control:
                self._emit_lifecycle_nowait(
                    SessionEndEvent(
                        session_id=session,
                        reason="evicted",
                        turns=self._session_turns.get(session, 0),
                        source="gateway",
                    )
                )

        try:
            cache.on_evict = _on_evict
        except Exception:  # noqa: BLE001
            pass

    async def _emit_lifecycle(self, event: Any) -> None:
        hooks = self.lifecycle_hooks
        if hooks is None:
            return
        try:
            emit = getattr(hooks, "emit", None)
            if not callable(emit):
                return
            result = emit(event)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 — hooks не влияют на ход
            log.warning("lifecycle hooks: событие не доставлено: %s", exc)

    def _emit_lifecycle_nowait(self, event: Any) -> None:
        hooks = self.lifecycle_hooks
        if hooks is None:
            return
        try:
            emit = getattr(hooks, "emit", None)
            if not callable(emit):
                return
            result = emit(event)
            if inspect.isawaitable(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(_await_hook_result(result))
        except Exception as exc:  # noqa: BLE001
            log.warning("lifecycle hooks: событие не доставлено: %s", exc)

    async def _session_end(self, session: str, reason: str) -> None:
        turns = self._session_turns.get(session, 0)
        self._session_turns[session] = 0
        await self._emit_lifecycle(
            SessionEndEvent(
                session_id=session,
                reason=reason,
                turns=turns,
                source="gateway",
            )
        )

    async def _emit_turn_end(
        self, session: str, turn_id: str, facts: _TurnFacts, status: str
    ) -> None:
        response = None
        if not facts.failed and facts.text is not None:
            response = make_scrubber(env_secret_values())(facts.text)
        await self._emit_lifecycle(
            TurnEndEvent(
                session_id=session,
                turn_id=turn_id,
                status=status,
                iterations=facts.iterations,
                tool_calls=facts.tool_calls,
                tokens_in=facts.tokens_in,
                tokens_out=facts.tokens_out,
                retries=facts.retries,
                provider_switches=facts.provider_switches,
                wall_s=facts.wall_s,
                trace_path=facts.trace_path,
                source="gateway",
                response=response,
                final_response=response,
            )
        )

    async def emit_session_end_all(self, reason: str = "stop") -> None:
        """Закрыть все известные сессии (остановка/вытеснение гейтвея)."""
        sessions = sorted(self._known_sessions)
        self._known_sessions.clear()
        for session in sessions:
            await self._session_end(session, reason)

    async def handle(self, event: InboundEvent) -> HandleResult:
        """Обработать одно входящее событие."""
        session = event.session_key
        user_key = f"{event.source.platform}:{event.author.user_id}"

        decision = self.authorizer.authorize(
            event.source.platform,
            event.author.user_id,
            chat_id=event.source.chat_id,
        )
        if not decision.allowed:
            if decision.policy is UnauthorizedPolicy.PAIR:
                return HandleResult(HandleOutcome.PAIRING, session, self._pairing_text())
            return HandleResult(HandleOutcome.IGNORED, session)

        control = event.control
        admit = self.guard.admit(session, control=control is not None)
        self._known_sessions.add(session)

        if control is not None:
            text = self._handle_control(session, control)
            if control == CONTROL_NEW:
                await self._session_end(session, "new")
            elif control == CONTROL_RESET:
                await self._session_end(session, "reset")
            return HandleResult(HandleOutcome.CONTROL, session, text)

        if self.event_command_handler is not None:
            text = self.event_command_handler(event)
            if text:
                return HandleResult(HandleOutcome.COMMAND, session, text)

        if event.is_command and self.command_handler is not None:
            text = self.command_handler(
                event.text, event.source.platform, event.author.user_id
            )
            if text is not None:
                return HandleResult(HandleOutcome.COMMAND, session, text)

        if admit is Admit.QUEUE:
            self.guard.enqueue(session, _new_turn_id())
            return HandleResult(HandleOutcome.QUEUED, session)

        if self.response_cache is not None:
            cached = self.response_cache.get(event.text, user_key=user_key)
            if cached is not None:
                return HandleResult(HandleOutcome.CACHED, session, cached)

        turn_id = _new_turn_id()
        ctx = TurnContext(
            session_key=session, user_key=user_key, turn_id=turn_id, text=event.text
        )

        # Агент, пометка активного хода и шов — под одним try/finally: любая
        # ошибка после входа в ход сообщается хукам (возврат резерва), а
        # фоновая задача не остаётся висеть.
        self._ensure_agent(session)
        self.guard.start(session, turn_id)
        turn_note: Optional[str] = None
        notes: list[str] = []
        keepalive: Optional[asyncio.Task] = None
        try:
            keepalive = self._start_keepalive(ctx)

            verdict = self._before_turn(ctx)
            if verdict is not None and not verdict.allowed:
                return HandleResult(
                    HandleOutcome.LIMIT, session, verdict.text or TURN_DENIED_TEXT
                )
            if verdict is not None and verdict.notes:
                notes.extend(str(note) for note in verdict.notes if note)

            self._session_turns[session] = self._session_turns.get(session, 0) + 1
            raw = await self._run(session, event.text, user_key)
            facts = _turn_facts(raw)
            if facts.failed:
                # Таймаут/сбой провайдера — ход не состоялся, шов отменяет его.
                self._abort_turn(ctx)
                if not facts.hook_emitted:
                    await self._emit_turn_end(session, turn_id, facts, "failed")
                return HandleResult(
                    HandleOutcome.FAILED,
                    session,
                    prepare_response(facts.text, max_length=self.max_response_length),
                )
            turn_note = self._after_turn(ctx, facts.tokens_in, facts.tokens_out)
            if turn_note:
                notes.append(turn_note)
        except BaseException:
            self._abort_turn(ctx)
            raise
        finally:
            await self._stop_task(keepalive)
            self.guard.finish(session, turn_id)

        prepared = prepare_response(facts.text, max_length=self.max_response_length)
        if self.response_cache is not None:
            self.response_cache.put(event.text, prepared, user_key=user_key)
        if notes:
            prepared = f"{prepared}\n\n" + "\n\n".join(notes)
        if not facts.hook_emitted:
            await self._emit_turn_end(session, turn_id, facts, "ok")
        return HandleResult(
            HandleOutcome.RESPONDED, session, prepared, turn_note=turn_note
        )

    # --- шов ограничений (hooks) -------------------------------------------

    def _hook(self, name: str) -> Optional[Callable[..., Any]]:
        """Метод хуков, если он задан; все методы шва опциональны."""
        if self.hooks is None:
            return None
        return getattr(self.hooks, name, None)

    def _before_turn(self, ctx: TurnContext) -> Optional[TurnVerdict]:
        """Спросить разрешение на ход; ``None`` — ограничений нет."""
        hook = self._hook("before_turn")
        if hook is None:
            return None
        return hook(ctx)

    def _after_turn(
        self, ctx: TurnContext, tokens_in: int, tokens_out: int
    ) -> Optional[str]:
        """Заметка после успешного хода; сбой хука не отменяет ответ."""
        hook = self._hook("after_turn")
        if hook is None:
            return None
        try:
            note = hook(ctx, tokens_in, tokens_out)
        except Exception as exc:  # noqa: BLE001 — ход уже состоялся
            log.warning("after_turn упал (%s): %s", ctx.turn_id, exc)
            return None
        return str(note) if note else None

    def _abort_turn(self, ctx: TurnContext) -> None:
        """Сообщить хукам, что ход прерван исключением или сбоем."""
        hook = self._hook("abort_turn")
        if hook is None:
            return
        try:
            hook(ctx)
        except Exception as exc:  # noqa: BLE001 — не подменяем исходную ошибку
            log.warning("abort_turn упал (%s): %s", ctx.turn_id, exc)

    def _start_keepalive(self, ctx: TurnContext) -> Optional[asyncio.Task]:
        """Запустить периодический ``keepalive`` на время хода (если включён)."""
        if self._hook("keepalive") is None:
            return None
        try:
            seconds = float(getattr(self.hooks, "keepalive_seconds", 0) or 0)
        except (TypeError, ValueError):
            return None
        if seconds <= 0:
            return None
        return asyncio.create_task(self._keepalive_loop(ctx, seconds))

    async def _keepalive_loop(self, ctx: TurnContext, seconds: float) -> None:
        """Сигналить хукам, что ход ещё идёт, раз в ``seconds``."""
        while True:
            await asyncio.sleep(seconds)
            hook = self._hook("keepalive")
            if hook is None:
                return
            try:
                hook(ctx)
            except Exception as exc:  # noqa: BLE001 — не роняем ход из-за сигнала
                log.warning("keepalive упал (%s): %s", ctx.turn_id, exc)

    @staticmethod
    async def _stop_task(task: Optional[asyncio.Task]) -> None:
        """Остановить фоновую задачу хода, не оставляя висящей."""
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # --- вызов хода ---------------------------------------------------------

    def _run(
        self, session: str, text: str, user_key: str
    ) -> Awaitable[Any]:
        """Вызвать колбэк хода; бюджет — если он задан и принимается."""
        budgets = self._budgets_for(user_key)
        if budgets is not None and self._turn_accepts_budgets:
            return self.run_turn(session, text, budgets=budgets)
        return self.run_turn(session, text)

    def _budgets_for(self, user_key: str) -> Optional[Budgets]:
        """Бюджет хода из фабрики обвязки; ``None`` — бюджета нет.

        Сбой фабрики логируется, и ход идёт без бюджета: это решение
        вызывающего, а не повод ронять ход.
        """
        if self.budget_factory is None:
            return None
        try:
            return self.budget_factory(user_key)
        except Exception as exc:  # noqa: BLE001 — ход без бюджета, но с логом
            log.warning("Фабрика бюджетов упала для %s: %s", user_key, exc)
            return None

    def _ensure_agent(self, session: str) -> None:
        if session in self.cache:
            return
        if self.agent_factory is not None:
            agent = self.agent_factory(session)
            if agent is not None:
                self.cache.put(session, agent)

    def _pairing_text(self) -> str:
        return "Код подтверждения: " + secrets.token_hex(3)

    def _handle_control(self, session: str, command: str) -> str:
        if self.control_handler is not None:
            return self.control_handler(session, command)
        if command == CONTROL_STOP:
            return "Ход остановлен."
        if command == CONTROL_NEW:
            self._evicting_control.add(session)
            try:
                self.cache.evict(session)
            finally:
                self._evicting_control.discard(session)
            return "Начат новый разговор."
        if command == CONTROL_RESET:
            self._evicting_control.add(session)
            try:
                self.cache.evict(session)
            finally:
                self._evicting_control.discard(session)
            return "Разговор сброшен."
        return "Команда обработана."
