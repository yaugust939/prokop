"""Схема конфигурации профиля.

Ключи соответствуют спецификации ``specs/memory`` и ``specs/providers``:
``model.*`` — основная модель, ``memory.provider`` — постоянная память,
``toolsets.*`` — наборы инструментов, ``auxiliary.*`` — вспомогательные модели
(компрессия, зрение, заголовки, поиск по сессиям, переписывание запросов памяти),
``subagents.*`` — делегирование (по умолчанию выключено), ``gates.*`` — паузы на
подтверждение (по умолчанию выключены), ``runs.*`` — журнал прогонов,
``backends.*`` — терминальный бэкенд (по умолчанию локальный),
``providers.*`` — пул ключей и фолбэк, ``trace.*`` — трасса хода (opt-in),
``hooks.*`` — наблюдатели жизненного цикла, ``tasks.*`` — Task Engine
(очередь задач, opt-in).

Секция ``backends`` проверяется формой, а не только содержимым: скаляр или
список вместо словаря — ошибка конфигурации (:class:`ConfigError`), потому что
молчаливое превращение в пустую секцию исполнило бы команды на хосте.

Запись на диск — атомарная (временный файл + ``os.replace``).
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import yaml

if TYPE_CHECKING:  # секция субагентов импортируется лениво, чтобы не ловить цикл
    from prokop.subagents.config import SubagentsConfig

CONFIG_FILENAME = "config.yaml"


class ConfigError(ValueError):
    """Секция конфигурации задана неверной формы.

    Это ошибка пользователя (кода ``1`` на уровне CLI), а не сбой исполнения:
    конфигурация обязана быть исправлена, а не «доисправлена» умолчаниями.
    """

#: Задачи вспомогательных моделей.
AUXILIARY_TASKS = (
    "compression",
    "vision",
    "titles",
    "session_search",
    "memory_query_rewrite",
    "embeddings",
)

#: Канонические уровни размышления модели (``reasoning_effort``).
REASONING_EFFORTS = ("low", "medium", "high")

#: Значения, которые считаются «истиной» при разборе строковых флагов.
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "да", "вкл"})


def normalize_reasoning_effort(value: Any, *, label: str) -> Optional[str]:
    """Нормализовать уровень размышления; мусор — :class:`ConfigError`.

    ``None`` и пустая строка (в том числе из пробелов) означают «не задан» —
    ``None``. Строка приводится к ``strip().lower()``; допустимы только
    :data:`REASONING_EFFORTS`. Ошибка называет путь настройки ``label``.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(
            f"{label}: ожидается строка ({', '.join(REASONING_EFFORTS)}) "
            f"или null, получено {type(value).__name__}"
        )
    text = value.strip().lower()
    if not text:
        return None
    if text not in REASONING_EFFORTS:
        raise ConfigError(
            f"{label}: неизвестный уровень размышления {value!r}; "
            f"допустимы {', '.join(REASONING_EFFORTS)}"
        )
    return text


def _default_subagents() -> "SubagentsConfig":
    """Секция субагентов по умолчанию (ленивый импорт против цикла пакетов)."""
    from prokop.subagents.config import SubagentsConfig

    return SubagentsConfig()


def _parse_subagents(data: Any) -> "SubagentsConfig":
    """Разобрать секцию субагентов из словаря конфигурации."""
    from prokop.subagents.config import SubagentsConfig

    return SubagentsConfig.from_dict(data)


def _parse_backends(data: Any) -> dict[str, Any]:
    """Разобрать секцию терминальных бэкендов.

    Отсутствие секции — локальный бэкенд по умолчанию (пустой словарь). Любая
    другая форма, кроме словаря, — ошибка конфигурации: ``backends: docker``
    скаляром раньше превращалось в пустую секцию и исполняло команды на хосте,
    хотя профиль явно просил контейнер.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция backends должна быть словарём, получено "
            f"{type(data).__name__}: задайте backends: {{type: local|docker|ssh}}"
        )
    return dict(data)


def _parse_gateway(data: Any) -> dict[str, Any]:
    """Разобрать секцию гейтвея (``gateway``).

    Отсутствие секции — выключенный гейтвей (пустой словарь): это долгоживущий
    процесс, который ходит в сеть и тратит токены модели, поэтому включается
    явно. Любая другая форма, кроме словаря, — ошибка конфигурации: скаляр
    молча включил бы опрос платформ. Строгая проверка ключей — в
    :mod:`prokop.gateway.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция gateway должна быть словарём, получено "
            f"{type(data).__name__}: задайте gateway: {{enabled: true, platforms: ...}}"
        )
    return dict(data)


def _parse_voice(data: Any) -> dict[str, Any]:
    """Разобрать секцию голосового контура (``voice``).

    Отсутствие секции — выключенный голос (пустой словарь): обращение к
    микрофону, STT/TTS-движкам и сети включается человеком явно. Любая
    другая форма, кроме словаря, — ошибка конфигурации: скаляр молча
    оставил бы голос выключенным. Строгий разбор ключей и движков — в
    :mod:`prokop.voice.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция voice должна быть словарём, получено "
            f"{type(data).__name__}: задайте voice: {{enabled: true, stt: ..., tts: ...}}"
        )
    return dict(data)


def _parse_router(data: Any) -> dict[str, Any]:
    """Разобрать секцию модельного роутера (``router``).

    Отсутствие секции — выключенный роутер (пустой словарь): поведение 0.10.0
    и baseline гейта сохраняются. Любая другая форма, кроме словаря, — ошибка
    конфигурации: скаляр молча оставил бы роутер выключенным или, наоборот,
    включил бы его. Строгий разбор ключей — в :mod:`prokop.routing.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция router должна быть словарём, получено "
            f"{type(data).__name__}: задайте router: {{enabled: true, models: ..., routes: ...}}"
        )
    return dict(data)


def _parse_providers(data: Any) -> dict[str, Any]:
    """Разобрать секцию провайдеров (``providers``).

    Отсутствие секции — поведение 0.13.0 (пустой словарь): пул ключей, ретраи
    и фолбэк по умолчанию не меняют запросы. Любая другая форма, кроме
    словаря, — ошибка конфигурации. Строгий разбор — в
    :mod:`prokop.providers.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция providers должна быть словарём, получено "
            f"{type(data).__name__}: задайте providers: {{retry: ..., fallback: ..., <имя>: ...}}"
        )
    return dict(data)


def _parse_trace(data: Any) -> dict[str, Any]:
    """Разобрать секцию трассы (``trace``).

    Отсутствие секции — трасса выключена (пустой словарь), каталог ``traces/``
    не создаётся. Любая другая форма, кроме словаря, — ошибка конфигурации.
    Строгий разбор — в :mod:`prokop.trace.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция trace должна быть словарём, получено "
            f"{type(data).__name__}: задайте trace: {{enabled: true, capture: redacted}}"
        )
    return dict(data)


def _parse_tasks(data: Any) -> dict[str, Any]:
    """Разобрать секцию Task Engine (``tasks``).

    Отсутствие секции — Task Engine выключен (пустой словарь): исполнение
    задач (``run``/``resume``) расходует ход модели и включается явно.
    ``add``/``list``/``show`` работают и без секции. Любая другая форма, кроме
    словаря, — ошибка конфигурации: скаляр молча включил бы исполнение.
    Строгий разбор ключей и диапазонов — в :mod:`prokop.tasks.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция tasks должна быть словарём, получено "
            f"{type(data).__name__}: задайте tasks: {{enabled: false, max_parallel: 1}}"
        )
    return dict(data)


def _parse_web(data: Any) -> dict[str, Any]:
    """Разобрать секцию веб-контура (``web``).

    Отсутствие секции — веб выключен (пустой словарь): сеть включается
    человеком явно (``web.enabled: true``). Любая другая форма, кроме
    словаря, — ошибка конфигурации: скаляр молча оставил бы веб выключенным
    или, наоборот, включил его. Строгий разбор ключей, провайдеров и
    диапазонов — в :mod:`prokop.web.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция web должна быть словарём, получено "
            f"{type(data).__name__}: задайте web: {{enabled: false, provider: ddg}}"
        )
    return dict(data)


def _parse_documents(data: Any) -> dict[str, Any]:
    """Разобрать секцию документов (``documents``).

    Отсутствие секции — значения по умолчанию (пустой словарь: шрифт
    ищется автопоиском). Любая другая форма, кроме словаря, — ошибка
    конфигурации. Поле ``font_path`` задаёт TTF-шрифт с кириллицей для PDF.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция documents должна быть словарём, получено "
            f"{type(data).__name__}: задайте documents: {{font_path: null}}"
        )
    return dict(data)


def _parse_ocr(data: Any) -> dict[str, Any]:
    """Разобрать секцию OCR (``ocr``).

    Отсутствие секции — OCR выключен (пустой словарь): распознавание
    отправляет файл во внешний API и включается человеком явно
    (``ocr.enabled: true``). Любая другая форма, кроме словаря, — ошибка
    конфигурации. Строгий разбор ключей и диапазонов — в
    :mod:`prokop.ocr.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция ocr должна быть словарём, получено "
            f"{type(data).__name__}: задайте ocr: {{enabled: false, provider: deepseek}}"
        )
    return dict(data)


def _parse_mail(data: Any) -> dict[str, Any]:
    """Разобрать секцию почты (``mail``).

    Отсутствие секции — почта выключена (пустой словарь): обращение к
    IMAP/SMTP и отправка писем включаются человеком явно
    (``mail.enabled: true``). Любая другая форма, кроме словаря, — ошибка
    конфигурации. Строгий разбор ключей и диапазонов — в
    :mod:`prokop.mail.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция mail должна быть словарём, получено "
            f"{type(data).__name__}: задайте mail: {{enabled: false}}"
        )
    return dict(data)


def _parse_calendar(data: Any) -> dict[str, Any]:
    """Разобрать секцию календаря (``calendar``).

    Отсутствие секции — календарь выключен (пустой словарь): обращение к
    Яндекс.Календарю включается человеком явно (``calendar.enabled: true``).
    Любая другая форма, кроме словаря, — ошибка конфигурации. Строгий разбор
    ключей и диапазонов — в :mod:`prokop.calendar.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция calendar должна быть словарём, получено "
            f"{type(data).__name__}: задайте calendar: {{enabled: false}}"
        )
    return dict(data)


def _parse_hooks(data: Any) -> dict[str, Any]:
    """Разобрать секцию hooks (``hooks``).

    Отсутствие секции — наблюдатели не зарегистрированы и накладных расходов
    нет (пустой словарь). Любая другая форма, кроме словаря, — ошибка
    конфигурации. Строгий разбор — в :mod:`prokop.hooks.config`.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция hooks должна быть словарём, получено "
            f"{type(data).__name__}: задайте hooks: {{queue_size: 1000, timeout_s: 30}}"
        )
    return dict(data)


@dataclass
class ModelConfig:
    """Конфигурация основной модели."""

    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    #: Имя переменной окружения, в которой лежит ключ (ключ в файле не храним).
    api_key_env: Optional[str] = None
    max_tokens: Optional[int] = None
    context_length: Optional[int] = None
    reasoning_effort: Optional[str] = None
    ollama_num_ctx: Optional[int] = None

    def api_key(self) -> Optional[str]:
        """Разрешить ключ из переменной окружения."""
        if self.api_key_env:
            return os.environ.get(self.api_key_env)
        return None


def _default_memory_sessions() -> Any:
    """Секция ``memory.sessions`` по умолчанию (ленивый импорт против цикла)."""
    from prokop.memory.settings import SessionsConfig

    return SessionsConfig()


def _default_memory_sources() -> Any:
    """Секция ``memory.sources`` по умолчанию (ленивый импорт против цикла)."""
    from prokop.memory.settings import SourcesConfig

    return SourcesConfig()


@dataclass
class MemoryConfig:
    """Конфигурация постоянной памяти.

    ``sessions`` и ``sources`` — аддитивные секции 0.19.0 (обе opt-in,
    по умолчанию выключены); строгий разбор — в :mod:`prokop.memory.settings`.
    """

    provider: Optional[str] = None
    #: Настройки выбранного провайдера (разбираются самим провайдером).
    options: dict[str, Any] = field(default_factory=dict)
    #: Журнал сообщений, саммари сессий и recall (``memory.sessions``).
    sessions: Any = field(default_factory=_default_memory_sessions)
    #: Память источников и участников чатов (``memory.sources``).
    sources: Any = field(default_factory=_default_memory_sources)

    def to_dict(self) -> dict[str, Any]:
        """Представление секции для записи в файл профиля."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "MemoryConfig":
        """Разобрать секцию ``memory`` строго.

        Отсутствие ключей — значения по умолчанию; ``provider``/``options``
        сохраняют прежний контракт; ``sessions``/``sources`` разбираются
        строго (:class:`ConfigError` на неизвестный ключ/неверный тип).
        """
        from prokop.memory.settings import (
            sessions_config_from_dict,
            sources_config_from_dict,
        )

        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ConfigError(
                "секция memory должна быть словарём, получено "
                f"{type(data).__name__}: задайте memory: {{provider: file, options: {{}}}}"
            )
        unknown = sorted(
            str(key)
            for key in data
            if key not in {"provider", "options", "sessions", "sources"}
        )
        if unknown:
            raise ConfigError(f"memory.{unknown[0]}: неизвестный ключ")
        provider = data.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ConfigError(
                f"memory.provider: ожидается строка, получено {type(provider).__name__}"
            )
        options = data.get("options")
        if options is None:
            options = {}
        if not isinstance(options, dict):
            raise ConfigError(
                f"memory.options: ожидается словарь, получено {type(options).__name__}"
            )
        return cls(
            provider=provider,
            options=dict(options),
            sessions=sessions_config_from_dict(data.get("sessions")),
            sources=sources_config_from_dict(data.get("sources")),
        )


@dataclass
class ToolsetsConfig:
    """Включённые/отключённые наборы инструментов."""

    enabled: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)


@dataclass
class AuxiliaryModelConfig:
    """Конфигурация одной вспомогательной модели."""

    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    timeout: Optional[float] = None
    reasoning_effort: Optional[str] = None
    #: Имя переменной окружения с ключом (ключ в файле не храним).
    api_key_env: Optional[str] = None


#: Допустимые ключи слота ``auxiliary.<name>``.
_AUXILIARY_FIELDS = frozenset(
    {"provider", "model", "base_url", "timeout", "reasoning_effort", "api_key_env"}
)


def _parse_auxiliary(data: Any) -> dict[str, AuxiliaryModelConfig]:
    """Строго разобрать секцию вспомогательных моделей ``auxiliary``.

    Отсутствие секции — пустой словарь. Не-словарь, неизвестный ключ слота
    или неверный тип ``api_key_env``/``timeout`` — :class:`ConfigError`:
    опечатка в имени ключа молча выключила бы зрение или компрессию.
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            "секция auxiliary должна быть словарём, получено "
            f"{type(data).__name__}: задайте auxiliary: {{vision: {{model: ...}}}}"
        )
    result: dict[str, AuxiliaryModelConfig] = {}
    for raw_name, raw_spec in data.items():
        name = str(raw_name)
        spec: dict[str, Any] = {} if raw_spec is None else raw_spec
        if not isinstance(spec, dict):
            raise ConfigError(
                f"auxiliary.{name} должна быть словарём, получено {type(spec).__name__}"
            )
        unknown = sorted(str(key) for key in spec if key not in _AUXILIARY_FIELDS)
        if unknown:
            raise ConfigError(
                f"auxiliary.{name}: неизвестные ключи: {', '.join(unknown)}"
            )
        values = dict(spec)
        api_key_env = values.get("api_key_env")
        if api_key_env is not None:
            if not isinstance(api_key_env, str) or not api_key_env.strip():
                raise ConfigError(
                    f"auxiliary.{name}.api_key_env: ожидается имя переменной окружения строкой"
                )
            values["api_key_env"] = api_key_env.strip()
        timeout = values.get("timeout")
        if timeout is not None:
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError):
                raise ConfigError(
                    f"auxiliary.{name}.timeout: ожидается число секунд"
                ) from None
            if timeout_value <= 0:
                raise ConfigError(
                    f"auxiliary.{name}.timeout: должно быть больше нуля"
                )
            values["timeout"] = timeout_value
        values["reasoning_effort"] = normalize_reasoning_effort(
            values.get("reasoning_effort"),
            label=f"auxiliary.{name}.reasoning_effort",
        )
        result[name] = AuxiliaryModelConfig(**values)
    return result


@dataclass
class LoggingConfig:
    level: str = "INFO"


@dataclass
class LearningConfig:
    """Конфигурация learning loop (M-3).

    ``enabled`` по умолчанию включён: nudge и сбор кандидатов работают «из
    коробки», а одна строка ``learning.enabled: false`` их выключает.
    ``practices_dir`` — каталог практик для кандидатов вида ``practice``
    (источник, а не место записи); ``None`` — только ходы агента.
    """

    enabled: bool = True
    max_candidates_per_day: int = 3
    practices_dir: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "LearningConfig":
        if not isinstance(data, dict):
            return cls()
        enabled = data.get("enabled", True)
        enabled = True if enabled is None else bool(enabled)
        try:
            limit = int(data.get("max_candidates_per_day", 3))
        except (TypeError, ValueError):
            limit = 3
        practices = data.get("practices_dir")
        return cls(
            enabled=enabled,
            max_candidates_per_day=max(0, limit),
            practices_dir=str(practices) if practices not in (None, "") else None,
        )


def _as_bool(value: Any, default: bool = False) -> bool:
    """Разобрать флаг из bool/строки/числа; мусор — ``default``."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return bool(value)


def _non_negative_int(value: Any, default: int) -> int:
    """Целое не меньше нуля; нечисловое значение — ``default``."""
    if value is None or value == "":
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _string_list(value: Any) -> list[str]:
    """Список строк без пустых элементов и повторов, порядок сохраняется."""
    if isinstance(value, str):
        items: list[str] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


@dataclass
class GatesConfig:
    """Конфигурация гейтов (паузы на подтверждение).

    По умолчанию выключена: ``gates.enabled=false`` сохраняет текущее
    поведение — опасная команда спрашивает подтверждение в ходе диалога и
    не превращается в отложенный ход. ``tools`` — список инструментов, для
    которых гейт создаётся (пусто — только решения политики ``ask``);
    ``pause_on`` — решения, на которых ход встаёт на паузу.
    """

    enabled: bool = False
    tools: list[str] = field(default_factory=list)
    pause_on: list[str] = field(default_factory=lambda: ["ask"])

    def __post_init__(self) -> None:
        self.enabled = _as_bool(self.enabled)
        self.tools = _string_list(self.tools)
        pause_on = _string_list(self.pause_on)
        self.pause_on = pause_on or ["ask"]

    def to_dict(self) -> dict[str, Any]:
        """Представление секции для записи в файл профиля."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "GatesConfig":
        """Разобрать секцию; отсутствие и мусор — значения по умолчанию."""
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=data.get("enabled", False),
            tools=data.get("tools", []),
            pause_on=data.get("pause_on", ["ask"]),
        )


@dataclass
class RunsConfig:
    """Конфигурация прогонов (журнал ``log.jsonl`` и срез событий).

    По умолчанию включена и ничего не меняет: прогон пишет журнал, хранит
    не больше ``keep`` последних прогонов и отдаёт в ``handoff`` не больше
    ``export_events`` событий.
    """

    enabled: bool = True
    keep: int = 200
    export_events: int = 200

    def __post_init__(self) -> None:
        self.enabled = _as_bool(self.enabled, True)
        self.keep = _non_negative_int(self.keep, 200)
        self.export_events = _non_negative_int(self.export_events, 200)

    def to_dict(self) -> dict[str, Any]:
        """Представление секции для записи в файл профиля."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "RunsConfig":
        """Разобрать секцию; отсутствие и мусор — значения по умолчанию."""
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=data.get("enabled", True),
            keep=data.get("keep", 200),
            export_events=data.get("export_events", 200),
        )


@dataclass
class Config:
    """Полная конфигурация профиля."""

    model: ModelConfig = field(default_factory=ModelConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    toolsets: ToolsetsConfig = field(default_factory=ToolsetsConfig)
    auxiliary: dict[str, AuxiliaryModelConfig] = field(default_factory=dict)
    timezone: Optional[str] = None
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    #: Секция MCP-серверов (``mcp.servers``). Хранится сырым словарём из YAML;
    #: типизированный разбор — в :mod:`prokop.mcp.config`, чтобы не тянуть
    #: зависимость на пакет ``mcp`` из схемы конфигурации.
    mcp: dict[str, Any] = field(default_factory=dict)
    #: Секция снимков состояния (``checkpoints``). Разбор — в
    #: :mod:`prokop.checkpoints.store`.
    checkpoints: dict[str, Any] = field(default_factory=dict)
    #: Секция политик безопасности (``security``). Разбор — в
    #: :mod:`prokop.security.policy`.
    security: dict[str, Any] = field(default_factory=dict)
    #: Секция learning loop (``learning``): nudge, кандидаты в навыки.
    learning: LearningConfig = field(default_factory=LearningConfig)
    #: Секция гейтов (``gates``): пауза на подтверждение, выключена по умолчанию.
    gates: GatesConfig = field(default_factory=GatesConfig)
    #: Секция прогонов (``runs``): журнал ``log.jsonl`` и срез событий.
    runs: RunsConfig = field(default_factory=RunsConfig)
    #: Секция терминальных бэкендов (``backends``): тип, признак включённости и
    #: настройки контейнера. Хранится сырым словарём из YAML; строгий разбор —
    #: в :mod:`prokop.backends.config`, чтобы схема не тянула зависимость на
    #: docker-бэкенд.
    backends: dict[str, Any] = field(default_factory=dict)
    #: Секция гейтвея (``gateway``): платформы обмена сообщениями, доступ,
    #: режим хода. Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.gateway.config`, чтобы схема не тянула адаптеры платформ.
    gateway: dict[str, Any] = field(default_factory=dict)
    #: Секция модельного роутера (``router``): выбор модели, fallback, бюджет.
    #: Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.routing.config`, чтобы схема не тянула транспорт.
    router: dict[str, Any] = field(default_factory=dict)
    #: Секция голосового контура (``voice``): STT/TTS, язык, предел аудио.
    #: Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.voice.config`, чтобы схема не тянула движки голоса.
    voice: dict[str, Any] = field(default_factory=dict)
    #: Секция устойчивости провайдеров (``providers``): пул ключей, ретраи,
    #: фолбэк-цепочка. Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.providers.config`.
    providers: dict[str, Any] = field(default_factory=dict)
    #: Секция трассы хода (``trace``): opt-in запись JSONL. Хранится сырым
    #: словарём из YAML; строгий разбор — в :mod:`prokop.trace.config`.
    trace: dict[str, Any] = field(default_factory=dict)
    #: Секция наблюдателей жизненного цикла (``hooks``): очередь, таймауты.
    #: Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.hooks.config`.
    hooks: dict[str, Any] = field(default_factory=dict)
    #: Секция Task Engine (``tasks``): очередь задач, opt-in. Хранится сырым
    #: словарём из YAML; строгий разбор — в :mod:`prokop.tasks.config`.
    tasks: dict[str, Any] = field(default_factory=dict)
    #: Секция веб-контура (``web``): провайдер поиска, SSRF-лимиты, кэш, K.
    #: Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.web.config` (по умолчанию веб выключен).
    web: dict[str, Any] = field(default_factory=dict)
    #: Секция документов (``documents``): ``font_path`` для PDF. Хранится
    #: сырым словарём из YAML; автопоиск шрифта — :mod:`prokop.documents.fonts`.
    documents: dict[str, Any] = field(default_factory=dict)
    #: Секция OCR (``ocr``): DeepSeek OCR API, opt-in. Хранится сырым
    #: словарём из YAML; строгий разбор — в :mod:`prokop.ocr.config`
    #: (по умолчанию OCR выключен, поведение 0.20.0 сохраняется).
    ocr: dict[str, Any] = field(default_factory=dict)
    #: Секция почты (``mail``): IMAP/SMTP, opt-in. Хранится сырым словарём из
    #: YAML; строгий разбор — в :mod:`prokop.mail.config` (по умолчанию почта
    #: выключена).
    mail: dict[str, Any] = field(default_factory=dict)
    #: Секция календаря (``calendar``): Яндекс.Календарь (CalDAV), opt-in.
    #: Хранится сырым словарём из YAML; строгий разбор — в
    #: :mod:`prokop.calendar.config` (по умолчанию календарь выключен).
    calendar: dict[str, Any] = field(default_factory=dict)
    #: Секция субагентов (``subagents``): делегирование выключено по умолчанию.
    subagents: "SubagentsConfig" = field(default_factory=_default_subagents)

    def aux(self, task: str) -> AuxiliaryModelConfig:
        """Вспомогательная модель для задачи; пустая, если не задана."""
        return self.auxiliary.get(task) or AuxiliaryModelConfig()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        if not isinstance(data, dict):
            return cls()
        model_data = data.get("model") or {}
        if isinstance(model_data, dict) and "reasoning_effort" in model_data:
            model_data = dict(model_data)
            model_data["reasoning_effort"] = normalize_reasoning_effort(
                model_data.get("reasoning_effort"),
                label="model.reasoning_effort",
            )
        model = ModelConfig(**model_data)
        memory = MemoryConfig.from_dict(data.get("memory"))
        toolsets = ToolsetsConfig(**(data.get("toolsets") or {}))
        auxiliary = _parse_auxiliary(data.get("auxiliary"))
        logging_cfg = LoggingConfig(**(data.get("logging") or {}))
        mcp = data.get("mcp")
        checkpoints = data.get("checkpoints")
        security = data.get("security")
        learning = LearningConfig.from_dict(data.get("learning"))
        gates = GatesConfig.from_dict(data.get("gates"))
        runs = RunsConfig.from_dict(data.get("runs"))
        subagents = _parse_subagents(data.get("subagents"))
        backends = _parse_backends(data.get("backends"))
        gateway = _parse_gateway(data.get("gateway"))
        router = _parse_router(data.get("router"))
        voice = _parse_voice(data.get("voice"))
        providers = _parse_providers(data.get("providers"))
        trace = _parse_trace(data.get("trace"))
        hooks = _parse_hooks(data.get("hooks"))
        tasks = _parse_tasks(data.get("tasks"))
        web = _parse_web(data.get("web"))
        documents = _parse_documents(data.get("documents"))
        ocr = _parse_ocr(data.get("ocr"))
        mail = _parse_mail(data.get("mail"))
        calendar = _parse_calendar(data.get("calendar"))
        return cls(
            model=model,
            memory=memory,
            toolsets=toolsets,
            auxiliary=auxiliary,
            timezone=data.get("timezone"),
            logging=logging_cfg,
            mcp=mcp if isinstance(mcp, dict) else {},
            checkpoints=checkpoints if isinstance(checkpoints, dict) else {},
            security=security if isinstance(security, dict) else {},
            learning=learning,
            gates=gates,
            runs=runs,
            subagents=subagents,
            backends=backends,
            gateway=gateway,
            router=router,
            voice=voice,
            providers=providers,
            trace=trace,
            hooks=hooks,
            tasks=tasks,
            web=web,
            documents=documents,
            ocr=ocr,
            mail=mail,
            calendar=calendar,
        )


def config_path(home: Path) -> Path:
    """Путь к файлу конфигурации в домашнем каталоге профиля."""
    return home / CONFIG_FILENAME


def load_config(home: Path) -> Config:
    """Загрузить конфигурацию; при отсутствии файла — значения по умолчанию."""
    path = config_path(home)
    if not path.exists():
        return Config()
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return Config.from_dict(data)


def save_config(config: Config, home: Path) -> None:
    """Атомарно сохранить конфигурацию."""
    path = config_path(home)
    home.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(home), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(config.to_dict(), fh, allow_unicode=True, sort_keys=True)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
