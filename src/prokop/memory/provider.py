"""Контракт провайдера памяти.

Провайдер памяти — подключаемый бэкенд, активируемый именем через
конфигурацию. Встроенный провайдер всегда первый; одновременно активен
максимум один внешний.

Предзагрузка передаётся в менеджер структурно — :meth:`MemoryProvider.prefetch_parts`
возвращает части ``{"kind", "key", "text"}``, а не готовый текст: дедупликация
фактов идёт по настоящему ключу, а не по разбору строк.
"""

from __future__ import annotations

import json
import re
from abc import ABC
from typing import Any, Optional

#: Повторные пробельные символы (включая переводы строк).
_WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)

#: Заголовки блоков предзагрузки.
FACTS_HEADER = "Из постоянной памяти:"
HISTORY_HEADER = "Из истории ходов:"

#: Префикс пункта дайджеста хода.
DIGEST_PREFIX = "- (прошлый ход) "


def one_line(text: Any, limit: Optional[int] = None) -> str:
    """Однострочное представление: пробелы/переводы строк → один пробел."""
    flattened = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    return flattened if limit is None else flattened[:limit]


def normalize_key(key: Any) -> str:
    """Нормализованный ключ факта: strip → схлопывание пробелов → casefold."""
    return one_line(key).casefold()


def render_parts(parts: list[dict[str, Any]]) -> str:
    """Отрендерить структурные части предзагрузки в текст для модели.

    Пустой блок не выводится, пустые факты и дайджесты пропускаются.
    Многострочные значения склеиваются в одну строку: одна запись — одна
    строка, иначе продолжение неотличимо от факта.
    """
    facts: list[str] = []
    digests: list[str] = []
    texts: list[str] = []
    for part in parts:
        kind = part.get("kind")
        if kind == "fact":
            value = one_line(part.get("text"))
            if not value:
                continue
            key = one_line(part.get("key"))
            facts.append(f"- {key}: {value}" if key else f"- {value}")
        elif kind == "digest":
            value = one_line(part.get("text"))
            if not value:
                continue
            digests.append(f"{DIGEST_PREFIX}{value}")
        else:
            text = str(part.get("text") or "").strip()
            if text:
                texts.append(text)

    blocks: list[str] = []
    if facts:
        blocks.append("\n".join([FACTS_HEADER, *facts]))
    if digests:
        blocks.append("\n".join([HISTORY_HEADER, *digests]))
    blocks.extend(texts)
    return "\n".join(blocks)


class MemoryProvider(ABC):
    """Абстрактный провайдер памяти."""

    #: Имя провайдера (ключ в конфигурации ``memory.provider``).
    name: str = "abstract"

    def init(
        self,
        *,
        session_id: Optional[str] = None,
        home: Optional[str] = None,
        platform: Optional[str] = None,
        agent_context: Optional[dict[str, Any]] = None,
        agent_identity: Optional[dict[str, Any]] = None,
    ) -> None:
        """Инициализация перед первым ходом."""

    def is_available(self) -> bool:
        """Доступен ли провайдер в текущем окружении."""
        return True

    def system_prompt_block(self) -> str:
        """Статичный блок системного промпта (может быть пустым)."""
        return ""

    async def prefetch(self, query: str) -> str:
        """Предзагрузка контекста перед ходом."""
        return ""

    def prefetch_parts(self, query: str = "") -> list[dict[str, Any]]:
        """Структурные части предзагрузки: ``{"kind", "key", "text"}``.

        Контракт синхронный; менеджер дополнительно принимает awaitable
        (``async def prefetch_parts``) и дожидается результата. Базовая
        реализация пуста: провайдер без структурного контракта обслуживается
        менеджером по старому пути (:meth:`prefetch`), без дедупликации — его
        текст не теряется.
        """
        return []

    async def queue_prefetch(self, query: str) -> None:
        """Фоновая предзагрузка на следующий ход."""

    async def sync_turn(
        self,
        user_message: str,
        assistant_message: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """Синхронизация завершённого хода."""

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        """Схемы инструментов провайдера (могут быть пустыми)."""
        return []

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> str:
        """Обработка вызова инструмента провайдера (возврат — JSON-строка)."""
        return json.dumps({"error": "неизвестный инструмент"}, ensure_ascii=False)

    async def shutdown(self) -> None:
        """Остановка и сброс ресурсов."""

    # --- опциональные хуки -------------------------------------------

    async def on_turn_start(self) -> None:
        pass

    async def on_session_end(self) -> None:
        pass

    async def on_session_switch(self, session_id: str) -> None:
        pass

    async def on_pre_compress(self, messages: list[dict[str, Any]]) -> None:
        pass

    async def on_memory_write(self, key: str, value: str) -> None:
        pass

    async def on_delegation(self, task: str) -> None:
        pass

    def backup_paths(self) -> list[str]:
        return []


class BuiltinMemoryProvider(MemoryProvider):
    """Встроенный провайдер памяти (всегда первый в менеджере)."""

    name = "builtin"

    def __init__(self) -> None:
        self._facts: dict[str, str] = {}

    def system_prompt_block(self) -> str:
        return "У агента есть постоянная память; важные факты сохраняются через инструменты памяти."

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> str:
        if name == "memory_write":
            key = str(args.get("key") or "")
            value = str(args.get("value") or "")
            if not key:
                return json.dumps({"error": "не задан ключ"}, ensure_ascii=False)
            self._facts[key] = value
            await self.on_memory_write(key, value)
            return json.dumps({"ok": True}, ensure_ascii=False)
        if name == "memory_read":
            return json.dumps(self._facts, ensure_ascii=False)
        return await super().handle_tool_call(name, args)

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "memory_write",
                    "description": (
                        "Сохранить факт в память провайдера; постоянное хранение — "
                        "у провайдера, подключённого к профилю."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                        },
                        "required": ["key", "value"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "memory_read",
                    "description": "Прочитать все сохранённые факты.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
