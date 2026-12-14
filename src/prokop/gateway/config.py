"""Конфигурация гейтвея: платформы, токены из окружения, доступ.

Секция ``gateway`` профиля выключена по умолчанию: гейтвей — долгоживущий
процесс, который ходит в сеть и тратит токены модели, поэтому включает его
человек, а не умолчание. Разбор строгий:

- неизвестный ключ секции или платформы — ошибка конфигурации (опечатка
  ``platfroms`` иначе тихо оставила бы гейтвей выключенным);
- токен живёт только в переменной окружения (``token_env``), значение
  никогда не попадает ни в конфиг, ни в текст ошибки — только имя переменной;
- ``vk`` требует ``group_id``: без сообщества длинный опрос невозможен;
- ``allowed`` — белый список отправителей по платформе, ``allow_all`` —
  явное «разрешить всех».

Здесь только сборка объектов: запуск процесса и цикл опроса — в
:mod:`prokop.gateway.runtime`, подкоманда — в CLI.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.config import ConfigError
from prokop.gateway.adapters import PlatformAdapter
from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import DEFAULT_RESUME_PROMPT
from prokop.gateway.telegram import TelegramAdapter
from prokop.gateway.vk import VkAdapter

#: Поддерживаемые платформы (RU-стек).
PLATFORMS: tuple[str, ...] = ("telegram", "max", "vk")

#: Имена переменных окружения с токеном по умолчанию.
DEFAULT_TOKEN_ENV: dict[str, str] = {
    "telegram": "PROKOP_TELEGRAM_TOKEN",
    "max": "PROKOP_MAX_TOKEN",
    "vk": "PROKOP_VK_TOKEN",
}

#: Ключи секции ``gateway``.
SECTION_KEYS = frozenset(
    {
        "enabled",
        "require_mention",
        "turn_mode",
        "max_concurrent_turns",
        "drain_seconds",
        "poll_timeout",
        "resume_prompt",
        "allow_all",
        "platforms",
    }
)

#: Ключи описания одной платформы.
PLATFORM_KEYS = frozenset({"enabled", "token_env", "group_id", "allow_all", "allowed"})

#: Допустимые режимы поведения при сообщении во время активного хода.
TURN_MODES = frozenset({"interrupt", "queue"})

#: Значения, которые считаются «ложью» при разборе флага.
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "нет", "выкл", ""})

#: Умолчания рантайма.
DEFAULT_MAX_CONCURRENT_TURNS = 4
DEFAULT_DRAIN_SECONDS = 30.0
DEFAULT_POLL_TIMEOUT = 25


def _as_bool(value: Any, default: bool = False) -> bool:
    """Разобрать флаг из bool/строки/числа."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    return bool(value)


def _as_int(value: Any, *, name: str, minimum: int) -> int:
    """Разобрать целое с минимумом; иначе — ошибка конфигурации."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"gateway.{name}: ожидается целое число, получено {value!r}")
    if number < minimum:
        raise ConfigError(f"gateway.{name}: значение должно быть ≥ {minimum}")
    return number


def _as_seconds(value: Any, *, name: str) -> float:
    """Разобрать неотрицательное число секунд."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"gateway.{name}: ожидается число секунд, получено {value!r}")
    if number < 0:
        raise ConfigError(f"gateway.{name}: значение не может быть отрицательным")
    return number


def _as_user_list(value: Any, *, name: str) -> list[str]:
    """Разобрать список идентификаторов отправителей."""
    if value is None:
        return []
    if isinstance(value, str):
        raise ConfigError(
            f"gateway.{name}: ожидается список идентификаторов, получена строка"
        )
    if not isinstance(value, Iterable):
        raise ConfigError(f"gateway.{name}: ожидается список идентификаторов")
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            result.append(text)
    return result


@dataclass
class PlatformConfig:
    """Настройки одной платформы."""

    name: str
    enabled: bool = False
    #: Имя переменной окружения с токеном (значение в конфиг не пишется).
    token_env: str = ""
    #: Сообщество VK (для длинного опроса).
    group_id: Optional[int] = None
    #: Явное «разрешить всех» на этой платформе.
    allow_all: bool = False
    #: Белый список отправителей платформы.
    allowed: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, name: str, data: Any) -> PlatformConfig:
        """Разобрать описание платформы строго по ключам."""
        if not isinstance(data, dict):
            raise ConfigError(
                f"gateway.platforms.{name}: ожидается словарь, получено "
                f"{type(data).__name__}"
            )
        unknown = sorted(set(data) - PLATFORM_KEYS)
        if unknown:
            raise ConfigError(
                f"gateway.platforms.{name}: неизвестные ключи {', '.join(unknown)}"
            )

        token_env = str(data.get("token_env") or DEFAULT_TOKEN_ENV.get(name, "")).strip()
        if not token_env:
            raise ConfigError(
                f"gateway.platforms.{name}: не задан token_env (имя переменной окружения)"
            )

        group_id_raw = data.get("group_id")
        group_id: Optional[int] = None
        if group_id_raw is not None:
            try:
                group_id = int(group_id_raw)
            except (TypeError, ValueError):
                raise ConfigError(
                    f"gateway.platforms.{name}: group_id должен быть числом"
                )
            if group_id <= 0:
                raise ConfigError(
                    f"gateway.platforms.{name}: group_id должен быть положительным"
                )

        enabled = _as_bool(data.get("enabled"), False)
        if name == "vk" and enabled and group_id is None:
            raise ConfigError(
                "gateway.platforms.vk: для VK обязателен group_id (сообщество)"
            )

        return cls(
            name=name,
            enabled=enabled,
            token_env=token_env,
            group_id=group_id,
            allow_all=_as_bool(data.get("allow_all"), False),
            allowed=_as_user_list(data.get("allowed"), name=f"platforms.{name}.allowed"),
        )


@dataclass
class GatewayConfig:
    """Настройки гейтвея профиля."""

    enabled: bool = False
    require_mention: bool = True
    turn_mode: str = TurnMode.INTERRUPT.value
    max_concurrent_turns: int = DEFAULT_MAX_CONCURRENT_TURNS
    drain_seconds: float = DEFAULT_DRAIN_SECONDS
    poll_timeout: int = DEFAULT_POLL_TIMEOUT
    resume_prompt: str = DEFAULT_RESUME_PROMPT
    allow_all: bool = False
    platforms: dict[str, PlatformConfig] = field(default_factory=dict)

    def platform(self, name: str) -> Optional[PlatformConfig]:
        """Настройки платформы (``None``, если не описана)."""
        return self.platforms.get(name)

    def enabled_platforms(self) -> list[PlatformConfig]:
        """Включённые платформы в порядке объявления."""
        return [item for item in self.platforms.values() if item.enabled]

    def addressing_policy(self) -> AddressingPolicy:
        """Политика адресации для рантайма."""
        return AddressingPolicy(require_mention=self.require_mention)

    def session_guard(self) -> SessionGuard:
        """Защита сессии с режимом из конфигурации."""
        return SessionGuard(mode=TurnMode(self.turn_mode))

    def token_env_names(self) -> list[str]:
        """Имена переменных окружения с токенами включённых платформ."""
        return [item.token_env for item in self.enabled_platforms()]


def gateway_config_from_dict(data: Any) -> GatewayConfig:
    """Собрать конфигурацию гейтвея из секции ``gateway`` профиля."""
    if data is None:
        return GatewayConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция gateway должна быть словарём, получено "
            f"{type(data).__name__}"
        )

    unknown = sorted(set(data) - SECTION_KEYS)
    if unknown:
        raise ConfigError(f"gateway: неизвестные ключи {', '.join(unknown)}")

    turn_mode = str(data.get("turn_mode") or TurnMode.INTERRUPT.value).strip().lower()
    if turn_mode not in TURN_MODES:
        raise ConfigError(
            f"gateway.turn_mode: ожидается {' или '.join(sorted(TURN_MODES))}, "
            f"получено {turn_mode!r}"
        )

    resume_prompt = str(data.get("resume_prompt") or DEFAULT_RESUME_PROMPT).strip()
    if not resume_prompt:
        raise ConfigError("gateway.resume_prompt: текст продолжения не может быть пустым")

    platforms_raw = data.get("platforms")
    if platforms_raw is None:
        platforms_raw = {}
    if not isinstance(platforms_raw, dict):
        raise ConfigError(
            "gateway.platforms: ожидается словарь платформ "
            f"({', '.join(PLATFORMS)}), получено {type(platforms_raw).__name__}"
        )
    unknown_platforms = sorted(set(platforms_raw) - set(PLATFORMS))
    if unknown_platforms:
        raise ConfigError(
            "gateway.platforms: неизвестные платформы "
            f"{', '.join(unknown_platforms)}; поддерживаются {', '.join(PLATFORMS)}"
        )

    platforms = {
        name: PlatformConfig.from_dict(name, spec)
        for name, spec in platforms_raw.items()
    }

    return GatewayConfig(
        enabled=_as_bool(data.get("enabled"), False),
        require_mention=_as_bool(data.get("require_mention"), True),
        turn_mode=turn_mode,
        max_concurrent_turns=_as_int(
            data.get("max_concurrent_turns", DEFAULT_MAX_CONCURRENT_TURNS),
            name="max_concurrent_turns",
            minimum=1,
        ),
        drain_seconds=_as_seconds(
            data.get("drain_seconds", DEFAULT_DRAIN_SECONDS), name="drain_seconds"
        ),
        poll_timeout=_as_int(
            data.get("poll_timeout", DEFAULT_POLL_TIMEOUT),
            name="poll_timeout",
            minimum=1,
        ),
        resume_prompt=resume_prompt,
        allow_all=_as_bool(data.get("allow_all"), False),
        platforms=platforms,
    )


def _token_from_env(token_env: str, env: Mapping[str, str]) -> Optional[str]:
    """Значение токена из окружения (пустое считается отсутствующим)."""
    value = env.get(token_env)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def build_adapters(
    config: GatewayConfig,
    env: Optional[Mapping[str, str]] = None,
) -> list[PlatformAdapter]:
    """Собрать адаптеры включённых платформ.

    Токен читается только из окружения: нет переменной — ошибка конфигурации
    с именем переменной (значение в текст не попадает никогда).
    """
    if not config.enabled:
        return []
    source: Mapping[str, str] = os.environ if env is None else env

    adapters: list[PlatformAdapter] = []
    for platform in config.enabled_platforms():
        token = _token_from_env(platform.token_env, source)
        if token is None:
            raise ConfigError(
                f"gateway.platforms.{platform.name}: не задана переменная окружения "
                f"{platform.token_env} (токен хранится только в окружении)"
            )
        adapters.append(_make_adapter(platform, token))
    return adapters


def _make_adapter(platform: PlatformConfig, token: str) -> PlatformAdapter:
    """Адаптер платформы по настройкам (токен уже получен из окружения)."""
    if platform.name == "telegram":
        return TelegramAdapter(token)
    if platform.name == "max":
        return MaxAdapter(token)
    if platform.name == "vk":
        if platform.group_id is None:
            raise ConfigError(
                "gateway.platforms.vk: для VK обязателен group_id (сообщество)"
            )
        return VkAdapter(token, platform.group_id)
    raise ConfigError(f"gateway.platforms: неизвестная платформа {platform.name}")


def build_authorizer(config: GatewayConfig) -> SenderGate:
    """Собрать авторизацию отправителей по настройкам доступа.

    ``allow_all`` — глобальный флаг ядра, поэтому включение его на любой
    платформе открывает гейтвей целиком; ``allowed`` даёт точечные допуски
    по платформам.
    """
    gate = SenderGate(allow_all=config.allow_all)
    for platform in config.platforms.values():
        if platform.allow_all:
            gate.allow_all = True
        for user_id in platform.allowed:
            gate.grant(platform.name, user_id)
    return gate
