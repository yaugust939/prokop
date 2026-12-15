"""``ResilientTransport`` — единственный владелец ретраев и фолбэка.

Декоратор над транспортом одного провайдера: повторяет вызов до
``max_attempts`` с полным jitter, уважает ``Retry-After`` (с потолком
``retry_after_cap_s`` и общим потолком ожидания ``max_wait_s``), ротирует ключи
через :class:`prokop.providers.keypool.KeyPool`, переключается на запасных
провайдеров из ``providers.fallback.chain`` по списку ``triggers`` и ведёт
состояние здоровья в :class:`prokop.providers.health.HealthState`.

Семантика:

- ``rate_limit`` — ключ на кулдаун; если в пуле есть другой доступный ключ, он
  берётся немедленно (без ожидания); иначе ожидание по ``Retry-After``/бэкоффу
  в пределах ``max_wait_s`` или переход к следующему провайдеру;
- ``transient``/``network`` — повтор с бэкоффом (полный jitter) до
  ``max_attempts``, затем переход по триггерам;
- ``auth`` — ключ помечается нерабочим; берётся следующий ключ или следующий
  провайдер (если ``auth`` в триггерах), иначе ошибка пробрасывается;
- ``invalid``/``context`` — не повторяются и не переключают провайдера;
- залипание в пределах хода: после перехода остаток хода идёт через запасного
  провайдера; новый экземпляр транспорта (новый ход) снова начинает с
  первичного;
- сообщения/промпт в запросе к запасному провайдеру не пересобираются
  (меняется только имя модели цели, если она задана в цели цепочки);
- исчерпание цепочки — последний :class:`ProviderError` без секретов.

Счётчики ``retries`` (повторные попытки без смены провайдера, включая
ротацию ключа) и ``provider_switches`` (переходы на запасного провайдера)
доступны для сводки ``usage``.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import inspect
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from prokop.logging_setup import get_logger
from prokop.providers.config import (
    DEFAULT_RETRY_AFTER_CAP_S,
    FallbackConfig,
    FallbackTarget,
    ProviderSettings,
    ProvidersConfig,
    RetryConfig,
    providers_config_from_dict,
)
from prokop.providers.errors import ProviderError, key_id_of
from prokop.providers.health import (
    DEFAULT_PROVIDER_COOLDOWN_S,
    DEFAULT_PROVIDER_MAX_COOLDOWN_S,
    HealthState,
)
from prokop.providers.keypool import KeyPool
from prokop.providers.profile import ProviderProfile
from prokop.transport.base import ModelTransport

log = get_logger("providers.resilient")


def backoff_delay(attempt: int, base_s: float = 1.0, cap_s: float = 30.0) -> float:
    """Полный jitter: случайная задержка ``[0, min(cap_s, base_s * 2^attempt)]``."""
    try:
        index = max(0, int(attempt))
    except (TypeError, ValueError):
        index = 0
    try:
        base = max(0.0, float(base_s))
        cap = max(0.0, float(cap_s))
    except (TypeError, ValueError):
        base, cap = 1.0, 30.0
    ceiling = min(cap, base * (2 ** index))
    if ceiling <= 0:
        return 0.0
    return random.uniform(0.0, ceiling)


@dataclass
class ProviderTarget:
    """Цель вызова: провайдер/модель, транспорт и пул ключей."""

    provider: str
    model: str = ""
    transport: Any = None
    keypool: Optional[KeyPool] = None
    profile: Any = None
    transport_factory: Optional[Callable[..., Any]] = None
    timeout: Optional[float] = None
    factory_kwargs: dict[str, Any] = field(default_factory=dict)
    _cached_transports: dict[str, Any] = field(default_factory=dict, repr=False)

    def _factory_build(self, key: Optional[str], key_id: Optional[str]) -> Any:
        if self.transport_factory is None:
            raise RuntimeError(
                f"у цели {self.provider!r} нет транспорта и не задана фабрика"
            )
        cache_key = key_id or "__default__"
        if cache_key in self._cached_transports:
            return self._cached_transports[cache_key]
        kwargs = dict(self.factory_kwargs)
        if self.timeout is not None:
            kwargs.setdefault("timeout", self.timeout)
        try:
            transport = self.transport_factory(self.profile, api_key=key, **kwargs)
        except TypeError:
            transport = self.transport_factory(self.profile, api_key=key)
        self._cached_transports[cache_key] = transport
        return transport

    def get_transport(self, key: Optional[str], key_id: Optional[str]) -> Any:
        """Транспорт цели для выбранного ключа.

        Если транспорт задан, ему обновляется ``api_key`` (для реального
        ``ChatCompletionsTransport`` и тестовых фейков). Если атрибут выставить
        нельзя, транспорт строится фабрикой под конкретный ``key_id``.
        """
        if self.transport is not None:
            if key is not None:
                try:
                    setattr(self.transport, "api_key", key)
                except Exception:  # noqa: BLE001 — транспорт со slots: строим новый
                    if self.transport_factory is not None:
                        return self._factory_build(key, key_id)
            return self.transport
        return self._factory_build(key, key_id)

    def all_transports(self) -> list[Any]:
        result: list[Any] = []
        if self.transport is not None:
            result.append(self.transport)
        result.extend(self._cached_transports.values())
        return result


def _extract_providers_config(value: Any) -> Optional[ProvidersConfig]:
    if value is None:
        return None
    if isinstance(value, ProvidersConfig):
        return value
    if isinstance(value, ProvidersConfig) or (
        hasattr(value, "retry") and hasattr(value, "fallback") and hasattr(value, "providers")
    ):
        return value  # type: ignore[return-value]
    if isinstance(value, Mapping):
        try:
            return providers_config_from_dict(dict(value))
        except Exception:  # noqa: BLE001
            return None
    if hasattr(value, "providers"):
        try:
            return providers_config_from_dict(getattr(value, "providers"))
        except Exception:  # noqa: BLE001
            return None
    return None


class ResilientTransport(ModelTransport):
    """Транспорт с ретраями, пулом ключей, фолбэком и здоровьем провайдеров."""

    #: Признак для цикла: повторы уже обрабатываются внутри транспорта.
    handles_retries = True

    def __init__(
        self,
        inner: Any = None,
        *,
        profile: Any = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        keypool: Optional[KeyPool] = None,
        key_pool: Optional[KeyPool] = None,
        policy: Any = None,
        retry: Optional[RetryConfig] = None,
        fallback: Optional[FallbackConfig] = None,
        providers_config: Any = None,
        config: Any = None,
        triggers: Optional[Iterable[str]] = None,
        chain: Optional[Sequence[Any]] = None,
        health: Any = None,
        health_path: Any = None,
        sleep_fn: Optional[Callable[[float], Any]] = None,
        now_fn: Optional[Callable[[], float]] = None,
        max_wait_s: Optional[float] = None,
        cooldown_s: Optional[float] = None,
        max_cooldown_s: Optional[float] = None,
        transport_factory: Optional[Callable[..., Any]] = None,
        retry_after_cap_s: Optional[float] = None,
    ) -> None:
        primary_profile = profile or getattr(inner, "profile", None)
        if isinstance(inner, ProviderTarget):
            # На случай передачи готовой цели первым аргументом.
            primary_target = inner
            inner_transport = inner.transport
            primary_profile = profile or inner.profile
        else:
            primary_target = None
            inner_transport = inner
        self.profile = primary_profile
        self._transport_factory = transport_factory
        self.inner = inner_transport

        pconfig = _extract_providers_config(providers_config) or _extract_providers_config(config)

        policy_obj = policy if policy is not None else retry
        if policy_obj is None and pconfig is not None:
            policy_obj = pconfig.retry
        if policy_obj is None:
            policy_obj = RetryConfig()
        if not isinstance(policy_obj, RetryConfig):
            # Допустим ProvidersConfig/объект с .retry.
            nested = getattr(policy_obj, "retry", None)
            policy_obj = nested if isinstance(nested, RetryConfig) else RetryConfig()
        self.policy = policy_obj

        fallback_obj = fallback
        if fallback_obj is None and pconfig is not None:
            fallback_obj = pconfig.fallback
        if not isinstance(fallback_obj, FallbackConfig):
            nested = getattr(fallback_obj, "fallback", None)
            fallback_obj = nested if isinstance(nested, FallbackConfig) else FallbackConfig()
        self.fallback = fallback_obj
        self._triggers = frozenset(
            str(item).strip().lower() for item in (triggers if triggers is not None else fallback_obj.triggers)
        )
        self._max_wait_s = (
            float(max_wait_s)
            if max_wait_s is not None
            else float(fallback_obj.max_wait_s)
        )
        self._cooldown_s = (
            float(cooldown_s)
            if cooldown_s is not None
            else float(fallback_obj.cooldown_s)
        )
        self._max_cooldown_s = (
            float(max_cooldown_s)
            if max_cooldown_s is not None
            else float(fallback_obj.max_cooldown_s)
        )
        self._retry_after_cap_s = (
            float(retry_after_cap_s)
            if retry_after_cap_s is not None
            else float(self.policy.retry_after_cap_s)
        )
        self._sleep_fn = sleep_fn or asyncio.sleep

        if health is not None:
            if isinstance(health, HealthState) or hasattr(health, "mark_provider_failure"):
                self.health: Any = health
            elif isinstance(health, (str, bytes)) or hasattr(health, "__fspath__"):
                self.health = HealthState(path=health, now_fn=now_fn)
            else:
                self.health = HealthState(path=None, now_fn=now_fn, persist=False)
        else:
            self.health = HealthState(
                path=health_path,
                now_fn=now_fn,
                persist=health_path is not None,
            )

        if primary_target is None:
            inner_profile = getattr(inner_transport, "profile", None)
            provider_name = (
                provider
                or getattr(primary_profile, "name", None)
                or getattr(inner_profile, "name", None)
                or ""
            )
            primary_target = ProviderTarget(
                provider=str(provider_name),
                model=str(model or ""),
                transport=inner_transport,
                keypool=keypool or key_pool,
                profile=primary_profile,
                transport_factory=transport_factory,
            )
        else:
            if keypool or key_pool:
                primary_target.keypool = keypool or key_pool
            if provider:
                primary_target.provider = provider
            if model:
                primary_target.model = model
            if transport_factory:
                primary_target.transport_factory = transport_factory

        targets: list[ProviderTarget] = [primary_target]
        raw_chain: Sequence[Any]
        if chain is not None:
            raw_chain = list(chain)
        else:
            raw_chain = list(fallback_obj.chain)
        for entry in raw_chain:
            target = self._coerce_target(entry, primary_profile)
            if target is not None:
                targets.append(target)
        self.targets = targets
        self._current_index = 0
        self.retries = 0
        self.provider_switches = 0
        self.attempts = 0
        self._last_error: Optional[ProviderError] = None

    def begin_turn(self) -> None:
        """Начать новый ход: снова первичный провайдер и счётчики хода с нуля.

        Внутри хода запасной провайдер остаётся залипшим (``_current_index``
        меняется только в ``_switch``); вызов ``begin_turn`` перед каждым ходом
        возвращает старт с первичного и обнуляет счётчики ``retries``/
        ``provider_switches``/``attempts``, чтобы они относились к одному ходу.
        """
        self._current_index = 0
        self.retries = 0
        self.provider_switches = 0
        self.attempts = 0
        self._last_error = None
        for target in self.targets:
            for transport in target.all_transports():
                if transport is None or transport is self:
                    continue
                begin = getattr(transport, "begin_turn", None)
                if callable(begin):
                    try:
                        begin()
                    except Exception:  # noqa: BLE001 — сброс вложенного не отменяет ход
                        pass

    # --- построение целей -------------------------------------------------

    def _coerce_target(self, entry: Any, primary_profile: Any) -> Optional[ProviderTarget]:
        if isinstance(entry, ProviderTarget):
            return entry
        if isinstance(entry, Mapping):
            provider = str(entry.get("provider") or entry.get("name") or "")
            model = str(entry.get("model") or "")
            profile = entry.get("profile")
            if profile is None and entry.get("transport") is None:
                profile = self._fallback_profile(provider, primary_profile)
            keypool = entry.get("keypool") or entry.get("key_pool")
            if keypool is None and entry.get("settings") is not None:
                keypool = KeyPool(
                    provider,
                    entry.get("env"),
                    profile=profile,
                    settings=entry.get("settings"),
                    retry_after_cap_s=self._retry_after_cap_s,
                )
            return ProviderTarget(
                provider=provider,
                model=model,
                transport=entry.get("transport"),
                keypool=keypool,
                profile=profile,
                transport_factory=entry.get("transport_factory") or self._transport_factory,
                timeout=entry.get("timeout"),
                factory_kwargs=dict(entry.get("factory_kwargs") or {}),
            )
        if isinstance(entry, FallbackTarget):
            profile = self._fallback_profile(entry.provider, primary_profile)
            return ProviderTarget(
                provider=entry.provider,
                model=entry.model,
                profile=profile,
                transport_factory=self._transport_factory,
            )
        if isinstance(entry, (tuple, list)):
            if not entry:
                return None
            if not isinstance(entry[0], str) and hasattr(entry[0], "call"):
                transport = entry[0]
                provider = str(entry[1]) if len(entry) > 1 else ""
                model = str(entry[2]) if len(entry) > 2 else ""
                return ProviderTarget(
                    provider=provider,
                    model=model,
                    transport=transport,
                    profile=getattr(transport, "profile", None),
                    transport_factory=self._transport_factory,
                )
            provider = str(entry[0]) if len(entry) >= 1 else ""
            model = str(entry[1]) if len(entry) >= 2 else ""
            transport = entry[2] if len(entry) >= 3 else None
            return ProviderTarget(
                provider=provider,
                model=model,
                transport=transport,
                profile=getattr(transport, "profile", None) if transport is not None else None,
                transport_factory=self._transport_factory,
            )
        if hasattr(entry, "provider") and hasattr(entry, "model"):
            return ProviderTarget(
                provider=str(getattr(entry, "provider")),
                model=str(getattr(entry, "model")),
                transport=getattr(entry, "transport", None),
                keypool=getattr(entry, "keypool", None),
                profile=getattr(entry, "profile", None),
                transport_factory=getattr(entry, "transport_factory", None)
                or self._transport_factory,
            )
        if hasattr(entry, "call"):
            profile = getattr(entry, "profile", None)
            return ProviderTarget(
                provider=str(getattr(profile, "name", "") or ""),
                model=str(getattr(entry, "model", "") or ""),
                transport=entry,
                profile=profile,
                transport_factory=self._transport_factory,
            )
        return None

    # --- служебные --------------------------------------------------------

    def _fallback_profile(self, provider: str, primary_profile: Any) -> Any:
        if primary_profile is not None and getattr(primary_profile, "name", None) == provider:
            return primary_profile
        return ProviderProfile(
            name=provider or "backup",
            api_mode="chat_completions",
            env_vars=[],
        )

    @property
    def current_target(self) -> ProviderTarget:
        return self.targets[self._current_index]

    @property
    def current_provider(self) -> str:
        return self.current_target.provider

    @property
    def current_model(self) -> str:
        return self.current_target.model

    @property
    def sleep_fn(self) -> Callable[[float], Any]:
        return self._sleep_fn

    async def _sleep(self, delay: float) -> None:
        if delay <= 0:
            return
        result = self._sleep_fn(delay)
        if inspect.isawaitable(result):
            await result

    def _pool_has_available(self, pool: Any) -> bool:
        try:
            snapshot = pool.snapshot()
        except Exception:  # noqa: BLE001
            return False
        return any(item.get("state") == "available" for item in snapshot)

    def _no_available_key_error(self, target: ProviderTarget) -> ProviderError:
        key_id = None
        category = "rate_limit"
        try:
            snapshot = target.keypool.snapshot() if target.keypool is not None else []
        except Exception:  # noqa: BLE001
            snapshot = []
        states = [item.get("state") for item in snapshot]
        if snapshot and all(state == "disabled" for state in states):
            category = "auth"
        elif "disabled" in states and "cooldown" not in states:
            category = "auth"
        if snapshot:
            key_id = snapshot[0].get("key_id")
        return ProviderError(
            category,
            provider=target.provider,
            key_id=key_id,
            message=f"нет доступных ключей провайдера {target.provider}",
        )

    def _delay_for_rate_limit(self, error: ProviderError, attempt_index: int) -> Optional[float]:
        if error.retry_after is not None:
            if error.retry_after > self._retry_after_cap_s:
                return None
            return max(0.0, float(error.retry_after))
        return backoff_delay(attempt_index, self.policy.base_s, self.policy.cap_s)

    def _request_for(self, target: ProviderTarget, config: Any, is_primary: bool) -> Any:
        if is_primary:
            return config
        target_model = target.model
        if not target_model:
            return config
        current_model = getattr(config, "model", None)
        if current_model == target_model:
            return config
        if dataclasses.is_dataclass(config):
            return dataclasses.replace(config, model=target_model)
        clone = copy.copy(config)
        try:
            setattr(clone, "model", target_model)
        except Exception:  # noqa: BLE001
            return config
        return clone

    def _annotate(self, response: Any, target: ProviderTarget) -> None:
        if response is None:
            return
        try:
            if getattr(response, "model", None) is None and target.model:
                setattr(response, "model", target.model)
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(response, "provider", None) is None and target.provider:
                setattr(response, "provider", target.provider)
        except Exception:  # noqa: BLE001
            pass

    def _record_provider_failure(self, target: ProviderTarget, error: ProviderError) -> None:
        try:
            # Кулдаун провайдера — экспоненциальный от cooldown_s с потолком
            # max_cooldown_s; Retry-After относится к ключу/ожиданию вызова.
            self.health.mark_provider_failure(
                target.provider,
                error.category,
                cooldown_s=self._cooldown_s,
                max_cooldown_s=self._max_cooldown_s,
            )
        except Exception as exc:  # noqa: BLE001 — health не роняет ход
            log.warning("health: ошибка обновления состояния: %s", exc)

    def _switch(self, index: int, error: ProviderError) -> bool:
        if error.category not in self._triggers:
            return False
        next_index = index + 1
        if next_index >= len(self.targets):
            return False
        self.provider_switches += 1
        self._current_index = next_index
        return True

    # --- вызов ------------------------------------------------------------

    async def call(self, config: Any) -> Any:
        """Выполнить вызов с ретраями, ротацией ключей и фолбэком."""
        waited = 0.0
        index = self._current_index
        if index < 0 or index >= len(self.targets):
            index = 0
        self._last_error = None

        while True:
            target = self.targets[index]
            switched = False
            attempts = 0
            while attempts < self.policy.max_attempts:
                pool = target.keypool
                key: Optional[str] = None
                key_id: Optional[str] = None
                if pool is not None and len(pool) > 0:
                    key = pool.acquire()
                    if key is None:
                        break
                    key_id = key_id_of(key)
                transport = target.get_transport(key, key_id)
                request = self._request_for(target, config, index == 0)
                attempts += 1
                self.attempts += 1
                try:
                    response = await transport.call(request)
                except ProviderError as error:
                    self._last_error = error
                    category = error.category
                    if category in ("invalid", "context"):
                        raise
                    actual_key_id = error.key_id or key_id
                    retry_kind: Optional[str] = None
                    if category == "rate_limit":
                        if pool is not None and len(pool) > 0 and actual_key_id:
                            pool.mark_rate_limited(actual_key_id, error.retry_after)
                            self._health_key_rate_limited(
                                target, actual_key_id, error.retry_after
                            )
                            if (
                                self._pool_has_available(pool)
                                and attempts < self.policy.max_attempts
                            ):
                                retry_kind = "immediate"
                            else:
                                delay = self._delay_for_rate_limit(error, attempts - 1)
                                if (
                                    delay is not None
                                    and attempts < self.policy.max_attempts
                                    and waited + delay <= self._max_wait_s
                                ):
                                    await self._sleep(delay)
                                    waited += delay
                                    pool.mark_ok(actual_key_id)
                                    retry_kind = "waited"
                        else:
                            delay = self._delay_for_rate_limit(error, attempts - 1)
                            if (
                                delay is not None
                                and attempts < self.policy.max_attempts
                                and waited + delay <= self._max_wait_s
                            ):
                                await self._sleep(delay)
                                waited += delay
                                retry_kind = "waited"
                    elif category in ("transient", "network"):
                        if attempts < self.policy.max_attempts:
                            delay = backoff_delay(
                                attempts - 1, self.policy.base_s, self.policy.cap_s
                            )
                            if waited + delay <= self._max_wait_s:
                                await self._sleep(delay)
                                waited += delay
                                retry_kind = "waited"
                    elif category == "auth":
                        if pool is not None and len(pool) > 0 and actual_key_id:
                            pool.mark_auth_failed(actual_key_id)
                            try:
                                self.health.mark_key_auth_failed(
                                    target.provider, actual_key_id
                                )
                            except Exception:  # noqa: BLE001
                                pass
                            if (
                                self._pool_has_available(pool)
                                and attempts < self.policy.max_attempts
                            ):
                                retry_kind = "immediate"
                    if retry_kind is not None:
                        self.retries += 1
                        continue
                    self._record_provider_failure(target, error)
                    if self._switch(index, error):
                        index = self._current_index
                        switched = True
                        break
                    raise
                else:
                    if pool is not None and len(pool) > 0 and key_id:
                        pool.mark_ok(key_id)
                        try:
                            self.health.mark_key_ok(target.provider, key_id)
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        self.health.mark_provider_ok(target.provider)
                    except Exception:  # noqa: BLE001
                        pass
                    self._current_index = index
                    self._annotate(response, target)
                    return response

            if switched:
                continue

            # Цикл попыток цели завершён без успеха (нет ключей или лимит).
            error = self._last_error or self._no_available_key_error(target)
            if target.keypool is not None and len(target.keypool) > 0:
                try:
                    if target.keypool.acquire() is None:
                        error = self._no_available_key_error(target)
                except Exception:  # noqa: BLE001
                    pass
            self._record_provider_failure(target, error)
            if self._switch(index, error):
                index = self._current_index
                continue
            raise error

    # --- мелкие помощники -------------------------------------------------

    def _health_key_rate_limited(
        self, target: ProviderTarget, key_id: str, retry_after: Optional[float]
    ) -> None:
        try:
            self.health.mark_key_rate_limited(
                target.provider,
                key_id,
                retry_after=retry_after,
                cap_s=self._retry_after_cap_s,
            )
        except Exception:  # noqa: BLE001
            pass

    # --- прочие методы транспорта ----------------------------------------

    async def health_check(self) -> bool:
        """Проверить доступность первичного транспорта, если он умеет."""
        inner = self.targets[0].transport if self.targets else None
        fn = getattr(inner, "health_check", None)
        if not callable(fn):
            return False
        try:
            return bool(await fn())
        except Exception:  # noqa: BLE001
            return False

    def usage_snapshot(self) -> Optional[dict[str, Any]]:
        """Проксировать usage-снимок вложенного транспорта, если он есть."""
        inner = self.targets[self._current_index].transport if self.targets else None
        fn = getattr(inner, "usage_snapshot", None)
        if not callable(fn):
            return None
        try:
            snapshot = fn()
        except Exception:  # noqa: BLE001
            return None
        return snapshot if isinstance(snapshot, dict) else None

    async def close(self) -> None:
        """Закрыть все используемые транспорты (best-effort)."""
        seen: set[int] = set()
        for target in self.targets:
            for transport in target.all_transports():
                if transport is None or id(transport) in seen:
                    continue
                seen.add(id(transport))
                close_fn = getattr(transport, "close", None)
                if not callable(close_fn):
                    continue
                try:
                    result = close_fn()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:  # noqa: BLE001
                    log.warning("resilient: ошибка закрытия транспорта: %s", exc)


__all__ = [
    "ProviderTarget",
    "ResilientTransport",
    "backoff_delay",
]
