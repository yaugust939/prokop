"""Маршрутизируемый транспорт: fallback по классам ошибок и учёт расхода.

``RoutedTransport`` оборачивает цепочку кандидатов решения роутера. В одном
вызове модели ошибка классифицируется :func:`prokop.loop.errors.classify_error`;
если вид ошибки входит в ``router.fallback_on``, вызов переходит к следующему
кандидату цепочки с записью ``{from, to, error_kind}``. Отказавший кандидат
липко исключается до конца хода (индекс не сбрасывается). Ошибки, которых нет
в ``fallback_on`` (включая ``local``), пробрасываются как раньше; внешний
``retry_transient`` в ходе не меняется.

Перед каждым вызовом проверяется бюджет: ``refuse`` даёт
:class:`BudgetExhaustedError` без обращения к транспорту (0 вызовов),
``downgrade`` переключает на самую дешёвую допустимую модель маршрута (модель
без цены не кандидат), а если дешевле нет — отказывает. Стоимость известной
цены списывается после успешного ответа; неизвестная цена не списывается и
даёт ``cost=None``. Транспорт не трогает системный промпт и его состояние.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Callable, Optional

from prokop.loop.errors import classify_error
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.budget import BudgetExhaustedError, CostBudget
from prokop.routing.config import ModelSpecConfig, RouterConfig
from prokop.routing.pricing import Price, price_of
from prokop.routing.router import (
    ModelDecision,
    ModelRef,
    RoutingError,
    RoutingSession,
    resolve_api_key,
)
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.transport.http_transport import ChatCompletionsTransport


def _cost_view(
    priced_success: int, unpriced_success: int, cost_sum: float, calls: int
) -> tuple[Optional[float], bool]:
    """Стоимость и признак известности для снимка ``usage``.

    Нет успешных вызовов (только ошибки) или цена неизвестна — ``None`` /
    ``False``, а не ``0.0``/``True``: ноль означал бы подтверждённую
    бесплатность.
    """
    if calls == 0:
        return 0.0, True
    if priced_success + unpriced_success == 0:
        return None, False
    if priced_success == 0 and unpriced_success > 0:
        return None, False
    return cost_sum, unpriced_success == 0


class RoutedTransport(ModelTransport):
    """Транспорт с fallback-цепочкой, ценой вызова и снимком ``usage``."""

    def __init__(
        self,
        decision: ModelDecision,
        *,
        session: Optional[RoutingSession] = None,
        config: Optional[RouterConfig] = None,
        registry: Optional[ProviderRegistry] = None,
        budget: Optional[CostBudget] = None,
        env: Optional[Mapping[str, str]] = None,
        api_key_env: Optional[str] = None,
        transport_factory: Optional[Callable[..., Any]] = None,
        transport_timeout: Optional[float] = None,
    ) -> None:
        if session is not None:
            config = config if config is not None else session.config
            registry = registry if registry is not None else session.registry
            budget = budget if budget is not None else session.budget
            env = env if env is not None else session.env
            api_key_env = (
                api_key_env if api_key_env is not None else session.api_key_env
            )
            transport_factory = transport_factory or session.transport_factory
            if transport_timeout is None:
                transport_timeout = session.transport_timeout
        if config is None or registry is None:
            raise ValueError(
                "RoutedTransport требует session или config + registry"
            )
        if transport_factory is None:
            transport_factory = ChatCompletionsTransport

        self.decision = decision
        self.config = config
        self.registry = registry
        self.budget = budget
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.api_key_env = api_key_env
        self._transport_factory = transport_factory
        #: Таймаут вызова модели — как у штатного пути хода (180 с).
        self.transport_timeout = (
            180.0 if transport_timeout is None else float(transport_timeout)
        )
        #: Остаток настенного бюджета, переданный циклом на время вызова.
        self._max_wait_s: Optional[float] = None

        self._candidates: tuple[ModelRef, ...] = decision.refs()
        if not self._candidates:
            raise RoutingError("решение роутера не содержит кандидатов")
        self._index = 0
        self.profile = self._profile_for(self._candidates[0])
        super().__init__(self.profile)

        # Кеш транспортов по имени провайдера (ленивая сборка).
        self._transports: dict[str, Any] = {}
        self._factory_calls = 0
        self._handles_retries_override: Optional[bool] = None
        #: Одноразовый даунгрейд-вызов при исчерпанном бюджете.
        self._downgrade_used = False
        self._budget_downgrade_active = False
        self._downgrade_cap_total: Optional[float] = None

        # Счётчики usage.
        self._tokens_in = 0
        self._tokens_out = 0
        self._calls = 0
        self._cost_sum = 0.0
        self._priced_success = 0
        self._unpriced_success = 0
        self._models: dict[str, dict[str, Any]] = {}
        self._fallbacks: list[dict[str, str]] = []

    # --- служебное ---------------------------------------------------------

    @property
    def handles_retries(self) -> bool:
        """Владеет ли роутер ретраями кандидатов (фабрика пометила их resilient).

        Когда кандидаты собраны через устойчивую фабрику (``ResilientTransport``
        с ``max_attempts``), цикл хода не должен оборачивать вызов в старую
        тройку повторов: иначе попытки перемножаются. Источники признака:
        явный override, атрибут фабрики (или её связанного объекта), уже
        собранные транспорты-кандидаты.
        """
        if self._handles_retries_override is not None:
            return bool(self._handles_retries_override)
        marker = getattr(self._transport_factory, "handles_retries", None)
        if marker is not None:
            return bool(marker)
        owner = getattr(self._transport_factory, "__self__", None)
        if owner is not None:
            owner_marker = getattr(owner, "handles_retries", None)
            if owner_marker is not None:
                return bool(owner_marker)
        for transport in self._transports.values():
            if bool(getattr(transport, "handles_retries", False)):
                return True
        return False

    @handles_retries.setter
    def handles_retries(self, value: Any) -> None:
        self._handles_retries_override = bool(value)

    def begin_turn(self) -> None:
        """Начать новый ход: снова первый кандидат и сброс вложенных кандидатов."""
        self._index = 0
        self._refresh_profile()
        for transport in self._transports.values():
            begin = getattr(transport, "begin_turn", None)
            if callable(begin):
                try:
                    begin()
                except Exception:  # noqa: BLE001 — сброс кандидата не отменяет ход
                    pass

    def _apply_wait_cap(self, transport: Any) -> list[tuple[Any, str, Any]]:
        """Передать остаток бюджета настенных часов вложенному транспорту."""
        cap = self._max_wait_s
        if (
            cap is None
            or isinstance(cap, bool)
            or not isinstance(cap, (int, float))
            or cap < 0
        ):
            return []
        restore: list[tuple[Any, str, Any]] = []
        for attr in ("_max_wait_s", "max_wait_s"):
            if not hasattr(transport, attr):
                continue
            try:
                old = getattr(transport, attr)
            except Exception:  # noqa: BLE001
                continue
            if old is not None and (
                isinstance(old, bool) or not isinstance(old, (int, float))
            ):
                continue
            new = float(cap) if old is None else min(float(old), float(cap))
            if old is not None and float(old) == new:
                continue
            try:
                setattr(transport, attr, new)
                restore.append((transport, attr, old))
            except Exception:  # noqa: BLE001 — атрибут только для чтения
                pass
        return restore

    @staticmethod
    def _restore_wait_cap(restore: list[tuple[Any, str, Any]]) -> None:
        for transport, attr, old in restore:
            try:
                setattr(transport, attr, old)
            except Exception:  # noqa: BLE001
                pass

    def _profile_for(self, ref: ModelRef) -> ProviderProfile:
        getter = getattr(self.registry, "get", None)
        profile = getter(ref.provider) if getter is not None else None
        if profile is None:
            raise RoutingError(
                f"провайдер {ref.provider!r} модели {ref.model!r} не найден в реестре"
            )
        return profile

    def _spec_for(self, ref: ModelRef) -> Optional[ModelSpecConfig]:
        return self.config.models.get(ref.model)

    def _refresh_profile(self) -> None:
        self.profile = self._profile_for(self._candidates[self._index])

    def _entry(self, ref: ModelRef) -> dict[str, Any]:
        entry = self._models.get(ref.model)
        if entry is None:
            entry = {
                "provider": ref.provider,
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "_cost_sum": 0.0,
                "_priced_success": 0,
                "_unpriced_success": 0,
            }
            self._models[ref.model] = entry
        return entry

    def _get_transport(self, ref: ModelRef, profile: ProviderProfile) -> Any:
        cached = self._transports.get(profile.name)
        if cached is not None:
            return cached
        api_key = resolve_api_key(profile, self.env, self.api_key_env)
        transport = self._transport_factory(
            profile, api_key=api_key, timeout=self.transport_timeout
        )
        self._transports[profile.name] = transport
        self._factory_calls += 1
        return transport

    # --- бюджет перед вызовом ---------------------------------------------

    def _total_price(self, ref: ModelRef) -> Optional[float]:
        spec = self._spec_for(ref)
        price = price_of(spec) if spec is not None else None
        if price is None:
            return None
        return float(price.input_per_1k) + float(price.output_per_1k)

    def _enforce_budget(self) -> None:
        """Проверить бюджет до вызова; ``refuse``/``downgrade`` по политике.

        При ``downgrade`` разрешается **один** вызов на самой дешёвой модели
        маршрута: либо транспорт сам переключается на неё (within-turn), либо
        решение роутера уже даунгрейднуто (``decision.budget_downgraded``).
        Повторный вызов при том же исчерпании — отказ; дороже cheapest под
        даунгрейдом не вызывается.
        """
        budget = self.budget
        if budget is None:
            return
        if budget.exceeded() is None:
            return
        if budget.on_exhausted != "downgrade":
            budget.check()  # raises BudgetExhaustedError (refuse)
        if self._downgrade_used or budget.downgrade_used:
            budget.check()  # разрешённый даунгрейд-вызов уже был — отказ
        # downgrade: самая дешёвая по (input+output, имя) среди оставшихся.
        eligible: list[tuple[float, str, int]] = []
        for idx in range(self._index, len(self._candidates)):
            total = self._total_price(self._candidates[idx])
            if total is None:
                continue
            eligible.append((total, self._candidates[idx].model, idx))
        if not eligible:
            budget.check()  # нет моделей с ценой — отказ
        cheapest_total, _, cheapest_idx = min(eligible)
        current_total = self._total_price(self._candidates[self._index])
        already_cheapest = (
            current_total is not None and current_total <= cheapest_total
        )
        if already_cheapest:
            if not self.decision.budget_downgraded:
                budget.check()  # дешевле нет / уже самая дешёвая — отказ
            self._downgrade_used = True
            self._budget_downgrade_active = True
            self._downgrade_cap_total = cheapest_total
            budget.mark_downgrade_used()
            return
        self._index = cheapest_idx
        self._refresh_profile()
        self._downgrade_used = True
        self._budget_downgrade_active = True
        self._downgrade_cap_total = cheapest_total
        budget.mark_downgrade_used()

    # --- вызов -------------------------------------------------------------

    async def call(self, config: TransportConfig) -> ModelResponse:
        """Вызвать модель с fallback по кандидатам и учётом стоимости."""
        self._enforce_budget()

        while True:
            ref = self._candidates[self._index]
            spec = self._spec_for(ref)
            profile = self._profile_for(ref)
            transport = self._get_transport(ref, profile)
            entry = self._entry(ref)
            entry["calls"] += 1
            self._calls += 1

            call_config = replace(config, model=ref.model)
            if spec is not None:
                if call_config.max_tokens is None and spec.max_tokens is not None:
                    call_config.max_tokens = spec.max_tokens
                if call_config.temperature is None and spec.temperature is not None:
                    call_config.temperature = spec.temperature
                # Явный уровень размышления из спецификации маршрута важнее
                # общего значения вызова; если у модели он не задан — остаётся
                # значение вызова (глобальный конфиг ``model.reasoning_effort``).
                if spec.reasoning_effort is not None:
                    call_config.reasoning_effort = spec.reasoning_effort

            wait_restore = self._apply_wait_cap(transport)
            try:
                response = await transport.call(call_config)
            except BudgetExhaustedError:
                raise
            except Exception as exc:  # noqa: BLE001 — классифицируем любую
                error = classify_error(exc)
                can_fallback = error.kind.value in self.config.fallback_on
                if can_fallback and self._index + 1 < len(self._candidates):
                    next_ref = self._candidates[self._index + 1]
                    if self._budget_downgrade_active:
                        next_total = self._total_price(next_ref)
                        if (
                            next_total is None
                            or self._downgrade_cap_total is None
                            or next_total > self._downgrade_cap_total
                        ):
                            # Под исчерпанным бюджетом дороже cheapest нельзя.
                            raise
                    self._fallbacks.append(
                        {
                            "from": ref.model,
                            "to": next_ref.model,
                            "error_kind": error.kind.value,
                        }
                    )
                    self._index += 1
                    self._refresh_profile()
                    continue
                raise
            finally:
                self._restore_wait_cap(wait_restore)

            return self._accept(ref, spec, response, entry)

    def _accept(
        self,
        ref: ModelRef,
        spec: Optional[ModelSpecConfig],
        response: ModelResponse,
        entry: dict[str, Any],
    ) -> ModelResponse:
        """Аннотировать успешный ответ, списать цену и обновить ``usage``."""
        tokens_in = max(0, int(response.tokens_in or 0))
        tokens_out = max(0, int(response.tokens_out or 0))
        self._tokens_in += tokens_in
        self._tokens_out += tokens_out
        entry["tokens_in"] += tokens_in
        entry["tokens_out"] += tokens_out

        price: Optional[Price] = price_of(spec) if spec is not None else None
        response.model = ref.model
        response.provider = ref.provider
        if price is not None:
            cost = price.cost(tokens_in, tokens_out)
            response.cost = cost
            self._cost_sum += cost
            self._priced_success += 1
            entry["_cost_sum"] += cost
            entry["_priced_success"] += 1
            if self.budget is not None:
                self.budget.consume(cost)
        else:
            response.cost = None
            self._unpriced_success += 1
            entry["_unpriced_success"] += 1
        return response

    # --- usage -------------------------------------------------------------

    def usage_snapshot(self) -> dict[str, Any]:
        """Снимок расхода по моделям, fallback'ам и стоимости."""
        cost, cost_known = _cost_view(
            self._priced_success,
            self._unpriced_success,
            self._cost_sum,
            self._calls,
        )

        models: dict[str, dict[str, Any]] = {}
        for name, entry in self._models.items():
            model_cost, model_known = _cost_view(
                entry["_priced_success"],
                entry["_unpriced_success"],
                entry["_cost_sum"],
                entry["calls"],
            )
            models[name] = {
                "provider": entry["provider"],
                "calls": entry["calls"],
                "tokens_in": entry["tokens_in"],
                "tokens_out": entry["tokens_out"],
                "cost": model_cost,
                "cost_known": model_known,
            }

        return {
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
            "calls": self._calls,
            "cost": cost,
            "cost_known": cost_known,
            "models": models,
            "fallbacks": [dict(item) for item in self._fallbacks],
        }

    async def close(self) -> None:
        """Закрыть созданные транспорты, поддерживающие ``close``."""
        for transport in self._transports.values():
            closer = getattr(transport, "close", None)
            if callable(closer):
                try:
                    await closer()
                except Exception:  # noqa: BLE001 — закрытие не должно ронять ход
                    pass
        self._transports.clear()
