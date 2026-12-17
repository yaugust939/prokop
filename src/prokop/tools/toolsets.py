"""Наборы инструментов (toolsets) и их разрешение.

Наборы описываются декларативно: описание, список инструментов и
включаемые под-наборы. Поддерживаются композиция, рекурсивное разрешение,
детекция циклов, псевдонимы ``all``/``*`` и вычитание отключённых наборов.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Optional

from prokop.config import Config
from prokop.logging_setup import get_logger
from prokop.tools.registry import Tool, ToolRegistry, get_registry

log = get_logger("tools.toolsets")

#: Псевдоним «все наборы».
ALL_ALIASES = ("all", "*")

#: Наборы, включаемые, когда конфигурация не задаёт `toolsets.enabled`.
DEFAULT_ENABLED = ("core",)

#: Модули инструментов ядра: (модуль, идемпотентная функция регистрации).
TOOL_REGISTRARS = (
    ("prokop.computer.tool", "register_tools"),
    ("prokop.checkpoints.tool", "register_tools"),
    ("prokop.skills.tools", "register_tools"),
    ("prokop.tools.command", "register_tools"),
    ("prokop.web.tools", "register_tools"),
    ("prokop.documents.tool", "register_tools"),
    ("prokop.tools.chat_file", "register_tools"),
    ("prokop.tools.ocr_tool", "register_tools"),
    ("prokop.mail.tools", "register_tools"),
    ("prokop.calendar.tools", "register_tools"),
    ("prokop.subagents.tool", "register_tools"),
)


@dataclass
class Toolset:
    """Декларативное описание набора инструментов."""

    name: str
    description: str = ""
    tools: list[str] = field(default_factory=list)
    includes: list[str] = field(default_factory=list)
    #: Возможности набора, не привязанные к конкретному инструменту
    #: (например, ``heavy`` — право на тяжёлые операции).
    capabilities: tuple[str, ...] = ()


class ToolsetError(Exception):
    """Ошибка композиции наборов."""


#: Базовые наборы. Ядро наследуется платформенными наборами.
DEFAULT_TOOLSETS: dict[str, Toolset] = {
    "core": Toolset(
        name="core",
        description="Общее ядро инструментов.",
        includes=["skills"],
        tools=[],
    ),
    #: Команды терминала — только в ``coding``: в ``core`` их нет, чтобы
    #: агент не получал исполнение команд по умолчанию. Политику применяет
    #: диспетчер (``prokop.tools.dispatcher``), решение пишется в аудит.
    "coding": Toolset(
        name="coding",
        description="Сценарий программирования.",
        includes=["core"],
        tools=["run_command"],
    ),
    "safe": Toolset(
        name="safe",
        description="Минимальный защищённый набор.",
        tools=[],
    ),
    "skills": Toolset(
        name="skills",
        description="Доступ к навыкам: перечисление, просмотр, управление.",
        tools=["skills_list", "skill_view", "skill_manage"],
    ),
    "gui": Toolset(
        name="gui",
        description="Десктопная GUI-автоматизация (computer_use).",
        includes=["core"],
        tools=["computer_use"],
    ),
    #: Инструменты внешних MCP-серверов. Список наполняется в рантайме
    #: (`prokop.mcp.runtime`), когда серверы подключены и доступны.
    "mcp": Toolset(
        name="mcp",
        description="Инструменты внешних MCP-серверов.",
        tools=[],
    ),
    "checkpoints": Toolset(
        name="checkpoints",
        description="Снимки состояния и откат.",
        tools=["checkpoint"],
    ),
    #: Веб-поиск и чтение страниц. Набор подчиняется авторитетному флагу
    #: ``web.enabled``: при выключенном вебе принудительно вычитается из
    #: схем, при включённом — добавляется в конец тулбелта перед ``subagents``.
    "web": Toolset(
        name="web",
        description="Веб-поиск и чтение страниц (web_search, web_fetch).",
        tools=["web_search", "web_fetch"],
    ),
    #: Документы HTML/PDF/DOCX: обычный набор, включается через
    #: ``toolsets.enabled`` (или псевдоним ``all``/``*``).
    "documents": Toolset(
        name="documents",
        description="Сборка документов HTML/PDF/DOCX из Markdown (document_create).",
        tools=["document_create"],
    ),
    #: Отправка файлов в текущий чат события (send_file). Обычный набор:
    #: не входит в умолчание, включается через ``toolsets.enabled`` (``chat``).
    "chat": Toolset(
        name="chat",
        description="Отправка файлов в чат (send_file).",
        includes=["core"],
        tools=["send_file"],
    ),
    #: OCR (DeepSeek OCR API): распознавание текста с изображений/документов.
    #: Обычный opt-in набор (не входит в умолчание), включается через
    #: ``toolsets.enabled`` (``ocr``); флаг ``ocr.enabled`` проверяет сам
    #: инструмент.
    "ocr": Toolset(
        name="ocr",
        description="Распознавание текста с изображений и документов (ocr_recognize).",
        includes=["core"],
        tools=["ocr_recognize"],
    ),
    #: Почта (IMAP/SMTP): opt-in набор, подчиняется авторитетному флагу
    #: ``mail.enabled``: при выключенном почта принудительно вычитается из
    #: схем, при включённом — добавляется в конец тулбелта перед ``calendar``
    #: и ``subagents``.
    "mail": Toolset(
        name="mail",
        description="Почта: аккаунты, папки, чтение, поиск, флаги, отправка.",
        tools=[
            "mail_accounts",
            "mail_folders",
            "mail_list",
            "mail_search",
            "mail_read",
            "mail_attachments",
            "mail_flag",
            "mail_move",
            "mail_send",
        ],
    ),
    #: Яндекс.Календарь (CalDAV): opt-in набор, подчиняется авторитетному
    #: флагу ``calendar.enabled``: при выключенном календарь принудительно
    #: вычитается из схем, при включённом — добавляется в конец тулбелта
    #: перед ``subagents``.
    "calendar": Toolset(
        name="calendar",
        description="Яндекс.Календарь: календари, события, создание, правка, удаление.",
        tools=[
            "cal_calendars",
            "cal_events",
            "cal_event_get",
            "cal_today",
            "cal_week",
            "cal_create",
            "cal_update",
            "cal_delete",
        ],
    ),
    #: Делегирование подзадач субагентам. Набор включается только при
    #: ``subagents.enabled: true``; capability нужна обвязке доступа, чтобы
    #: отличать право делегировать от простого наличия инструмента.
    "subagents": Toolset(
        name="subagents",
        description="Делегирование подзадач субагентам.",
        tools=["delegate"],
        capabilities=("delegation",),
    ),
}

#: Наборы Pro-класса и таблица «план → наборы» живут в пакете доступа:
#: ядро о планах не знает.


def register_toolset(toolset: Toolset, *, table: Optional[dict[str, Toolset]] = None) -> None:
    """Зарегистрировать набор в таблице (по умолчанию — глобальная)."""
    _active_table(table)[toolset.name] = toolset


def _active_table(table: Optional[dict[str, Toolset]]) -> dict[str, Toolset]:
    return table if table is not None else DEFAULT_TOOLSETS


def resolve_toolset(
    name: str,
    *,
    table: Optional[dict[str, Toolset]] = None,
    _seen: Optional[frozenset[str]] = None,
) -> list[str]:
    """Разрешить набор в плоский список имён инструментов.

    Рекурсивно раскрывает ``includes`` с детекцией циклов; дубли убираются
    с сохранением порядка.
    """
    active = _active_table(table)
    if name in ALL_ALIASES:
        names: list[str] = []
        for toolset in active.values():
            for tool in resolve_toolset(toolset.name, table=table):
                if tool not in names:
                    names.append(tool)
        return names
    toolset = active.get(name)
    if toolset is None:
        raise ToolsetError(f"Неизвестный набор: {name}")
    seen = _seen or frozenset()
    if name in seen:
        raise ToolsetError(f"Цикл в композиции наборов: {name}")
    seen = seen | {name}
    result: list[str] = []
    for included in toolset.includes:
        for tool in resolve_toolset(included, table=active, _seen=seen):
            if tool not in result:
                result.append(tool)
    for tool in toolset.tools:
        if tool not in result:
            result.append(tool)
    return result


def get_tool_definitions(
    enabled_toolsets: Optional[list[str]] = None,
    disabled_toolsets: Optional[list[str]] = None,
    *,
    registry: Optional[ToolRegistry] = None,
    table: Optional[dict[str, Toolset]] = None,
) -> list[dict]:
    """Собрать схемы инструментов по включённым/отключённым наборам.

    Включённые наборы объединяются, отключённые вычитаются в конце. В
    итоговую схему попадают только инструменты, чей ``check_fn`` вернул
    истину.
    """
    reg = registry or get_registry()
    enabled = enabled_toolsets or []
    disabled = disabled_toolsets or []

    names: list[str] = []
    for toolset_name in enabled:
        for tool in resolve_toolset(toolset_name, table=table):
            if tool not in names:
                names.append(tool)

    disabled_names: set[str] = set()
    for toolset_name in disabled:
        try:
            disabled_names.update(resolve_toolset(toolset_name, table=table))
        except ToolsetError:
            disabled_names.add(toolset_name)

    schemas: list[dict] = []
    for tool_name in names:
        if tool_name in disabled_names:
            continue
        tool = reg.get(tool_name)
        if tool is None:
            log.warning("Инструмент %s из набора не найден в реестре", tool_name)
            continue
        if not tool.is_available():
            continue
        schemas.append(tool.openai_schema())
    return schemas


def select_toolset_for_source(source: str, *, table: Optional[dict[str, Toolset]] = None) -> str:
    """Выбрать платформенный набор по источнику сессии.

    Возвращает платформенный набор, если он зарегистрирован, иначе ядро.
    """
    active = _active_table(table)
    platform_name = f"agent-cli" if source == "cli" else f"agent-{source}"
    if platform_name in active:
        return platform_name
    return "core"


# --- сборка инструментов хода --------------------------------------------


def discover_tools() -> ToolRegistry:
    """Собрать глобальный реестр: явная идемпотентная регистрация инструментов.

    Модули инструментов регистрируют себя при импорте, но модуль мог быть
    импортирован раньше, а реестр — пересоздан, поэтому регистрация вызывается
    явно. Сбой модуля не роняет сборку. Кастомный реестр не поддерживается
    намеренно: иначе импорт модулей всё равно писал бы в глобальный.
    """
    reg = get_registry()
    for module_name, function_name in TOOL_REGISTRARS:
        try:
            module = importlib.import_module(module_name)
            getattr(module, function_name)(reg)
        except Exception as exc:  # noqa: BLE001 — пакет инструментов опционален
            log.warning("Инструменты модуля %s не зарегистрированы: %s", module_name, exc)
    return reg


def _filter_known(names: list[str], *, table: Optional[dict[str, Toolset]] = None) -> list[str]:
    """Отбросить неизвестные имена наборов с предупреждением."""
    active = _active_table(table)
    known: list[str] = []
    for name in names:
        if name in ALL_ALIASES or name in active:
            if name not in known:
                known.append(name)
            continue
        log.warning("Набор инструментов %r неизвестен; пропущен", name)
    return known


def _as_names(value: Any) -> list[str]:
    """Нормализовать список наборов: скаляр ``"core"`` → ``["core"]``.

    В YAML пользователь может написать ``toolsets: {enabled: core}``; без
    нормализации строка итерировалась бы посимвольно.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    try:
        return [str(name) for name in value]
    except TypeError:
        return []


def build_toolbelt(config: Config) -> tuple[ToolRegistry, list[dict[str, Any]]]:
    """Собрать реестр и схемы инструментов по конфигурации профиля.

    Наборы берутся из ``toolsets.enabled`` (пусто → ``core``), отключённые
    вычитаются существующим механизмом. Флаг ``subagents.enabled`` авторитетен:
    включён — набор ``subagents`` добавляется в конец (``delegate`` последний);
    выключен — набор принудительно вычитается, даже если он указан в
    ``toolsets.enabled`` или попал через псевдоним ``all``/``*``. Схемы
    возвращаются упорядоченно и только для доступных инструментов. Схемы
    инструментов памяти добавляет вызывающий: они живут в менеджере памяти, а не
    в реестре.
    """
    reg = discover_tools()
    requested = _as_names(config.toolsets.enabled)
    enabled = _filter_known(requested) if requested else list(DEFAULT_ENABLED)
    if requested and not enabled:
        # Ошибка конфигурации: ни один из наборов не известен. Ход без
        # инструментов хуже дефолтного ядра, поэтому откатываемся на core.
        log.warning(
            "Ошибка конфигурации: наборы %r не найдены; используется core", requested
        )
        enabled = list(DEFAULT_ENABLED)
    # Секция ``web`` разбирается строго: ConfigError пробрасывается, чтобы
    # ошибка конфигурации не превращалась в тихий пустой тулбелт.
    from prokop.web.config import web_config_from_dict

    web_config = web_config_from_dict(getattr(config, "web", None))

    # Секции ``mail``/``calendar`` разбираются так же строго: ConfigError
    # пробрасывается, чтобы ошибка конфигурации не превращалась в тихий
    # пустой тулбелт.
    from prokop.mail.config import mail_config_from_dict
    from prokop.calendar.config import calendar_config_from_dict

    mail_config = mail_config_from_dict(getattr(config, "mail", None))
    calendar_config = calendar_config_from_dict(getattr(config, "calendar", None))

    subagents = getattr(config, "subagents", None)
    subagents_enabled = bool(getattr(subagents, "enabled", False))
    disabled = _as_names(config.toolsets.disabled)
    # Флаг web.enabled авторитетен (как subagents.enabled): включён — набор
    # ``web`` добавляется в конец включённых (если не выключен явно), перед
    # ``subagents``; выключен — принудительно вычитается даже из ``all``/``*``.
    if web_config.enabled:
        if (
            "web" not in disabled
            and "web" not in enabled
            and not any(alias in enabled for alias in ALL_ALIASES)
        ):
            enabled = [*enabled, "web"]
    elif "web" not in disabled:
        disabled = [*disabled, "web"]
    # Флаги mail.enabled/calendar.enabled авторитетны: включён — набор
    # добавляется в конец включённых (если не выключен явно), после web и до
    # subagents; выключен — принудительно вычитается даже из all/*.
    if mail_config.enabled:
        if (
            "mail" not in disabled
            and "mail" not in enabled
            and not any(alias in enabled for alias in ALL_ALIASES)
        ):
            enabled = [*enabled, "mail"]
    elif "mail" not in disabled:
        disabled = [*disabled, "mail"]
    if calendar_config.enabled:
        if (
            "calendar" not in disabled
            and "calendar" not in enabled
            and not any(alias in enabled for alias in ALL_ALIASES)
        ):
            enabled = [*enabled, "calendar"]
    elif "calendar" not in disabled:
        disabled = [*disabled, "calendar"]
    if subagents_enabled:
        # Делегирование включается флагом и добавляется последним набором:
        # схема ``delegate`` стабильно последняя.
        if "subagents" not in enabled:
            enabled = [*enabled, "subagents"]
    elif "subagents" not in disabled:
        # Флаг снят — набор не должен появиться в схемах ни при каком enabled.
        disabled = [*disabled, "subagents"]
    schemas = get_tool_definitions(enabled, disabled, registry=reg)
    return reg, schemas


def restrict_registry(registry: ToolRegistry, schemas: list[dict[str, Any]]) -> ToolRegistry:
    """Реестр только из разрешённых наборов.

    Схемы фильтруют то, что видит модель, но не то, что может быть вызвано:
    без этого ограничения инструмент отключённого набора (``computer_use``,
    ``checkpoint``) исполняется по прямому вызову. Возвращается отдельный
    реестр, глобальный не мутируется.
    """
    allowed = {schema["function"]["name"] for schema in schemas}
    subset = ToolRegistry()
    for name in sorted(allowed):
        tool = registry.get(name)
        if tool is not None:
            subset.register(tool)
    return subset
