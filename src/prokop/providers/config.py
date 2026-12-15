"""Конфигурация устойчивости провайдеров (секция ``providers``).

Разбор строгий: любая опечатка, неверная форма или недопустимое значение дают
:class:`prokop.config.ConfigError` (код CLI 1), а не тихое умолчание. Без
секции ``providers`` действуют значения, сохраняющие поведение 0.13.0:
повторы 3 попытки, бэкофф 1→30 с, потолок ``Retry-After`` 60 с, пустая
фолбэк-цепочка, кулдауны 60→600 с и общий потолок ожидания 120 с.

Схема секции::

    providers:
      retry:
        max_attempts: 3
        base_s: 1.0
        cap_s: 30.0
        retry_after_cap_s: 60.0
      deepseek:
        keys: [env:DEEPSEEK_API_KEY_2]   # ссылки на env; без env: — имя env
        env_vars: [DEEPSEEK_API_KEY]
        key_strategy: fill_first         # fill_first | round_robin
      fallback:
        chain:
          - {provider: deepseek-alt, model: deepseek-v4-flash}
        triggers: [rate_limit, transient, network, auth]
        cooldown_s: 60
        max_cooldown_s: 600
        max_wait_s: 120

Ключи в конфиге не хранятся: ``keys`` и ``env_vars`` содержат только имена
переменных окружения. ``keys`` принимает ссылки ``env:ИМЯ`` (префикс
снимается) и голые имена переменных; значение, похожее на секрет (например,
``sk-...``), отклоняется. ``triggers`` не может содержать ``invalid`` и
``context`` — эти категории не переключают провайдера.

Взаимодействие с роутером: при ``router.enabled: true`` без явных
``--provider/--model`` переключением владеет ``RoutedTransport``, а
``providers.fallback`` игнорируется (doctor предупреждает); при явных флагах
роутер обходится и применяется ``providers.fallback``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.config import ConfigError
from prokop.providers.errors import CATEGORIES, DEFAULT_FALLBACK_TRIGGERS

#: Умолчания политики ретраев (поведение 0.13.0).
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_S = 1.0
DEFAULT_CAP_S = 30.0
DEFAULT_RETRY_AFTER_CAP_S = 60.0

#: Умолчания фолбэк-цепочки и здоровья.
DEFAULT_COOLDOWN_S = 60.0
DEFAULT_MAX_COOLDOWN_S = 600.0
DEFAULT_MAX_WAIT_S = 120.0

#: Стратегии пула ключей.
KEY_STRATEGIES = ("fill_first", "round_robin")
DEFAULT_KEY_STRATEGY = "fill_first"

#: Ключи верхнего уровня секции ``providers``, не являющиеся именем провайдера.
RESERVED_SECTION_KEYS = frozenset({"retry", "fallback"})

#: Ключи секции ``providers.retry``.
RETRY_KEYS = frozenset({"max_attempts", "base_s", "cap_s", "retry_after_cap_s"})

#: Ключи секции ``providers.fallback``.
FALLBACK_KEYS = frozenset(
    {"chain", "triggers", "cooldown_s", "max_cooldown_s", "max_wait_s"}
)

#: Ключи элемента ``providers.fallback.chain``.
FALLBACK_TARGET_KEYS = frozenset({"provider", "model"})

#: Ключи настроек одного провайдера.
PROVIDER_KEYS = frozenset({"keys", "env_vars", "key_strategy"})

#: Категории, запрещённые в ``providers.fallback.triggers``.
NON_FALLBACK_TRIGGERS = frozenset(CATEGORIES) - set(DEFAULT_FALLBACK_TRIGGERS)

#: Имя переменной окружения: буквы, цифры, подчёркивание.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_TRIGGER_ALLOWED = tuple(DEFAULT_FALLBACK_TRIGGERS)


def _as_number(
    value: Any,
    *,
    name: str,
    default: Optional[float] = None,
    minimum: Optional[float] = None,
    allow_zero: bool = False,
) -> float:
    """Строгое конечное число (без bool); ``None`` — умолчание."""
    if value is None:
        if default is None:
            raise ConfigError(f"{name}: ожидается число")
        return default
    if isinstance(value, bool):
        raise ConfigError(f"{name}: ожидается число, получено {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: ожидается число, получено {value!r}")
    if not math.isfinite(number):
        raise ConfigError(f"{name}: ожидается конечное число, получено {value!r}")
    if allow_zero:
        if number < 0:
            raise ConfigError(f"{name}: значение должно быть >= 0, получено {value!r}")
    elif number <= 0:
        raise ConfigError(f"{name}: значение должно быть > 0, получено {value!r}")
    if minimum is not None and number < minimum:
        raise ConfigError(f"{name}: значение должно быть >= {minimum:g}, получено {value!r}")
    return number


def _as_max_attempts(value: Any) -> int:
    if value is None:
        return DEFAULT_MAX_ATTEMPTS
    if isinstance(value, bool):
        raise ConfigError(f"providers.retry.max_attempts: ожидается целое число, получено {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"providers.retry.max_attempts: ожидается целое число, получено {value!r}")
    if isinstance(value, float) and not float(value).is_integer():
        raise ConfigError(
            f"providers.retry.max_attempts: ожидается целое число, получено {value!r}"
        )
    if number < 1:
        raise ConfigError(
            f"providers.retry.max_attempts: значение должно быть >= 1, получено {value!r}"
        )
    return number


def _parse_retry(data: Any) -> "RetryConfig":
    if data is None:
        return RetryConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            f"providers.retry: ожидается словарь, получено {type(data).__name__}"
        )
    unknown = sorted(set(data) - RETRY_KEYS)
    if unknown:
        raise ConfigError(f"providers.retry: неизвестные ключи {', '.join(unknown)}")
    return RetryConfig(
        max_attempts=_as_max_attempts(data.get("max_attempts")),
        base_s=_as_number(
            data.get("base_s"), name="providers.retry.base_s", default=DEFAULT_BASE_S
        ),
        cap_s=_as_number(
            data.get("cap_s"), name="providers.retry.cap_s", default=DEFAULT_CAP_S
        ),
        retry_after_cap_s=_as_number(
            data.get("retry_after_cap_s"),
            name="providers.retry.retry_after_cap_s",
            default=DEFAULT_RETRY_AFTER_CAP_S,
        ),
    )


def _parse_chain(data: Any) -> tuple["FallbackTarget", ...]:
    if data is None:
        return ()
    if not isinstance(data, (list, tuple)):
        raise ConfigError(
            "providers.fallback.chain: ожидается список пар provider/model, "
            f"получено {type(data).__name__}"
        )
    chain: list[FallbackTarget] = []
    for index, item in enumerate(data):
        prefix = f"providers.fallback.chain[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(
                f"{prefix}: ожидается словарь {{provider, model}}, "
                f"получено {type(item).__name__}"
            )
        unknown = sorted(set(item) - FALLBACK_TARGET_KEYS)
        if unknown:
            raise ConfigError(f"{prefix}: неизвестные ключи {', '.join(unknown)}")
        provider_raw = item.get("provider")
        model_raw = item.get("model")
        if not isinstance(provider_raw, str) or not provider_raw.strip():
            raise ConfigError(f"{prefix}.provider: ожидается непустая строка")
        if not isinstance(model_raw, str) or not model_raw.strip():
            raise ConfigError(f"{prefix}.model: ожидается непустая строка")
        chain.append(
            FallbackTarget(
                provider=provider_raw.strip(),
                model=model_raw.strip(),
            )
        )
    return tuple(chain)


def _parse_triggers(data: Any) -> tuple[str, ...]:
    if data is None:
        return DEFAULT_FALLBACK_TRIGGERS
    if isinstance(data, str) or not isinstance(data, (list, tuple, set)):
        raise ConfigError(
            "providers.fallback.triggers: ожидается список категорий "
            f"({', '.join(_TRIGGER_ALLOWED)}), получено {type(data).__name__}"
        )
    result: list[str] = []
    for item in data:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"providers.fallback.triggers: ожидается имя категории, получено {item!r}"
            )
        trigger = item.strip().lower()
        if trigger in NON_FALLBACK_TRIGGERS:
            raise ConfigError(
                f"providers.fallback.triggers: категория {trigger!r} запрещена "
                "(не переключает провайдера)"
            )
        if trigger not in _TRIGGER_ALLOWED:
            raise ConfigError(
                f"providers.fallback.triggers: неизвестная категория {trigger!r}; "
                f"допустимы {', '.join(_TRIGGER_ALLOWED)}"
            )
        if trigger not in result:
            result.append(trigger)
    return tuple(result)


def _parse_fallback(data: Any) -> "FallbackConfig":
    if data is None:
        return FallbackConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            f"providers.fallback: ожидается словарь, получено {type(data).__name__}"
        )
    unknown = sorted(set(data) - FALLBACK_KEYS)
    if unknown:
        raise ConfigError(f"providers.fallback: неизвестные ключи {', '.join(unknown)}")
    chain = _parse_chain(data.get("chain"))
    triggers = _parse_triggers(data.get("triggers"))
    cooldown_s = _as_number(
        data.get("cooldown_s"),
        name="providers.fallback.cooldown_s",
        default=DEFAULT_COOLDOWN_S,
        allow_zero=True,
    )
    max_cooldown_s = _as_number(
        data.get("max_cooldown_s"),
        name="providers.fallback.max_cooldown_s",
        default=DEFAULT_MAX_COOLDOWN_S,
        allow_zero=True,
    )
    max_wait_s = _as_number(
        data.get("max_wait_s"),
        name="providers.fallback.max_wait_s",
        default=DEFAULT_MAX_WAIT_S,
        allow_zero=True,
    )
    if max_cooldown_s < cooldown_s:
        raise ConfigError(
            "providers.fallback.max_cooldown_s: не может быть меньше cooldown_s "
            f"({max_cooldown_s:g} < {cooldown_s:g})"
        )
    return FallbackConfig(
        chain=chain,
        triggers=triggers,
        cooldown_s=cooldown_s,
        max_cooldown_s=max_cooldown_s,
        max_wait_s=max_wait_s,
    )


def _normalize_key_reference(value: Any, *, path: str) -> str:
    """Привести ссылку ``env:ИМЯ`` (или голое имя env) к имени переменной."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: ожидается ссылка env:ИМЯ или имя переменной окружения")
    text = value.strip()
    if text.lower().startswith("env:"):
        name = text[4:].strip()
        if not name:
            raise ConfigError(f"{path}: после env: ожидается имя переменной окружения")
    else:
        name = text
    if not _ENV_NAME_RE.fullmatch(name):
        raise ConfigError(
            f"{path}: ожидается имя переменной окружения (буквы, цифры, "
            "подчёркивание) или ссылка env:ИМЯ; значения секретов в конфиге не хранятся"
        )
    return name


def _parse_env_names(value: Any, *, path: str, allow_env_prefix: bool) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ConfigError(
            f"{path}: ожидается список имён переменных окружения, "
            f"получено {type(value).__name__}"
        )
    result: list[str] = []
    for index, item in enumerate(value):
        item_path = f"{path}[{index}]"
        if allow_env_prefix:
            name = _normalize_key_reference(item, path=item_path)
        else:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"{item_path}: ожидается имя переменной окружения")
            name = item.strip()
            if not _ENV_NAME_RE.fullmatch(name):
                raise ConfigError(
                    f"{item_path}: ожидается имя переменной окружения "
                    "(буквы, цифры, подчёркивание)"
                )
        if name not in result:
            result.append(name)
    return tuple(result)


def _parse_provider_settings(name: str, data: Any) -> "ProviderSettings":
    prefix = f"providers.{name}"
    if not isinstance(data, dict):
        raise ConfigError(
            f"{prefix}: ожидается словарь, получено {type(data).__name__}"
        )
    unknown = sorted(set(data) - PROVIDER_KEYS)
    if unknown:
        raise ConfigError(f"{prefix}: неизвестные ключи {', '.join(unknown)}")
    keys = _parse_env_names(data.get("keys"), path=f"{prefix}.keys", allow_env_prefix=True)
    env_vars = _parse_env_names(
        data.get("env_vars"), path=f"{prefix}.env_vars", allow_env_prefix=False
    )
    strategy_raw = data.get("key_strategy", DEFAULT_KEY_STRATEGY)
    if strategy_raw is None:
        strategy_raw = DEFAULT_KEY_STRATEGY
    if not isinstance(strategy_raw, str):
        raise ConfigError(
            f"{prefix}.key_strategy: ожидается fill_first или round_robin, "
            f"получено {strategy_raw!r}"
        )
    strategy = strategy_raw.strip().lower()
    if strategy not in KEY_STRATEGIES:
        raise ConfigError(
            f"{prefix}.key_strategy: ожидается fill_first или round_robin, "
            f"получено {strategy_raw!r}"
        )
    return ProviderSettings(keys=keys, env_vars=env_vars, key_strategy=strategy)


@dataclass(frozen=True)
class RetryConfig:
    """Политика ретраев одного вызова модели."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_s: float = DEFAULT_BASE_S
    cap_s: float = DEFAULT_CAP_S
    retry_after_cap_s: float = DEFAULT_RETRY_AFTER_CAP_S


@dataclass(frozen=True)
class FallbackTarget:
    """Запасная пара провайдер/модель в цепочке фолбэка."""

    provider: str
    model: str


@dataclass(frozen=True)
class FallbackConfig:
    """Фолбэк-цепочка, триггеры, кулдауны и потолок ожидания."""

    chain: tuple[FallbackTarget, ...] = ()
    triggers: tuple[str, ...] = DEFAULT_FALLBACK_TRIGGERS
    cooldown_s: float = DEFAULT_COOLDOWN_S
    max_cooldown_s: float = DEFAULT_MAX_COOLDOWN_S
    max_wait_s: float = DEFAULT_MAX_WAIT_S


@dataclass(frozen=True)
class ProviderSettings:
    """Настройки пула ключей одного провайдера.

    ``keys`` — имена переменных окружения из ссылок ``env:ИМЯ`` (префикс
    ``env:`` снимается при разборе), ``env_vars`` — имена переменных из
    существующего поля профиля. ``key_names`` объединяет оба списка без
    повторов в порядке ``env_vars`` → ``keys``.
    """

    keys: tuple[str, ...] = ()
    env_vars: tuple[str, ...] = ()
    key_strategy: str = DEFAULT_KEY_STRATEGY

    @property
    def key_names(self) -> tuple[str, ...]:
        """Все имена переменных окружения пула без повторов."""
        result: list[str] = []
        for name in (*self.env_vars, *self.keys):
            if name not in result:
                result.append(name)
        return tuple(result)


@dataclass(frozen=True)
class ProvidersConfig:
    """Разобранная секция ``providers`` профиля."""

    retry: RetryConfig = field(default_factory=RetryConfig)
    fallback: FallbackConfig = field(default_factory=FallbackConfig)
    providers: dict[str, ProviderSettings] = field(default_factory=dict)

    def provider(self, name: str) -> ProviderSettings:
        """Настройки провайдера по имени; отсутствие — умолчания."""
        return self.providers.get(name) or ProviderSettings()


def providers_config_from_dict(data: Any) -> ProvidersConfig:
    """Собрать :class:`ProvidersConfig` из секции ``providers`` профиля.

    ``None`` или ``{}`` дают значения по умолчанию (поведение 0.13.0).
    Любая неверная форма, неизвестный ключ или значение — :class:`ConfigError`.
    """
    if data is None:
        return ProvidersConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция providers должна быть словарём, получено "
            f"{type(data).__name__}: задайте providers: {{retry: ..., fallback: ..., <имя>: ...}}"
        )
    retry = _parse_retry(data.get("retry"))
    fallback = _parse_fallback(data.get("fallback"))
    providers: dict[str, ProviderSettings] = {}
    for raw_name, spec in data.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(
                f"providers: имя провайдера должно быть непустой строкой, получено {raw_name!r}"
            )
        name = raw_name.strip()
        if name in RESERVED_SECTION_KEYS:
            continue
        providers[name] = _parse_provider_settings(name, spec)
    return ProvidersConfig(retry=retry, fallback=fallback, providers=providers)
