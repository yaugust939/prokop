"""Фабрика устойчивого транспорта провайдера.

Собирает :class:`prokop.providers.resilient.ResilientTransport` для первичной
пары ``provider/model`` и цепочки ``providers.fallback.chain``: у каждой цели
свой :class:`prokop.providers.keypool.KeyPool` (из ``profile.env_vars`` и
``providers.<имя>.keys/env_vars/key_strategy``), свой транспорт (строится
инжектируемой ``transport_factory``) и общее состояние здоровья.

``transport_factory`` вызывающего кода (например, ``ctx.transport_factory``)
не подменяется и не мутируется: фабрика лишь вызывает переданную функцию и
оборачивает результат в ``ResilientTransport``. Без новых секций конфигурации
запросы к модели остаются прежними (те же сообщения/тела), побочных эффектов
нет: ``state/health.json`` пишется только если передан явный ``health`` /
``health_path``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from prokop.logging_setup import get_logger
from prokop.providers.config import (
    FallbackConfig,
    FallbackTarget,
    ProviderSettings,
    ProvidersConfig,
    RetryConfig,
    providers_config_from_dict,
)
from prokop.providers.health import HealthState
from prokop.providers.keypool import KeyPool
from prokop.providers.profile import ProviderProfile
from prokop.providers.resilient import ProviderTarget, ResilientTransport

log = get_logger("providers.factory")

#: Синтетическое имя переменной для явно переданного ``api_key``.
_SYNTHETIC_API_KEY_ENV = "PROKOP_API_KEY"


def _extract_providers_config(value: Any) -> Optional[ProvidersConfig]:
    if value is None:
        return None
    if isinstance(value, ProvidersConfig):
        return value
    if hasattr(value, "retry") and hasattr(value, "fallback") and hasattr(value, "providers"):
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


def _default_factory() -> Callable[..., Any]:
    from prokop.transport.http_transport import ChatCompletionsTransport

    return ChatCompletionsTransport


def _first_env_key(
    provider: str,
    profile: Any,
    settings: ProviderSettings,
    env: Mapping[str, str],
) -> Optional[str]:
    names: list[str] = []
    for item in getattr(profile, "env_vars", None) or ():
        names.append(str(item))
    for item in settings.env_vars:
        names.append(str(item))
    for item in settings.keys:
        names.append(str(item))
    seen: set[str] = set()
    for raw in names:
        name = raw.strip()
        if name.lower().startswith("env:"):
            name = name[4:].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        value = env.get(name) if hasattr(env, "get") else None
        if value:
            return str(value)
    return None


def _build_pool(
    provider: str,
    profile: Any,
    settings: ProviderSettings,
    env: Mapping[str, str],
    *,
    api_key: Optional[str],
    retry_after_cap_s: float,
    now_fn: Optional[Callable[[], float]],
) -> KeyPool:
    pool = KeyPool(
        provider,
        env,
        profile=profile,
        settings=settings,
        retry_after_cap_s=retry_after_cap_s,
        now_fn=now_fn,
    )
    if len(pool) == 0 and api_key:
        synth_env = dict(env) if hasattr(env, "items") else {}
        synth_env[_SYNTHETIC_API_KEY_ENV] = str(api_key)
        pool = KeyPool(
            provider,
            synth_env,
            profile=profile,
            env_vars=[_SYNTHETIC_API_KEY_ENV],
            retry_after_cap_s=retry_after_cap_s,
            now_fn=now_fn,
        )
    return pool


def _make_transport(
    factory: Callable[..., Any],
    profile: Any,
    *,
    api_key: Optional[str],
    timeout: Optional[float],
) -> Any:
    try:
        if timeout is not None:
            return factory(profile, api_key=api_key, timeout=timeout)
        return factory(profile, api_key=api_key)
    except TypeError:
        return factory(profile, api_key=api_key)


def _resolve_profile(
    provider: str,
    registry: Any,
    primary_profile: Any = None,
) -> ProviderProfile:
    if primary_profile is not None and getattr(primary_profile, "name", None) == provider:
        return primary_profile
    if registry is not None:
        getter = getattr(registry, "get", None)
        found = getter(provider) if callable(getter) else None
        if found is not None:
            return found
    if not provider:
        raise ValueError("build_provider_transport: не указан провайдер и не найден профиль")
    return ProviderProfile(name=provider, api_mode="chat_completions", env_vars=[])


def build_provider_transport(
    profile: Any = None,
    model: Optional[str] = None,
    *,
    provider: Optional[str] = None,
    provider_name: Optional[str] = None,
    api_key: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    providers_config: Any = None,
    config: Any = None,
    registry: Any = None,
    provider_registry: Any = None,
    transport_factory: Optional[Callable[..., Any]] = None,
    timeout: Optional[float] = None,
    health: Any = None,
    health_path: Optional[Path | str] = None,
    sleep_fn: Optional[Callable[[float], Any]] = None,
    now_fn: Optional[Callable[[], float]] = None,
    retry: Optional[RetryConfig] = None,
    retry_config: Optional[RetryConfig] = None,
    fallback: Optional[FallbackConfig] = None,
    fallback_config: Optional[FallbackConfig] = None,
    policy: Optional[RetryConfig] = None,
    settings: Optional[ProviderSettings] = None,
    chain: Optional[Sequence[Any]] = None,
    **extra: Any,
) -> ResilientTransport:
    """Собрать ``ResilientTransport`` для первичной модели и фолбэк-цепочки.

    Принимает профиль провайдера (или его имя при переданном ``registry``),
    модель, ключ/окружение, секцию ``providers`` (готовая ``ProvidersConfig``,
    сырой словарь или объект ``Config``), реестр провайдеров и инжектируемую
    ``transport_factory``. Возвращает готовый транспорт; фабрика вызывающего
    кода не подменяется.
    """
    if isinstance(profile, str) and provider is None and provider_name is None:
        provider = profile
        profile = None
    registry = registry if registry is not None else provider_registry
    factory = transport_factory
    if factory is None:
        factory = _default_factory()

    pconfig = (
        _extract_providers_config(providers_config)
        or _extract_providers_config(extra.get("providers"))
        or _extract_providers_config(extra.get("providers_section"))
        or _extract_providers_config(config)
        or ProvidersConfig()
    )
    retry_cfg = retry or retry_config or policy or pconfig.retry
    if not isinstance(retry_cfg, RetryConfig):
        retry_cfg = pconfig.retry
    fallback_cfg = fallback or fallback_config or pconfig.fallback
    if not isinstance(fallback_cfg, FallbackConfig):
        fallback_cfg = pconfig.fallback

    env_map: Mapping[str, str] = os.environ if env is None else env

    primary_provider = provider or provider_name or getattr(profile, "name", None) or ""
    if profile is None:
        profile = _resolve_profile(str(primary_provider), registry)
        primary_provider = primary_provider or getattr(profile, "name", "")
    primary_provider = str(primary_provider or getattr(profile, "name", ""))

    primary_settings = settings or pconfig.provider(primary_provider)
    primary_pool = _build_pool(
        primary_provider,
        profile,
        primary_settings,
        env_map,
        api_key=api_key,
        retry_after_cap_s=retry_cfg.retry_after_cap_s,
        now_fn=now_fn,
    )
    initial_key = api_key if api_key else _first_env_key(
        primary_provider, profile, primary_settings, env_map
    )
    primary_transport = _make_transport(
        factory, profile, api_key=initial_key, timeout=timeout
    )
    primary_target = ProviderTarget(
        provider=primary_provider,
        model=str(model or ""),
        transport=primary_transport,
        keypool=primary_pool,
        profile=profile,
        transport_factory=factory,
        timeout=timeout,
    )

    raw_chain: Sequence[Any] = (
        list(chain) if chain is not None else list(fallback_cfg.chain)
    )
    chain_targets: list[ProviderTarget] = []
    for entry in raw_chain:
        target = _build_chain_target(
            entry,
            primary_provider=primary_provider,
            primary_profile=profile,
            registry=registry,
            pconfig=pconfig,
            env_map=env_map,
            factory=factory,
            timeout=timeout,
            api_key=None,
            now_fn=now_fn,
            retry_cfg=retry_cfg,
        )
        if target is not None:
            chain_targets.append(target)

    if health is not None and (
        isinstance(health, HealthState) or hasattr(health, "mark_provider_failure")
    ):
        health_obj: Any = health
    elif health is not None and not isinstance(health, bool):
        health_obj = HealthState(path=health, now_fn=now_fn)
    elif health_path is not None:
        health_obj = HealthState(path=health_path, now_fn=now_fn)
    else:
        health_obj = HealthState(path=None, now_fn=now_fn, persist=False)

    resilient = ResilientTransport(
        primary_target,
        profile=profile,
        provider=primary_provider,
        model=str(model or ""),
        keypool=primary_pool,
        policy=retry_cfg,
        fallback=fallback_cfg,
        chain=chain_targets,
        triggers=fallback_cfg.triggers,
        health=health_obj,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        max_wait_s=fallback_cfg.max_wait_s,
        cooldown_s=fallback_cfg.cooldown_s,
        max_cooldown_s=fallback_cfg.max_cooldown_s,
        transport_factory=factory,
        retry_after_cap_s=retry_cfg.retry_after_cap_s,
    )
    return resilient


def _build_chain_target(
    entry: Any,
    *,
    primary_provider: str,
    primary_profile: Any,
    registry: Any,
    pconfig: ProvidersConfig,
    env_map: Mapping[str, str],
    factory: Callable[..., Any],
    timeout: Optional[float],
    api_key: Optional[str],
    now_fn: Optional[Callable[[], float]],
    retry_cfg: RetryConfig,
) -> Optional[ProviderTarget]:
    if isinstance(entry, ProviderTarget):
        return entry
    if isinstance(entry, Mapping):
        provider = str(entry.get("provider") or entry.get("name") or "")
        model = str(entry.get("model") or "")
        transport = entry.get("transport")
        keypool = entry.get("keypool") or entry.get("key_pool")
        profile_obj = entry.get("profile")
        if profile_obj is None:
            profile_obj = _resolve_profile(provider, registry, primary_profile)
        target_settings = entry.get("settings") or pconfig.provider(provider)
        if transport is None:
            initial = api_key if api_key else _first_env_key(
                provider, profile_obj, target_settings, env_map
            )
            transport = _make_transport(factory, profile_obj, api_key=initial, timeout=timeout)
        if keypool is None and provider:
            keypool = _build_pool(
                provider,
                profile_obj,
                target_settings,
                env_map,
                api_key=api_key,
                retry_after_cap_s=retry_cfg.retry_after_cap_s,
                now_fn=now_fn,
            )
        return ProviderTarget(
            provider=provider,
            model=model,
            transport=transport,
            keypool=keypool,
            profile=profile_obj,
            transport_factory=entry.get("transport_factory") or factory,
            timeout=entry.get("timeout", timeout),
        )
    transport: Any = None
    if isinstance(entry, FallbackTarget):
        provider = entry.provider
        model = entry.model
    elif isinstance(entry, (tuple, list)):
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
                transport_factory=factory,
                timeout=timeout,
            )
        provider = str(entry[0]) if len(entry) >= 1 else ""
        model = str(entry[1]) if len(entry) >= 2 else ""
        transport = entry[2] if len(entry) >= 3 else None
    elif hasattr(entry, "provider") and hasattr(entry, "model"):
        provider = str(getattr(entry, "provider"))
        model = str(getattr(entry, "model"))
        transport = getattr(entry, "transport", None)
    else:
        return None

    if not provider:
        return None
    profile_obj = _resolve_profile(provider, registry, primary_profile)
    target_settings = pconfig.provider(provider)
    if transport is None:
        initial = api_key if api_key else _first_env_key(
            provider, profile_obj, target_settings, env_map
        )
        transport = _make_transport(factory, profile_obj, api_key=initial, timeout=timeout)
    keypool = _build_pool(
        provider,
        profile_obj,
        target_settings,
        env_map,
        api_key=api_key,
        retry_after_cap_s=retry_cfg.retry_after_cap_s,
        now_fn=now_fn,
    )
    return ProviderTarget(
        provider=provider,
        model=model,
        transport=transport,
        keypool=keypool,
        profile=profile_obj,
        transport_factory=factory,
        timeout=timeout,
    )


#: Синоним для внешнего кода.
build_transport = build_provider_transport


__all__ = ["build_provider_transport", "build_transport"]
