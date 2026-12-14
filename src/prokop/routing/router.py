"""Решение о модели: классификация → маршрут → допустимый кандидат.

Роутер детерминирован и не обращается к сети: он читает ``RouterConfig``,
реестр профилей провайдеров, окружение (имена переменных ключей), бюджет и
классифицирует задачу локальными эвристиками. Решение — первичная модель
хода с fallback-цепочкой (``chain``) и списком отброшенных кандидатов с
причинами (``skipped``):

- ``no_key:<provider>`` — у провайдера с ``env_vars`` нет ключа в окружении
  (локальный провайдер без ``env_vars`` допускается);
- ``unsupported_api:<mode>`` — режим API профиля не ``chat_completions``;
- ``no_vision`` — vision-задача, а у модели ``vision: false``;
- ``no_context_length`` / ``context_length`` — long_context-задача без
  ``context_length`` или не вмещается в него;
- ``no_price`` — активен бюджет, а у модели нет пары цен.

Если допустимых кандидатов нет — :class:`RoutingError` с причинами. При
исчерпанном бюджете ``refuse`` даёт :class:`BudgetExhaustedError`, а
``downgrade`` переключает на самую дешёвую допустимую модель маршрута
(дешевле текущей; иначе :class:`BudgetExhaustedError`).

Значения ключей никогда не попадают в решение, ошибки и журнал — только имена
переменных окружения.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.budget import BudgetExhaustedError, CostBudget
from prokop.routing.classifier import TaskRequest, classify, estimate_tokens
from prokop.routing.config import ModelSpecConfig, RouterConfig, router_config_from_dict
from prokop.routing.pricing import price_of
from prokop.transport.http_transport import ChatCompletionsTransport


class RoutingError(RuntimeError):
    """Не удалось выбрать модель по маршруту (все кандидаты отброшены)."""

    def __init__(
        self,
        message: str,
        *,
        skipped: Optional[list[dict[str, str]]] = None,
        task_kind: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        #: Отброшенные кандидаты: ``[{"model": ..., "reason": ...}, ...]``.
        self.skipped: list[dict[str, str]] = list(skipped or [])
        self.task_kind = task_kind


@dataclass(frozen=True)
class ModelRef:
    """Пара «модель + провайдер» для решения и fallback-цепочки."""

    model: str
    provider: str

    @property
    def name(self) -> str:
        """Псевдоним имени модели."""
        return self.model

    def to_dict(self) -> dict[str, str]:
        return {"model": self.model, "provider": self.provider}


@dataclass
class ModelDecision:
    """Первичное решение роутера о модели и fallback-цепочке хода."""

    task_kind: str
    model: str
    provider: str
    params: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    chain: tuple[ModelRef, ...] = ()
    priced: bool = False
    skipped: list[dict[str, str]] = field(default_factory=list)
    #: Решение получено даунгрейдом по исчерпанному бюджету (``budget:downgrade``):
    #: транспорт разрешает один вызов на этой (самой дешёвой) модели, а
    #: следующий при том же исчерпании — отказывает.
    budget_downgraded: bool = False

    def refs(self) -> tuple[ModelRef, ...]:
        """Все кандидаты в порядке попыток: выбранная модель + ``chain``."""
        return (ModelRef(self.model, self.provider), *self.chain)

    def to_dict(self) -> dict[str, Any]:
        """Машиночитаемое представление (для CLI ``models route --json``)."""
        return {
            "task_kind": self.task_kind,
            "model": self.model,
            "provider": self.provider,
            "params": dict(self.params),
            "reason": self.reason,
            "chain": [ref.to_dict() for ref in self.chain],
            "priced": self.priced,
            "skipped": [dict(item) for item in self.skipped],
        }


def provider_key_vars(
    profile: ProviderProfile, api_key_env: Optional[str] = None
) -> list[str]:
    """Имена переменных окружения, где может лежать ключ провайдера."""
    candidates: list[str] = []
    if api_key_env:
        candidates.append(api_key_env)
    candidates.extend(profile.env_vars)
    out: list[str] = []
    for name in candidates:
        text = str(name or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def resolve_api_key(
    profile: ProviderProfile,
    env: Optional[Mapping[str, str]] = None,
    api_key_env: Optional[str] = None,
) -> Optional[str]:
    """Значение ключа провайдера из окружения (не логируется).

    Возвращает ``None``, если ни одна переменная не задана или пуста.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    for var in provider_key_vars(profile, api_key_env):
        value = source.get(var)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _context_chars(request: TaskRequest) -> int:
    if request.context_chars is not None:
        return int(request.context_chars)
    text = request.text if isinstance(request.text, str) else ""
    return len(text)


class Router:
    """Детерминированный выбор модели/провайдера по маршруту ``router``."""

    def __init__(
        self,
        config: RouterConfig,
        registry: ProviderRegistry,
        env: Optional[Mapping[str, str]] = None,
        *,
        api_key_env: Optional[str] = None,
        budget: Optional[CostBudget] = None,
    ) -> None:
        self.config = config
        self.registry = registry
        #: Окружение только читается: ключи не копируются в состояние решения.
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.api_key_env = api_key_env
        self.budget = budget

    # --- служебное ---------------------------------------------------------

    def _budget_active(self) -> bool:
        budget = self.budget
        if budget is None:
            return False
        return budget.session_limit is not None or budget.daily_limit is not None

    def _profile(self, provider: str) -> Optional[ProviderProfile]:
        getter = getattr(self.registry, "get", None)
        if getter is None:
            return None
        return getter(provider)

    def _route_for(self, task_kind: str) -> tuple[tuple[str, ...], str]:
        """Цепочка моделей и префикс причины для вида задачи."""
        explicit = self.config.routes.get(task_kind)
        if explicit:
            return tuple(explicit), f"route:{task_kind}"
        fallback = tuple(self.config.routes.get("text", ()))
        return fallback, f"route:default-text:{task_kind}"

    # --- решение -----------------------------------------------------------

    def decide(
        self,
        request: TaskRequest,
        *,
        require_keys: bool = True,
    ) -> ModelDecision:
        """Выбрать модель/провайдера по маршруту задачи.

        ``require_keys=False`` — не отбрасывать кандидатов из-за отсутствия
        ключа в окружении (используется ``prokop models route`` без ключей).
        """
        if not self.config.enabled:
            raise RoutingError(
                "роутер выключен (router.enabled: false)", task_kind=None
            )

        task_kind = classify(
            request, long_context_tokens=self.config.long_context_tokens
        )
        chain_names, prefix = self._route_for(task_kind)
        if not chain_names:
            raise RoutingError(
                f"нет маршрута для вида задачи {task_kind!r} (routes.text не задан)",
                skipped=[],
                task_kind=task_kind,
            )

        budget_active = self._budget_active()
        request_tokens = estimate_tokens(_context_chars(request))
        skipped: list[dict[str, str]] = []
        accepted: list[dict[str, Any]] = []

        for index, model_name in enumerate(chain_names):
            spec = self.config.models.get(model_name)
            if spec is None:
                skipped.append({"model": model_name, "reason": "unknown_model"})
                continue
            profile = self._profile(spec.provider)
            if profile is None:
                skipped.append(
                    {"model": model_name, "reason": f"unknown_provider:{spec.provider}"}
                )
                continue
            if profile.api_mode != "chat_completions":
                skipped.append(
                    {"model": model_name, "reason": f"unsupported_api:{profile.api_mode}"}
                )
                continue
            if require_keys and profile.env_vars:
                if resolve_api_key(profile, self.env, self.api_key_env) is None:
                    skipped.append(
                        {"model": model_name, "reason": f"no_key:{spec.provider}"}
                    )
                    continue
            if task_kind == "vision" and not spec.vision:
                skipped.append({"model": model_name, "reason": "no_vision"})
                continue
            if task_kind == "long_context":
                if spec.context_length is None:
                    skipped.append({"model": model_name, "reason": "no_context_length"})
                    continue
                if request_tokens > spec.context_length:
                    skipped.append({"model": model_name, "reason": "context_length"})
                    continue
            price = price_of(spec)
            if budget_active and price is None:
                skipped.append({"model": model_name, "reason": "no_price"})
                continue
            accepted.append(
                {
                    "index": index,
                    "model": model_name,
                    "spec": spec,
                    "profile": profile,
                    "price": price,
                    "total": (
                        None
                        if price is None
                        else float(price.input_per_1k) + float(price.output_per_1k)
                    ),
                }
            )

        if not accepted:
            details = "; ".join(
                f"{item['model']}: {item['reason']}" for item in skipped
            ) or "маршрут пуст"
            raise RoutingError(
                f"нет доступных моделей для задачи {task_kind!r}: {details}",
                skipped=skipped,
                task_kind=task_kind,
            )

        selected = accepted[0]
        reason = f"{prefix}#{selected['index']}"

        # Бюджет: отказ до модели или даунгрейд на самую дешёвую допустимую.
        budget = self.budget
        budget_downgraded = False
        if budget is not None and budget.exceeded() is not None:
            if budget.on_exhausted == "downgrade":
                if budget.downgrade_used:
                    # Разрешённый даунгрейд-вызов уже был — повторный отказ.
                    budget.check()
                priced = [item for item in accepted if item["price"] is not None]
                if not priced:
                    budget.check()  # raises BudgetExhaustedError
                cheapest = min(priced, key=lambda item: (item["total"], item["model"]))
                if cheapest["total"] < selected["total"]:
                    selected = cheapest
                    reason = "budget:downgrade"
                    budget_downgraded = True
                else:
                    budget.check()  # уже самая дешёвая — отказ
            else:
                budget.check()  # refuse — отказ до вызова транспорта

        remaining = tuple(
            ModelRef(item["model"], item["spec"].provider)
            for item in accepted
            if item["model"] != selected["model"]
        )
        spec: ModelSpecConfig = selected["spec"]
        params = {
            "max_tokens": spec.max_tokens,
            "temperature": spec.temperature,
            "reasoning_effort": spec.reasoning_effort,
        }
        return ModelDecision(
            task_kind=task_kind,
            model=selected["model"],
            provider=selected["spec"].provider,
            params=params,
            reason=reason,
            chain=remaining,
            priced=selected["price"] is not None,
            skipped=[dict(item) for item in skipped],
            budget_downgraded=budget_downgraded,
        )


@dataclass
class RoutingSession:
    """Собранная сессия роутера: конфиг, реестр, окружение, бюджет, транспорт.

    Фабрика транспорта вызывается как ``factory(profile, api_key=...,
    timeout=...)`` (таймаут по умолчанию 180.0 — как у штатного пути хода).
    """

    config: RouterConfig
    registry: ProviderRegistry
    #: Окружение только читается; в repr не попадает (там могут быть ключи).
    env: Mapping[str, str] = field(repr=False)
    home: Path
    budget: CostBudget
    transport_factory: Callable[..., Any]
    router: Router
    api_key_env: Optional[str] = None
    config_tz: Optional[str] = None
    transport_timeout: float = 180.0

    @property
    def router_config(self) -> RouterConfig:
        """Псевдоним ``config`` для читаемости у вызывающего."""
        return self.config

    def decide(
        self, request: TaskRequest, *, require_keys: bool = True
    ) -> ModelDecision:
        """Решение о модели через роутер сессии."""
        return self.router.decide(request, require_keys=require_keys)

    def build_transport(self, decision: ModelDecision) -> Any:
        """Собрать :class:`RoutedTransport` для решения (ленивый импорт)."""
        from prokop.routing.routed_transport import RoutedTransport

        return RoutedTransport(decision, session=self)


def build_routing_session(
    config: Any,
    registry: ProviderRegistry,
    env: Optional[Mapping[str, str]],
    home: Optional[Path],
    *,
    api_key_env: Optional[str] = None,
    transport_factory: Callable[..., Any] = ChatCompletionsTransport,
    config_tz: Optional[str] = None,
    transport_timeout: float = 180.0,
) -> Optional[RoutingSession]:
    """Собрать :class:`RoutingSession` из конфигурации профиля.

    Возвращает ``None`` при выключенном роутере (``router.enabled: false``,
    отсутствие секции). Неверная секция даёт :class:`ConfigError` (строгий
    разбор в :mod:`prokop.routing.config`).
    """
    section = getattr(config, "router", None)
    router_config = router_config_from_dict(section, registry=registry)
    if not router_config.enabled:
        return None

    model_section = getattr(config, "model", None)
    resolved_key_env = (
        api_key_env
        if api_key_env is not None
        else getattr(model_section, "api_key_env", None)
    )
    resolved_tz = (
        config_tz if config_tz is not None else getattr(config, "timezone", None)
    )
    env_map: Mapping[str, str] = os.environ if env is None else env

    budget = CostBudget(
        session_limit=router_config.budget.session_limit,
        daily_limit=router_config.budget.daily_limit,
        on_exhausted=router_config.budget.on_exhausted,
        home=home,
        timezone=resolved_tz,
    )
    router = Router(
        router_config,
        registry,
        env_map,
        api_key_env=resolved_key_env,
        budget=budget,
    )
    resolved_home = Path(home) if home is not None else budget.home
    return RoutingSession(
        config=router_config,
        registry=registry,
        env=env_map,
        home=resolved_home,
        budget=budget,
        transport_factory=transport_factory,
        router=router,
        api_key_env=resolved_key_env,
        config_tz=resolved_tz,
        transport_timeout=float(transport_timeout),
    )
