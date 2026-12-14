"""Конфигурация модельного роутера: строгий разбор секции ``router``.

Секция ``router`` выключена по умолчанию (``enabled: false``): поведение
0.10.0 и baseline гейта не меняются. Разбор строгий — любая опечатка или
неоднозначность даёт :class:`ConfigError` (код CLI 1), а не тихое умолчание:

- неизвестный ключ любого уровня (секция, модель, бюджет);
- неизвестный ``task_kind`` в ``routes`` или модель в ``routes`` не из ``models``;
- неизвестный провайдер, если передан реестр провайдеров;
- неполная или отрицательная пара цен (``input_per_1k``/``output_per_1k``);
- ``local`` в ``fallback_on`` (локальные ошибки не переключают модель);
- ``on_exhausted`` вне ``refuse|downgrade``;
- ``long_context_tokens <= 0``;
- ``enabled: true`` требует непустые ``models`` и ``routes.text``.

Цена модели — число в единицах ``input_per_1k``/``output_per_1k`` без валюты;
отсутствие пары цен — ``None`` (неизвестно), а не ``0``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.config import ConfigError
from prokop.loop.errors import ErrorKind
from prokop.routing.classifier import TASK_KINDS

#: Ключи секции ``router``.
SECTION_KEYS = frozenset(
    {
        "enabled",
        "long_context_tokens",
        "fallback_on",
        "models",
        "routes",
        "budget",
    }
)

#: Ключи описания одной модели.
MODEL_KEYS = frozenset(
    {
        "provider",
        "context_length",
        "vision",
        "input_per_1k",
        "output_per_1k",
        "max_tokens",
        "temperature",
        "reasoning_effort",
    }
)

#: Ключи секции ``budget``.
BUDGET_KEYS = frozenset({"session_limit", "daily_limit", "on_exhausted"})

#: Политики поведения при исчерпанном бюджете.
ON_EXHAUSTED_MODES = frozenset({"refuse", "downgrade"})

#: Значения ``fallback_on``: всё, кроме локальных ошибок.
FALLBACK_KINDS: tuple[str, ...] = tuple(
    kind.value for kind in ErrorKind if kind.value != "local"
)

#: Умолчания секции.
DEFAULT_LONG_CONTEXT_TOKENS = 24000
DEFAULT_FALLBACK_ON: tuple[str, ...] = ("transient", "billing")
DEFAULT_ON_EXHAUSTED = "refuse"

#: Строки, которые считаются «ложью» при разборе флага.
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "нет", "выкл", ""})


def _as_bool(value: Any, *, name: str, default: bool = False) -> bool:
    """Разобрать флаг из bool/строки/числа; ``None`` — умолчание."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    if isinstance(value, (int, float)):
        return bool(value)
    raise ConfigError(f"router.{name}: ожидается флаг (true/false), получено {value!r}")


def _as_positive_int(value: Any, *, name: str, default: Optional[int] = None) -> Optional[int]:
    """Положительное целое; ``None`` — умолчание (если задано), иначе ошибка."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"router.{name}: ожидается целое число, получено {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(f"router.{name}: ожидается целое число, получено {value!r}")
        number = int(value)
    else:
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ConfigError(f"router.{name}: ожидается целое число, получено {value!r}")
    if number <= 0:
        raise ConfigError(f"router.{name}: значение должно быть > 0, получено {number}")
    return number


def _as_price(value: Any, *, name: str) -> float:
    """Неотрицательное конечное число (единицы тарифа)."""
    if isinstance(value, bool):
        raise ConfigError(f"router.{name}: ожидается число, получено {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"router.{name}: ожидается число, получено {value!r}")
    if not math.isfinite(number):
        raise ConfigError(f"router.{name}: ожидается конечное число, получено {value!r}")
    if number < 0:
        raise ConfigError(f"router.{name}: цена не может быть отрицательной")
    return number


def _as_limit(value: Any, *, name: str) -> Optional[float]:
    """Лимит бюджета: ``None`` или число > 0."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigError(f"router.budget.{name}: ожидается число > 0 или null, получено {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"router.budget.{name}: ожидается число > 0 или null, получено {value!r}")
    if not math.isfinite(number):
        raise ConfigError(f"router.budget.{name}: ожидается конечное число")
    if number <= 0:
        raise ConfigError(f"router.budget.{name}: значение должно быть > 0, получено {number}")
    return number


@dataclass(frozen=True)
class ModelSpecConfig:
    """Описание модели в каталоге ``router.models``."""

    name: str
    provider: str
    context_length: Optional[int] = None
    vision: bool = False
    input_per_1k: Optional[float] = None
    output_per_1k: Optional[float] = None
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    reasoning_effort: Optional[str] = None

    @classmethod
    def from_dict(
        cls,
        name: str,
        data: Any,
        *,
        registry: Any = None,
    ) -> "ModelSpecConfig":
        """Разобрать описание модели строго по ключам."""
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"router.models: имя модели должно быть непустой строкой: {name!r}")
        model_name = name.strip()
        if not isinstance(data, dict):
            raise ConfigError(
                f"router.models.{model_name}: ожидается словарь, получено {type(data).__name__}"
            )
        unknown = sorted(set(data) - MODEL_KEYS)
        if unknown:
            raise ConfigError(
                f"router.models.{model_name}: неизвестные ключи {', '.join(unknown)}"
            )

        provider_raw = data.get("provider")
        if not isinstance(provider_raw, str) or not provider_raw.strip():
            raise ConfigError(
                f"router.models.{model_name}.provider: обязательное поле "
                "(имя или псевдоним провайдера)"
            )
        provider = provider_raw.strip()
        if registry is not None and registry.get(provider) is None:
            raise ConfigError(
                f"router.models.{model_name}.provider: неизвестный провайдер {provider!r}"
            )

        context_length = _as_positive_int(
            data.get("context_length"),
            name=f"models.{model_name}.context_length",
            default=None,
        )
        max_tokens = _as_positive_int(
            data.get("max_tokens"),
            name=f"models.{model_name}.max_tokens",
            default=None,
        )

        in_raw = data.get("input_per_1k")
        out_raw = data.get("output_per_1k")
        if (in_raw is None) != (out_raw is None):
            raise ConfigError(
                f"router.models.{model_name}: задана только одна цена из пары "
                "input_per_1k/output_per_1k — нужны обе или ни одной"
            )
        if in_raw is None:
            input_per_1k: Optional[float] = None
            output_per_1k: Optional[float] = None
        else:
            input_per_1k = _as_price(in_raw, name=f"models.{model_name}.input_per_1k")
            output_per_1k = _as_price(out_raw, name=f"models.{model_name}.output_per_1k")

        temperature_raw = data.get("temperature")
        temperature: Optional[float] = None
        if temperature_raw is not None:
            if isinstance(temperature_raw, bool):
                raise ConfigError(
                    f"router.models.{model_name}.temperature: ожидается число, "
                    f"получено {temperature_raw!r}"
                )
            try:
                temperature = float(temperature_raw)
            except (TypeError, ValueError):
                raise ConfigError(
                    f"router.models.{model_name}.temperature: ожидается число, "
                    f"получено {temperature_raw!r}"
                )
            if not math.isfinite(temperature):
                raise ConfigError(
                    f"router.models.{model_name}.temperature: ожидается конечное число"
                )

        effort_raw = data.get("reasoning_effort")
        reasoning_effort: Optional[str] = None
        if effort_raw is not None:
            if not isinstance(effort_raw, str):
                raise ConfigError(
                    f"router.models.{model_name}.reasoning_effort: ожидается строка или null"
                )
            reasoning_effort = effort_raw.strip() or None

        return cls(
            name=model_name,
            provider=provider,
            context_length=context_length,
            vision=_as_bool(
                data.get("vision"), name=f"models.{model_name}.vision", default=False
            ),
            input_per_1k=input_per_1k,
            output_per_1k=output_per_1k,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )


@dataclass(frozen=True)
class BudgetConfig:
    """Лимиты расхода роутера в единицах тарифа."""

    session_limit: Optional[float] = None
    daily_limit: Optional[float] = None
    on_exhausted: str = DEFAULT_ON_EXHAUSTED

    @property
    def active(self) -> bool:
        """Активен ли бюджет (задан хотя бы один лимит)."""
        return self.session_limit is not None or self.daily_limit is not None

    @classmethod
    def from_dict(cls, data: Any) -> "BudgetConfig":
        """Разобрать секцию ``router.budget`` строго по ключам."""
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ConfigError(
                f"router.budget: ожидается словарь, получено {type(data).__name__}"
            )
        unknown = sorted(set(data) - BUDGET_KEYS)
        if unknown:
            raise ConfigError(f"router.budget: неизвестные ключи {', '.join(unknown)}")
        session_limit = _as_limit(data.get("session_limit"), name="session_limit")
        daily_limit = _as_limit(data.get("daily_limit"), name="daily_limit")
        mode_raw = data.get("on_exhausted", DEFAULT_ON_EXHAUSTED)
        if mode_raw is None:
            mode_raw = DEFAULT_ON_EXHAUSTED
        if not isinstance(mode_raw, str):
            raise ConfigError(
                "router.budget.on_exhausted: ожидается refuse или downgrade, "
                f"получено {mode_raw!r}"
            )
        mode = mode_raw.strip().lower()
        if mode not in ON_EXHAUSTED_MODES:
            raise ConfigError(
                "router.budget.on_exhausted: ожидается refuse или downgrade, "
                f"получено {mode!r}"
            )
        return cls(
            session_limit=session_limit,
            daily_limit=daily_limit,
            on_exhausted=mode,
        )


@dataclass
class RouterConfig:
    """Настройки модельного роутера профиля."""

    enabled: bool = False
    long_context_tokens: int = DEFAULT_LONG_CONTEXT_TOKENS
    fallback_on: tuple[str, ...] = DEFAULT_FALLBACK_ON
    models: dict[str, ModelSpecConfig] = field(default_factory=dict)
    routes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    budget: BudgetConfig = field(default_factory=BudgetConfig)

    def spec(self, model: str) -> Optional[ModelSpecConfig]:
        """Описание модели по имени (``None``, если не описана)."""
        return self.models.get(model)

    def chain(self, task_kind: str) -> tuple[str, ...]:
        """Цепочка моделей для вида задачи (``routes[kind]`` или ``routes.text``)."""
        return self.routes.get(task_kind) or self.routes.get("text", ())


def _parse_models(data: Any, *, registry: Any = None) -> dict[str, ModelSpecConfig]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"router.models: ожидается словарь моделей, получено {type(data).__name__}"
        )
    return {
        name.strip(): ModelSpecConfig.from_dict(name, spec, registry=registry)
        for name, spec in data.items()
    }


def _parse_routes(data: Any, *, models: Mapping[str, ModelSpecConfig]) -> dict[str, tuple[str, ...]]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"router.routes: ожидается словарь маршрутов, получено {type(data).__name__}"
        )
    routes: dict[str, tuple[str, ...]] = {}
    for kind, chain_raw in data.items():
        if not isinstance(kind, str) or kind not in TASK_KINDS:
            raise ConfigError(
                f"router.routes: неизвестный вид задачи {kind!r}; "
                f"допустимы {', '.join(TASK_KINDS)}"
            )
        if not isinstance(chain_raw, (list, tuple)):
            raise ConfigError(
                f"router.routes.{kind}: ожидается список моделей, "
                f"получено {type(chain_raw).__name__}"
            )
        if not chain_raw:
            raise ConfigError(f"router.routes.{kind}: цепочка моделей не может быть пустой")
        chain: list[str] = []
        for item in chain_raw:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(
                    f"router.routes.{kind}: имя модели должно быть непустой строкой, "
                    f"получено {item!r}"
                )
            model_name = item.strip()
            if model_name not in models:
                raise ConfigError(
                    f"router.routes.{kind}: модель {model_name!r} отсутствует в router.models"
                )
            chain.append(model_name)
        routes[kind] = tuple(chain)
    return routes


def _parse_fallback_on(data: Any) -> tuple[str, ...]:
    if data is None:
        return DEFAULT_FALLBACK_ON
    if isinstance(data, str) or not isinstance(data, (list, tuple, set)):
        raise ConfigError(
            "router.fallback_on: ожидается список классов ошибок "
            f"({', '.join(FALLBACK_KINDS)}), получено {type(data).__name__}"
        )
    result: list[str] = []
    for item in data:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"router.fallback_on: ожидается имя класса ошибки, получено {item!r}"
            )
        kind = item.strip().lower()
        if kind == "local":
            raise ConfigError(
                "router.fallback_on: класс ошибки local запрещён (локальные ошибки "
                "не переключают модель)"
            )
        if kind not in FALLBACK_KINDS:
            raise ConfigError(
                f"router.fallback_on: неизвестный класс ошибки {kind!r}; "
                f"допустимы {', '.join(FALLBACK_KINDS)}"
            )
        if kind not in result:
            result.append(kind)
    return tuple(result)


def router_config_from_dict(data: Any, registry: Any = None) -> RouterConfig:
    """Собрать :class:`RouterConfig` из секции ``router`` профиля.

    ``None`` или ``{}`` — выключенный роутер со значениями по умолчанию.
    Любая неверная форма или значение — :class:`ConfigError`.
    """
    if data is None:
        return RouterConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция router должна быть словарём, получено "
            f"{type(data).__name__}: задайте router: {{enabled: true, models: ..., routes: ...}}"
        )
    unknown = sorted(set(data) - SECTION_KEYS)
    if unknown:
        raise ConfigError(f"router: неизвестные ключи {', '.join(unknown)}")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=False)
    long_context_tokens = _as_positive_int(
        data.get("long_context_tokens"),
        name="long_context_tokens",
        default=DEFAULT_LONG_CONTEXT_TOKENS,
    )
    assert long_context_tokens is not None  # default задан
    fallback_on = _parse_fallback_on(data.get("fallback_on"))
    models = _parse_models(data.get("models"), registry=registry)
    routes = _parse_routes(data.get("routes"), models=models)
    budget = BudgetConfig.from_dict(data.get("budget"))

    if enabled:
        if not models:
            raise ConfigError(
                "router.enabled: true требует непустой каталог router.models"
            )
        if not routes.get("text"):
            raise ConfigError(
                "router.enabled: true требует маршрут router.routes.text"
            )

    return RouterConfig(
        enabled=enabled,
        long_context_tokens=long_context_tokens,
        fallback_on=fallback_on,
        models=models,
        routes=routes,
        budget=budget,
    )
