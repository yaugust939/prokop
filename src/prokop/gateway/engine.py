"""Оркестратор гейтвея.

Связывает подсистемы в единый конвейер обработки входящего события:
ключ сессии → авторизация → защита от параллельных ходов → кэш агентов →
агентный ход (инжектируемый колбэк ``run_turn``) → подготовка ответа.

Реальный запуск модельного хода не входит в ядро: он инжектируется колбэком
``run_turn(session_id, text) -> str`` (async). Если колбэк возвращает объект
хода (``TurnResult``) с полями ``tokens_in``/``tokens_out``/``failed``, движок
считает фактическую себестоимость в рублях и различает успех и сбой.

Квоты — не свойство ядра, а подключаемая обвязка. По умолчанию гейтвей
поднимается и отвечает без квот (``require_quota=False``); строгий режим
включается явно — ``require_quota=True`` требует ``guard.quota`` и
``plan_resolver``. Импорт ``prokop.quota.policy`` ленивый: он нужен только
когда квоты действительно подключены.

Ограничения хода (лимиты, режимы, заметки) приходят через домен-нейтральный
шов ``hooks`` (см. ``prokop.gateway.hooks``). Долгий ход продлевает свой
резерв heartbeat-ом раз в ``quota_heartbeat_seconds``, поэтому реапер не
возвращает живой резерв.
"""

from __future__ import annotations

import asyncio
import inspect
import secrets
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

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
from prokop.logging_setup import get_logger
from prokop.loop.budgets import Budgets

if TYPE_CHECKING:  # квоты — опциональная обвязка, в рантайме импорт ленивый
    from prokop.quota.policy import PriceTable, QuotaPolicy

log = get_logger("gateway.engine")

#: Как часто долгий ход продлевает свой резерв (секунды).
QUOTA_HEARTBEAT_SECONDS = 5 * 60

#: Текст отказа, если ``before_turn`` запретил ход без своего текста.
TURN_DENIED_TEXT = "Ход отклонён."


class QuotaRequiredError(RuntimeError):
    """Гейтвей поднят без квот там, где без них нельзя (режим беты)."""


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
    #: Заметка к состоявшемуся ходу: итог не зафиксирован (например, квота
    #: не учтена). ``None`` — замечаний нет; текст хода при этом не менялся.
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
        command_handler: Optional[Callable[[str, str, str], Optional[str]]] = None,
        response_cache: Optional[ResponseCache] = None,
        quota_cost_estimate: Optional[float] = None,
        plan_resolver: Optional[Callable[[str], Any]] = None,
        policy: Optional["QuotaPolicy"] = None,
        pricing: Optional["PriceTable"] = None,
        require_quota: bool = False,
        quota_heartbeat_seconds: float = QUOTA_HEARTBEAT_SECONDS,
        audit: Optional[object] = None,
        hooks: Optional[object] = None,
        budget_factory: Optional[Callable[[str], Optional[Budgets]]] = None,
    ) -> None:
        self.run_turn = run_turn
        self.authorizer = authorizer if authorizer is not None else SenderGate()
        self.guard = guard if guard is not None else SessionGuard()
        self.cache = cache if cache is not None else AgentCache()
        self.agent_factory = agent_factory
        self.max_response_length = max_response_length
        self.control_handler = control_handler
        #: Обработчик команд доступа (``/promo``, ``/plan``, ...). Возвращает
        #: готовый текст или ``None``, если команда не его.
        self.command_handler = command_handler
        #: Кэш ответов: попадание не списывает ``msg``. Ключ — пользователь+текст.
        self.response_cache = response_cache
        #: Оценка себестоимости хода для резерва ``cost``. ``None`` — резерв
        #: по потолку запроса плана (``cost.per_request``), ``0`` — без резерва.
        self.quota_cost_estimate = (
            None if quota_cost_estimate is None else float(quota_cost_estimate)
        )
        #: Резолвер плана по ``user_key`` (обычно ``PromoService.plan_for``).
        self.plan_resolver = plan_resolver
        #: Политика квот: из неё берутся лимиты плана для бюджета хода.
        self.policy = policy
        #: Тарифы токенов. ``None`` — взять из политики, а если её нет — значения
        #: по умолчанию при первом расчёте (импорт квот не тянется заранее).
        self.pricing = (
            pricing if pricing is not None else (policy.pricing if policy is not None else None)
        )
        self._turn_accepts_budgets = _accepts_budgets(run_turn)
        #: Шов ограничений хода (см. ``prokop.gateway.hooks``); ``None`` — нет.
        self.hooks = hooks
        #: Фабрика бюджетов по ``user_key``; задана — заменяет расчёт из политики.
        self.budget_factory = budget_factory
        #: Строгий режим: без квот и резолвера плана гейтвей не стартует.
        #: Включается явно; по умолчанию гейтвей работает без квот.
        self.require_quota = bool(require_quota)
        #: Период heartbeat живого резерва; 0 — не продлевать.
        self.quota_heartbeat_seconds = max(0.0, float(quota_heartbeat_seconds))
        self._audit = audit
        if self.require_quota:
            missing = []
            if self.guard.quota is None:
                missing.append("guard.quota=SessionGuard(quota=...)")
            if self.plan_resolver is None:
                missing.append("plan_resolver=PromoService.plan_for")
            if missing:
                raise QuotaRequiredError(
                    "Гейтвей без квот в обязательном режиме: не переданы "
                    + ", ".join(missing)
                    + ". Строгий режим включён явно; гейтвей без квот "
                    "поднимается с require_quota=False."
                )
        elif self.guard.quota is None:
            log.info(
                "Квоты не подключены к гейтвею: лимиты планов не проверяются. "
                "Для строгого режима передайте guard=SessionGuard(quota=...) "
                "и plan_resolver с require_quota=True."
            )

    async def handle(self, event: InboundEvent) -> HandleResult:
        """Обработать одно входящее событие."""
        session = event.session_key
        user_key = f"{event.source.platform}:{event.author.user_id}"

        decision = self.authorizer.authorize(
            event.source.platform, event.author.user_id
        )
        if not decision.allowed:
            if decision.policy is UnauthorizedPolicy.PAIR:
                return HandleResult(HandleOutcome.PAIRING, session, self._pairing_text())
            return HandleResult(HandleOutcome.IGNORED, session)

        control = event.control
        admit = self.guard.admit(session, control=control is not None)

        if control is not None:
            text = self._handle_control(session, control)
            return HandleResult(HandleOutcome.CONTROL, session, text)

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
        plan = self._plan_for(user_key)
        ctx = TurnContext(
            session_key=session, user_key=user_key, turn_id=turn_id, text=event.text
        )

        # Резерв, агент и пометка активного хода — под одним try/finally:
        # любая ошибка после резерва возвращает квоту, а не «съедает» её.
        self._ensure_agent(session)
        self.guard.start(session, turn_id)
        reserved = False
        quota = None
        turn_note: Optional[str] = None
        notes: list[str] = []
        heartbeat: Optional[asyncio.Task] = None
        keepalive: Optional[asyncio.Task] = None
        try:
            quota = self.guard.reserve_quota(
                user_key,
                turn_id,
                plan=plan,
                cost_estimate=self.quota_cost_estimate,
            )
            if quota is not None and not getattr(quota, "allowed", True):
                return HandleResult(HandleOutcome.LIMIT, session, quota.deny_text)
            reserved = quota is not None
            # Долгий ход продлевает резерв: иначе реапер вернёт его, пока
            # модель ещё работает, и ход станет бесплатным.
            heartbeat = self._start_heartbeat(turn_id) if reserved else None
            keepalive = self._start_keepalive(ctx)

            verdict = self._before_turn(ctx)
            if verdict is not None and not verdict.allowed:
                if reserved:
                    self.guard.release_quota(turn_id)
                    reserved = False
                return HandleResult(
                    HandleOutcome.LIMIT, session, verdict.text or TURN_DENIED_TEXT
                )
            if verdict is not None and verdict.notes:
                notes.extend(str(note) for note in verdict.notes if note)

            raw = await self._run(session, event.text, user_key)
            facts = _turn_facts(raw)
            if facts.failed:
                # Таймаут/сбой провайдера — ход не состоялся, резерв возвращаем.
                if reserved:
                    self.guard.release_quota(turn_id)
                return HandleResult(
                    HandleOutcome.FAILED,
                    session,
                    prepare_response(facts.text, max_length=self.max_response_length),
                )
            if reserved:
                actual_cost = self._turn_cost(facts.tokens_in, facts.tokens_out)
                turn_note = self._commit_quota(turn_id, actual_cost, user_key)
            after_note = self._after_turn(ctx, facts.tokens_in, facts.tokens_out)
            if after_note:
                notes.append(after_note)
        except BaseException:
            if reserved:
                self.guard.release_quota(turn_id)
            self._abort_turn(ctx)
            raise
        finally:
            await self._stop_heartbeat(heartbeat)
            await self._stop_heartbeat(keepalive)
            self.guard.finish(session, turn_id)

        prepared = prepare_response(facts.text, max_length=self.max_response_length)
        if self.response_cache is not None:
            self.response_cache.put(event.text, prepared, user_key=user_key)
        warnings = getattr(quota, "warnings", None) if quota is not None else None
        if warnings:
            prepared = f"{prepared}\n\n{warnings[0]}"
        if notes:
            prepared = f"{prepared}\n\n" + "\n\n".join(notes)
        return HandleResult(
            HandleOutcome.RESPONDED, session, prepared, turn_note=turn_note
        )

    # --- учёт квоты и heartbeat -------------------------------------------

    def _turn_cost(self, tokens_in: int, tokens_out: int) -> float:
        """Себестоимость хода по тарифам; при отсутствии — значения политики."""
        pricing = self.pricing
        if pricing is None:
            from prokop.quota.policy import PriceTable

            pricing = self.pricing = PriceTable()
        return pricing.cost(tokens_in, tokens_out)

    def _commit_quota(
        self, turn_id: str, cost: float, user_key: str
    ) -> Optional[str]:
        """Зафиксировать резерв; вернуть текст ошибки, если факт не учтён."""
        result = self.guard.commit_quota_detailed(turn_id, cost=cost)
        ok = bool(getattr(result, "ok", False))
        note = str(getattr(result, "note", "") or "")
        if ok:
            if note:
                log.warning("Ход %s: %s", turn_id, note)
            return None
        message = "Квота не учтена: " + (note or "фиксация резерва не удалась")
        log.error("Ход %s (%s): %s", turn_id, user_key, message)
        self._record_quota_loss(turn_id, user_key, cost, message)
        return message

    def _record_quota_loss(
        self, turn_id: str, user_key: str, cost: float, message: str
    ) -> None:
        """Отметить потерю учёта в журнале безопасности (метрика-счётчик)."""
        try:
            audit = self._audit
            if audit is None:
                from prokop.security.audit import get_audit

                audit = get_audit()
                self._audit = audit
            audit.record_action(
                "quota.commit_failed",
                actor=user_key,
                subject=turn_id,
                details={"cost": float(cost), "reason": message},
            )
        except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
            log.warning("Потеря квоты не записана в аудит: %s", exc)

    def _start_heartbeat(self, turn_id: str) -> Optional[asyncio.Task]:
        """Запустить продление резерва на время хода (если включено)."""
        if self.quota_heartbeat_seconds <= 0 or self.guard.quota is None:
            return None
        return asyncio.create_task(self._keep_reserve(turn_id))

    async def _keep_reserve(self, turn_id: str) -> None:
        """Продлевать живой резерв, пока ход идёт: ``touch`` раз в период."""
        while True:
            await asyncio.sleep(self.quota_heartbeat_seconds)
            try:
                self.guard.touch_quota(turn_id)
            except Exception as exc:  # noqa: BLE001 — не роняем ход из-за heartbeat
                log.warning("Резерв %s не продлён: %s", turn_id, exc)

    @staticmethod
    async def _stop_heartbeat(task: Optional[asyncio.Task]) -> None:
        """Остановить heartbeat хода, не оставляя висящей задачи."""
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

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
        """Сообщить хукам, что ход прерван исключением."""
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

    # --- вызов хода ---------------------------------------------------------

    def _run(
        self, session: str, text: str, user_key: str
    ) -> Awaitable[Any]:
        """Вызвать колбэк хода; бюджет по плану — если колбэк его принимает."""
        budgets = self._budgets_for(user_key)
        if budgets is not None and self._turn_accepts_budgets:
            return self.run_turn(session, text, budgets=budgets)
        return self.run_turn(session, text)

    def _budgets_for(self, user_key: str) -> Optional[Budgets]:
        """Бюджет хода: фабрика шва, иначе потолок запроса из лимитов плана."""
        if self.budget_factory is not None:
            try:
                return self.budget_factory(user_key)
            except Exception as exc:  # noqa: BLE001 — сбой фабрики не открывает ход
                log.warning("Фабрика бюджетов упала для %s: %s", user_key, exc)
                return None
        if self.policy is None:
            return None
        plan = self._plan_for(user_key) or "free"
        limits = self.policy.plan(plan)
        if limits.cost_per_request <= 0:
            return None
        return Budgets(cost_budget=float(limits.cost_per_request))

    def _plan_for(self, user_key: str) -> Optional[str]:
        """План пользователя через резолвер; ``None`` — оставить решать guard."""
        if self.plan_resolver is None:
            return None
        try:
            resolved = self.plan_resolver(user_key)
        except Exception as exc:  # noqa: BLE001 — сбой резолвера не открывает Pro
            log.warning("Резолвер плана упал для %s: %s; решает guard", user_key, exc)
            return None
        if isinstance(resolved, str):
            return resolved
        plan = getattr(resolved, "plan", None)
        return str(plan) if plan else None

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
            self.cache.evict(session)
            return "Начат новый разговор."
        if command == CONTROL_RESET:
            self.cache.evict(session)
            return "Разговор сброшен."
        return "Команда обработана."
