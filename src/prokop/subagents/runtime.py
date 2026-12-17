"""Сессионный runtime делегирования: движок, дерево, счётчики и очередь.

Один ``SessionRuntime`` живёт всю сессию: движок, дерево-бюджет и очередь
завершений не пересоздаются на ход, поэтому ребёнок, порождённый в одном ходе,
доставляется в следующем (или отдельным ходом-доставкой). Runtime же собирает
``usage.subagents``: сколько детей порождено, сколько стоили их вызовы, какая
достигнута глубина и какие статусы получены.

Транспорт ребёнка оборачивается в счётчик токенов; ошибки счётчика не влияют на
результат ребёнка. Задачи детей отслеживаются, чтобы ``aclose`` не оставлял
осиротевших задач (отмена → ``STOPPED``).
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Callable, Optional

from prokop.config import Config
from prokop.providers.config import ProvidersConfig, providers_config_from_dict
from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import (
    build_child_transport,
    effective_verify_mode,
    run_child,
)
from prokop.subagents.engine import DelegationEngine
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.tool import bind_engine, reset_engine
from prokop.subagents.tree import DelegationTree
from prokop.subagents.verify import (
    VERIFY_OFF,
    VERIFY_PURPOSE,
    VERIFY_SELF,
    normalize_verify_mode,
)
from prokop.tools.registry import ToolRegistry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

#: Ключи снимка ``usage.subagents`` (порядок важен для отчёта).
USAGE_KEYS = (
    "spawned",
    "api_calls",
    "tokens_in",
    "tokens_out",
    "cost",
    "wall_s",
    "max_depth_reached",
    "statuses",
    "delivered",
    "lost",
)


class CountingTransport(ModelTransport):
    """Обёртка транспорта ребёнка: считает токены для ``usage.subagents``."""

    def __init__(self, inner: ModelTransport) -> None:
        super().__init__(inner.profile)
        self._inner = inner
        self.tokens_in = 0
        self.tokens_out = 0

    @property
    def handles_retries(self) -> bool:
        """Прозрачно пробрасываем признак владельца ретраев цикла."""
        return bool(getattr(self._inner, "handles_retries", False))

    @property
    def retries(self) -> int:
        return int(getattr(self._inner, "retries", 0) or 0)

    @property
    def provider_switches(self) -> int:
        return int(getattr(self._inner, "provider_switches", 0) or 0)

    def usage_snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {}
        getter = getattr(self._inner, "usage_snapshot", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                value = None
            if isinstance(value, dict):
                snapshot.update(value)
        snapshot.setdefault("retries", self.retries)
        snapshot.setdefault("provider_switches", self.provider_switches)
        return snapshot

    def begin_turn(self) -> None:
        """Прозрачно начать новый ход вложенного устойчивого транспорта."""
        begin = getattr(self._inner, "begin_turn", None)
        if callable(begin):
            begin()

    async def call(self, config: TransportConfig) -> ModelResponse:
        response = await self._inner.call(config)
        self.tokens_in += max(0, int(getattr(response, "tokens_in", 0) or 0))
        self.tokens_out += max(0, int(getattr(response, "tokens_out", 0) or 0))
        return response

    async def health_check(self) -> bool:
        return await self._inner.health_check()

    async def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if close is not None:
            await close()


class SessionRuntime:
    """Живой контур делегирования одной сессии."""

    def __init__(
        self,
        config: Config,
        *,
        profile: ProviderProfile,
        api_key: str = "",
        parent_model: Optional[str] = None,
        cost_per_1k_in: float = 0.0,
        cost_per_1k_out: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        transport_factory: Optional[Callable[..., ModelTransport]] = None,
        tree: Optional[DelegationTree] = None,
        routing: Optional[Any] = None,
        providers_config: Optional[Any] = None,
        trace_writer: Optional[Any] = None,
        trace_factory: Optional[Any] = None,
        hooks: Optional[Any] = None,
        hook_dispatcher: Optional[Any] = None,
        parent_turn_id: Optional[str] = None,
        health: Optional[Any] = None,
        health_path: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.profile = profile
        self.api_key = api_key
        self.parent_model = parent_model
        #: Секция устойчивости для дочернего транспорта (по умолчанию — пустая).
        if providers_config is None:
            try:
                providers_config = providers_config_from_dict(
                    getattr(config, "providers", None)
                )
            except Exception:  # noqa: BLE001 — некорректная секция: дефолты
                providers_config = ProvidersConfig()
        elif not isinstance(providers_config, ProvidersConfig):
            if isinstance(providers_config, dict):
                providers_config = providers_config_from_dict(providers_config)
            elif hasattr(providers_config, "providers"):
                providers_config = providers_config_from_dict(
                    getattr(providers_config, "providers")
                )
        self.providers_config = providers_config
        #: Трасса/hooks подагента (если переданы; иначе событий нет).
        self.trace_writer = trace_writer
        self.trace_factory = trace_factory
        self.hooks = hooks or hook_dispatcher
        self.parent_turn_id = parent_turn_id
        #: Общее здоровье провайдеров/путь health-файла для дочерних транспортов.
        self.health = health
        self.health_path = health_path
        self.cost_per_1k_in = max(0.0, float(cost_per_1k_in))
        self.cost_per_1k_out = max(0.0, float(cost_per_1k_out))
        self.clock = clock
        #: Сессия модельного роутера (``None`` — поведение 0.10.0: модель
        #: ребёнка — явная или родительская).
        self.routing = routing
        self._transport_factory = transport_factory or build_child_transport
        self.tree = tree if tree is not None else DelegationTree.from_config(
            config.subagents, clock=clock
        )
        self.engine = DelegationEngine(
            spawn_child=self._spawn,
            config=config.subagents,
            tree=self.tree,
            clock=clock,
        )
        self._parent_tools: list[dict[str, Any]] = []
        self._parent_registry: Optional[ToolRegistry] = None
        self._parent_memory: Optional[Any] = None
        self._tasks: set[asyncio.Task] = set()
        self._spawned = 0
        self._api_calls = 0
        self._tokens_in = 0
        self._tokens_out = 0
        self._cost = 0.0
        self._wall_s = 0.0
        self._max_depth = 0
        self._statuses: dict[str, int] = {}
        self._delivered = 0
        self._lost = 0
        #: Отдельный учёт верификаторов: они не входят в ``spawned``/``statuses``.
        self._verify_spawned = 0
        self._verify_api_calls = 0
        self._verify_tokens_in = 0
        self._verify_tokens_out = 0
        self._verify_cost = 0.0
        self._verify_ok = 0
        self._verify_rejected = 0

    # --- окружение хода -------------------------------------------------------

    @property
    def subagents(self) -> Any:
        """Секция конфигурации ``subagents`` этой сессии."""
        return self.config.subagents

    @property
    def parent_tools(self) -> list[dict[str, Any]]:
        """Видимые родителю схемы инструментов (снимок)."""
        return list(self._parent_tools)

    @property
    def parent_registry(self) -> Optional[ToolRegistry]:
        """Реестр инструментов родителя, доступный детям."""
        return self._parent_registry

    def set_parent_context(
        self,
        schemas: Optional[list[dict[str, Any]]] = None,
        registry: Optional[ToolRegistry] = None,
        memory: Optional[Any] = None,
    ) -> None:
        """Запомнить видимые родителю схемы, реестр и память для детей."""
        if schemas is not None:
            self._parent_tools = list(schemas)
        self._parent_registry = registry
        self._parent_memory = memory

    def update_credentials(
        self,
        *,
        profile: Optional[ProviderProfile] = None,
        api_key: Optional[str] = None,
        parent_model: Optional[str] = None,
    ) -> None:
        """Обновить модель/ключ (переключение модели в TUI без сброса дерева)."""
        if profile is not None:
            self.profile = profile
        if api_key is not None:
            self.api_key = api_key
        if parent_model is not None:
            self.parent_model = parent_model

    # --- порождение ребёнка ---------------------------------------------------

    def _build_transport(
        self, profile: ProviderProfile, api_key: str, model: Optional[str]
    ) -> ModelTransport:
        """Собрать транспорт ребёнка; дефолт — устойчивый (T12), кастом — как есть."""
        factory = self._transport_factory
        if factory is build_child_transport:
            return factory(
                profile,
                api_key=api_key,
                providers_config=self.providers_config,
                model=model,
                health=self.health,
                health_path=self.health_path,
            )
        try:
            params = inspect.signature(factory).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {"api_key": api_key}
        if "providers_config" in params:
            kwargs["providers_config"] = self.providers_config
        if "model" in params:
            kwargs["model"] = model
        if "health" in params:
            kwargs["health"] = self.health
        if "health_path" in params:
            kwargs["health_path"] = self.health_path
        try:
            return factory(profile, **kwargs)
        except TypeError:
            return factory(profile, api_key=api_key)

    async def _spawn(self, spec: ChildSpec) -> SubagentResult:
        """Исполнить ребёнка с изолированным движком и счётом токенов."""
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        started = self.clock()
        child_profile = self.profile
        child_model = self.parent_model
        explicit_model = spec.effective_model()
        if self.routing is not None and explicit_model is None:
            # Модельный роутер: ребёнок без явной модели идёт по маршруту
            # ``subagent``; провайдер решения — для транспорта и хвоста промпта.
            from prokop.routing.classifier import TaskRequest
            from prokop.routing.router import RoutingError

            decision = self.routing.decide(
                TaskRequest(
                    text=spec.goal or "",
                    has_tools=bool(
                        self._parent_tools and getattr(spec, "allow_tools", True)
                    ),
                    is_subagent=True,
                )
            )
            getter = getattr(getattr(self.routing, "registry", None), "get", None)
            resolved = getter(decision.provider) if getter is not None else None
            if resolved is None:
                raise RoutingError(
                    f"провайдер {decision.provider!r} модели {decision.model!r} "
                    "не найден в реестре"
                )
            child_profile = resolved
            child_model = decision.model
            inner_transport: Any = self.routing.build_transport(decision)
        else:
            inner_transport = self._build_transport(
                self.profile, self.api_key, child_model
            )
        transport = CountingTransport(inner_transport)
        child_engine: Optional[DelegationEngine] = None
        if spec.profile.delegation and spec.config.orchestration_enabled:
            child_engine = DelegationEngine(
                spawn_child=self._spawn,
                config=spec.config,
                depth=spec.depth,
                tree=self.tree,
                clock=self.clock,
            )
        token = bind_engine(child_engine)
        try:
            result = await run_child(
                spec,
                profile=child_profile,
                api_key=self.api_key,
                parent_model=child_model,
                transport=transport,
                parent_tools=self._parent_tools,
                tool_registry=self._parent_registry,
                parent_memory=self._parent_memory,
                iteration_budget=getattr(spec, "iteration_budget", None),
                cost_per_1k_in=self.cost_per_1k_in,
                cost_per_1k_out=self.cost_per_1k_out,
                providers_config=self.providers_config,
                trace_writer=self.trace_writer,
                trace_factory=self.trace_factory,
                hooks=self.hooks,
                parent_turn_id=self.parent_turn_id,
                depth=spec.depth,
                reasoning_effort=getattr(
                    getattr(self.config, "model", None), "reasoning_effort", None
                ),
            )
        finally:
            reset_engine(token)
            if task is not None:
                self._tasks.discard(task)
            try:
                await transport.close()
            except Exception:  # noqa: BLE001 — закрытие не влияет на сводку
                pass
        self._record(spec, result, transport, self.clock() - started)
        return result

    def _record(
        self,
        spec: ChildSpec,
        result: SubagentResult,
        transport: CountingTransport,
        wall_s: float,
    ) -> None:
        """Учесть завершённого ребёнка в счётчиках сессии и бюджете дерева."""
        if getattr(spec, "purpose", "work") == VERIFY_PURPOSE:
            # Проверяющий — отдельная статья расхода: в ``spawned``/``statuses``
            # он не попадает и глубину дерева не поднимает.
            self._record_verify(spec, result, transport)
            return
        self._spawned += 1
        api_calls = max(0, int(getattr(result, "api_calls", 0) or 0))
        self._api_calls += api_calls
        self._tokens_in += transport.tokens_in
        self._tokens_out += transport.tokens_out
        cost = (
            transport.tokens_in * self.cost_per_1k_in / 1000.0
            + transport.tokens_out * self.cost_per_1k_out / 1000.0
        )
        self._cost += cost
        self._wall_s += max(0.0, float(wall_s))
        self._max_depth = max(self._max_depth, int(spec.depth))
        # Бюджет дерева: стоимость списывается всегда; итерации — через
        # привязанный движком TreeBoundBudget, а на старом пути (пакет/легаси)
        # отдельным счётчиком, чтобы дерево не осталось без учёта.
        self.tree.charge(cost)
        if getattr(spec, "iteration_budget", None) is None:
            self.tree.consume(iterations=api_calls)
        # Самопроверка тратит бюджет уже после того, как результат ребёнка
        # сложился: исчерпание дерева из-за неё не превращает успешного
        # ребёнка в ``truncated``.
        self_check = effective_verify_mode(spec) == VERIFY_SELF
        if (
            not self_check
            and self.tree.exhausted
            and result.status == SubagentStatus.DONE.value
        ):
            result.status = SubagentStatus.TRUNCATED.value
        status = str(getattr(result, "status", "") or "")
        if status:
            self._statuses[status] = self._statuses.get(status, 0) + 1
        if result.verified is True:
            self._verify_ok += 1
        elif result.verified is False:
            self._verify_rejected += 1

    def _record_verify(
        self,
        spec: ChildSpec,
        result: SubagentResult,
        transport: CountingTransport,
    ) -> None:
        """Учесть проверяющего отдельно от рабочих детей (без ``statuses``)."""
        self._verify_spawned += 1
        api_calls = max(0, int(getattr(result, "api_calls", 0) or 0))
        self._verify_api_calls += api_calls
        self._verify_tokens_in += transport.tokens_in
        self._verify_tokens_out += transport.tokens_out
        cost = (
            transport.tokens_in * self.cost_per_1k_in / 1000.0
            + transport.tokens_out * self.cost_per_1k_out / 1000.0
        )
        self._verify_cost += cost
        self.tree.charge(cost)
        if getattr(spec, "iteration_budget", None) is None:
            self.tree.consume(iterations=api_calls)

    # --- очередь завершений ----------------------------------------------------

    def pending(self) -> int:
        """Сколько сводок ждёт доставки."""
        return self.engine.completions.qsize()

    def drain_nowait(self) -> list[SubagentResult]:
        """Забрать все готовые сводки без ожидания."""
        return self.engine.completions.drain_nowait()

    def requeue(self, results: list[SubagentResult]) -> None:
        """Вернуть необработанные сводки в очередь (сохраняя порядок)."""
        for result in results:
            self.engine.completions.put_nowait(result)

    def note_delivered(self, count: int = 1) -> None:
        """Учесть доставленные ходы-сводки (для ``usage.subagents``)."""
        self._delivered += max(0, int(count))

    def note_lost(self, count: int = 1) -> None:
        """Учесть готовые, но недоставленные сводки (не терять молча)."""
        self._lost += max(0, int(count))

    def active_children(self) -> int:
        """Сколько детей ещё исполняется (по реестру движка)."""
        return len(self.engine.list())

    async def wait_completion(
        self, timeout: Optional[float] = None
    ) -> Optional[SubagentResult]:
        """Дождаться сводки не дольше ``timeout`` (``None`` — до готовности)."""
        try:
            return await asyncio.wait_for(
                self.engine.completions.next_completion(), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            return None

    async def wait_children(self) -> None:
        """Дождаться завершения всех живых детей (без забора очереди).

        Движок кладёт результат в очередь отдельной задачей доставки, поэтому
        после ожидания детей уступаем событийный цикл: к моменту возврата
        готовые сводки уже в очереди (``pending``).
        """
        tasks = [task for task in self._tasks if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for _ in range(2):
            await asyncio.sleep(0)

    # --- отчёт и завершение ----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Снимок ``usage.subagents`` для ``Result.data`` и логов.

        При включённой верификации добавляется ключ ``verify`` с отдельным
        расходом проверяющих; при ``off`` словарь — ровно ``USAGE_KEYS``
        (поведение 0.7.0).
        """
        data: dict[str, Any] = {
            "spawned": self._spawned,
            "api_calls": self._api_calls,
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
            "cost": self._cost,
            "wall_s": self._wall_s,
            "max_depth_reached": self._max_depth,
            "statuses": dict(self._statuses),
            "delivered": self._delivered,
            "lost": self._lost,
        }
        mode = normalize_verify_mode(
            getattr(self.config.subagents, "verify", VERIFY_OFF)
        )
        if mode != VERIFY_OFF:
            stats = self.engine.verify_stats()
            data["verify"] = {
                "mode": mode,
                "spawned": self._verify_spawned,
                "api_calls": self._verify_api_calls,
                "tokens_in": self._verify_tokens_in,
                "tokens_out": self._verify_tokens_out,
                "cost": self._verify_cost,
                "ok": int(stats.get("ok", 0)) + self._verify_ok,
                "rejected": int(stats.get("rejected", 0)) + self._verify_rejected,
                "skipped": int(stats.get("skipped", 0)),
                "skipped_reasons": dict(stats.get("skipped_reasons", {})),
            }
        return data

    async def aclose(self) -> None:
        """Отменить живых детей и дождаться завершения (без орфанов)."""
        for record in self.engine.list():
            self.engine.stop(record.get("id"))
        tracked = {*self._tasks, *getattr(self.engine, "_tasks", {}).values()}
        live = [task for task in tracked if not task.done()]
        for task in live:
            task.cancel()
        if live:
            await asyncio.gather(*live, return_exceptions=True)
        # Задачи доставки движка завершаются сразу после ребёнка: даём циклу
        # разложить сводки в очередь и снять задачи.
        for _ in range(2):
            await asyncio.sleep(0)
        # Готовые, но недоставленные сводки не теряются молча: считаем их в
        # ``usage.subagents.lost``.
        leftover = self.engine.completions.drain_nowait()
        if leftover:
            self.note_lost(len(leftover))
        self._tasks.clear()
