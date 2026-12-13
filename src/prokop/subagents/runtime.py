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
import time
from typing import Any, Callable, Optional

from prokop.config import Config
from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import build_child_transport, run_child
from prokop.subagents.engine import DelegationEngine
from prokop.subagents.model import ChildSpec, SubagentResult
from prokop.subagents.tool import bind_engine, reset_engine
from prokop.subagents.tree import DelegationTree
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
)


class CountingTransport(ModelTransport):
    """Обёртка транспорта ребёнка: считает токены для ``usage.subagents``."""

    def __init__(self, inner: ModelTransport) -> None:
        super().__init__(inner.profile)
        self._inner = inner
        self.tokens_in = 0
        self.tokens_out = 0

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
    ) -> None:
        self.config = config
        self.profile = profile
        self.api_key = api_key
        self.parent_model = parent_model
        self.cost_per_1k_in = max(0.0, float(cost_per_1k_in))
        self.cost_per_1k_out = max(0.0, float(cost_per_1k_out))
        self.clock = clock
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
        self._tasks: set[asyncio.Task] = set()
        self._spawned = 0
        self._api_calls = 0
        self._tokens_in = 0
        self._tokens_out = 0
        self._cost = 0.0
        self._wall_s = 0.0
        self._max_depth = 0
        self._statuses: dict[str, int] = {}

    # --- окружение хода -------------------------------------------------------

    @property
    def subagents(self) -> Any:
        """Секция конфигурации ``subagents`` этой сессии."""
        return self.config.subagents

    def set_parent_context(
        self,
        schemas: Optional[list[dict[str, Any]]] = None,
        registry: Optional[ToolRegistry] = None,
    ) -> None:
        """Запомнить видимые родителю схемы и реестр для тулсетов детей."""
        if schemas is not None:
            self._parent_tools = list(schemas)
        self._parent_registry = registry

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

    async def _spawn(self, spec: ChildSpec) -> SubagentResult:
        """Исполнить ребёнка с изолированным движком и счётом токенов."""
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        started = self.clock()
        transport = CountingTransport(
            self._transport_factory(self.profile, api_key=self.api_key)
        )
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
                profile=self.profile,
                api_key=self.api_key,
                parent_model=self.parent_model,
                transport=transport,
                parent_tools=self._parent_tools,
                tool_registry=self._parent_registry,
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
        """Учесть завершённого ребёнка в счётчиках сессии."""
        self._spawned += 1
        self._api_calls += max(0, int(getattr(result, "api_calls", 0) or 0))
        self._tokens_in += transport.tokens_in
        self._tokens_out += transport.tokens_out
        self._cost += (
            transport.tokens_in * self.cost_per_1k_in / 1000.0
            + transport.tokens_out * self.cost_per_1k_out / 1000.0
        )
        self._wall_s += max(0.0, float(wall_s))
        self._max_depth = max(self._max_depth, int(spec.depth))
        status = str(getattr(result, "status", "") or "")
        if status:
            self._statuses[status] = self._statuses.get(status, 0) + 1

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
        """Снимок ``usage.subagents`` для ``Result.data`` и логов."""
        return {
            "spawned": self._spawned,
            "api_calls": self._api_calls,
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
            "cost": self._cost,
            "wall_s": self._wall_s,
            "max_depth_reached": self._max_depth,
            "statuses": dict(self._statuses),
        }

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
        self._tasks.clear()
