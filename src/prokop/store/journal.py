"""Журнал сообщений хода в ``state.db`` (память 3.0, 0.19.0).

Единая точка записи хода: новые сообщения ``result.messages`` после последнего
объекта из переданной ``history`` (по идентичности объекта) пишутся в
``messages`` с метаданными ``message_meta`` (источник, канал, чат, тред,
автор). Пишутся только роли ``user``/``assistant``/``tool``; ``system`` и
``reasoning`` в журнал не попадают.

Правила контента:

- ``user`` — оригинальный ввод без блока ``<memory-context>``, редакция
  :func:`prokop.memory.redact.redact_for_storage`, лимит
  ``message_max_chars``;
- ``assistant`` — текст (редакция, лимит ``message_max_chars``) и сокращённые
  отредактированные ``tool_calls`` (``id``/``name``/``arguments`` превью);
- ``tool`` — однострочная сводка результата (редакция, лимит
  ``tool_summary_chars``) с ``tool_name`` и ``tool_call_id``; для инструмента
  ``delegate`` метаданные помечаются ``source="subagent"``.

Fallback для ``FakeTurn``/пустых ``result.messages``: ``prompt`` (user) +
``result.final_response`` (assistant). При ``resume`` новый ``user`` не
дублируется.

Журнал best-effort: любая ошибка записи логируется WARNING без текста
сообщения, ход не роняется.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

from prokop.logging_setup import get_logger
from prokop.memory.injection import scrub_memory_context
from prokop.memory.redact import redact_for_storage
from prokop.memory.settings import SessionsConfig
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow

log = get_logger("store.journal")

#: Роли, которые пишутся в журнал (system/reasoning не пишутся).
JOURNAL_ROLES = ("user", "assistant", "tool")

#: Инструмент делегирования: его сводка помечается ``source="subagent"``.
DELEGATE_TOOL = "delegate"

#: Допустимые источники хода.
SOURCES = ("cli", "chat", "tui", "gateway", "task", "graph", "subagent")

#: Локальные источники, чей канал — ``cli`` (остальные локальные — ``local``).
_CLI_LIKE_SOURCES = ("cli", "task", "graph", "subagent")

#: Каналы gateway.
GATEWAY_CHANNELS = ("max", "telegram", "vk")

#: Превью аргументов инструмента в ``tool_calls`` (символов, после редакции).
TOOL_ARGUMENTS_PREVIEW_CHARS = 200

#: Поля метаданных сообщения (``message_meta``).
META_FIELDS = (
    "source",
    "channel",
    "chat_type",
    "chat_id",
    "thread_id",
    "author_id",
    "author_name",
)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле объекта/словаря (duck-typing без импорта обвязки)."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _is_message(value: Any) -> bool:
    """Настоящее сообщение цикла (объект с ``role``), а не словарь-заглушка."""
    return not isinstance(value, dict) and hasattr(value, "role")


def _short_arguments(arguments: Any) -> str:
    """Сокращённое отредактированное превью аргументов вызова инструмента."""
    if arguments is None:
        return ""
    if isinstance(arguments, str):
        text = arguments
    else:
        try:
            text = json.dumps(arguments, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(arguments)
    return redact_for_storage(text, max_chars=TOOL_ARGUMENTS_PREVIEW_CHARS)


def short_tool_calls(tool_calls: Any) -> list[dict[str, str]]:
    """Сокращённые отредактированные ``tool_calls`` для журнала."""
    result: list[dict[str, str]] = []
    for call in tool_calls or []:
        if isinstance(call, dict):
            call_id = call.get("id")
            name = call.get("name") or (
                (call.get("function") or {}).get("name")
                if isinstance(call.get("function"), dict)
                else None
            )
            arguments = call.get("arguments")
            if arguments is None and isinstance(call.get("function"), dict):
                arguments = call["function"].get("arguments")
        else:
            call_id = _field(call, "id")
            name = _field(call, "name")
            arguments = _field(call, "arguments")
        result.append(
            {
                "id": str(call_id or ""),
                "name": str(name or ""),
                "arguments": _short_arguments(arguments),
            }
        )
    return result


def tool_summary(content: Any, *, max_chars: int) -> str:
    """Однострочная отредактированная сводка результата инструмента."""
    text = " ".join(str(content or "").split())
    return redact_for_storage(text, max_chars=max_chars)


def _default_channel(source: str) -> Optional[str]:
    """Канал по умолчанию для локального источника (``cli``/``local``)."""
    if source in _CLI_LIKE_SOURCES:
        return "cli"
    if source in ("chat", "tui"):
        return "local"
    return None


class TurnJournal:
    """Запись ходов в журнал ``state.db`` (best-effort, один писатель).

    ``config`` — секция ``memory.sessions``: ``tool_summary_chars``,
    ``message_max_chars``, ``max_messages_per_session``, ``journal``,
    ``summaries``. Флаг ``enabled`` проверяет вызывающий (точка хода);
    сам журнал пишет, если ``config.journal`` истинно.

    ``summary_updater`` — опциональный callback ``summary_updater(session_id)``,
    вызывается после успешной записи хода при ``config.summaries``;
    синхронный, best-effort (исключение → WARNING без текста).
    """

    def __init__(
        self,
        store: SessionStore,
        *,
        config: Optional[SessionsConfig] = None,
        summary_updater: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.store = store
        self.config = config or SessionsConfig()
        self.summary_updater = summary_updater

    # --- сессия ---------------------------------------------------------

    def ensure_session(
        self,
        session_id: str,
        *,
        source: str = "cli",
        model: Optional[str] = None,
    ) -> None:
        """Идемпотентно создать сессию журнала (best-effort)."""
        try:
            self.store.ensure_session(session_id, source=source, model=model)
        except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
            log.warning("Журнал: сессия не создана (%s)", type(exc).__name__)

    # --- метаданные -----------------------------------------------------

    def _resolve_meta(
        self,
        origin: Any,
        *,
        source: Optional[str],
        channel: Optional[str],
        chat_type: Optional[str],
        chat_id: Optional[str],
        thread_id: Optional[str],
        author_id: Optional[str],
        author_name: Optional[str],
    ) -> dict[str, Any]:
        """Свести метаданные из ``origin`` и явных аргументов (явные важнее)."""
        meta: dict[str, Any] = {
            field: _field(origin, field) for field in META_FIELDS
        }
        explicit = {
            "source": source,
            "channel": channel,
            "chat_type": chat_type,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "author_id": author_id,
            "author_name": author_name,
        }
        for key, value in explicit.items():
            if value is not None:
                meta[key] = value
        if not meta.get("source"):
            meta["source"] = "cli"
        meta["source"] = str(meta["source"])
        if not meta.get("channel"):
            if meta["source"] == "gateway":
                meta["channel"] = None
            else:
                meta["channel"] = _default_channel(meta["source"])
        if meta["channel"] is not None:
            meta["channel"] = str(meta["channel"])
        for key in ("chat_type", "chat_id", "thread_id", "author_id", "author_name"):
            if meta.get(key) is not None:
                meta[key] = str(meta[key])
        return meta

    # --- отбор сообщений хода -------------------------------------------

    def _select_new(
        self,
        result: Any,
        history: Optional[Iterable[Any]],
        *,
        session_id: Optional[str] = None,
        resume: bool = False,
    ) -> Optional[list[Any]]:
        """Новые сообщения хода: suffix ``result.messages`` после ``history``.

        ``None`` — fallback (пустой ``result.messages`` или сообщения-словари
        FakeTurn, а не объекты цикла). При ``resume`` без ``history`` уже
        записанный журнал сессии не дублируется: отбрасывается столько же
        ведущих сообщений, сколько журнальных записей уже есть в сессии.
        """
        messages = list(_field(result, "messages", None) or [])
        if not messages or not any(_is_message(m) for m in messages):
            return None
        history_list = list(history or [])
        if not history_list:
            if resume and session_id:
                try:
                    existing = self.store.count_session_meta(session_id)
                except Exception:  # noqa: BLE001 — без счётчика не режем
                    existing = 0
                if existing > 0 and len(messages) > existing:
                    return messages[existing:]
            return messages
        history_ids = {id(item) for item in history_list}
        last_seen = -1
        for index, message in enumerate(messages):
            if id(message) in history_ids:
                last_seen = index
        if last_seen == -1:
            return messages
        return messages[last_seen + 1 :]

    # --- запись хода ----------------------------------------------------

    def record_turn(
        self,
        session_id: str,
        *,
        prompt: Optional[str] = None,
        result: Any = None,
        history: Optional[Iterable[Any]] = None,
        resume: bool = False,
        origin: Any = None,
        source: Optional[str] = None,
        channel: Optional[str] = None,
        chat_type: Optional[str] = None,
        chat_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        author_id: Optional[str] = None,
        author_name: Optional[str] = None,
        model: Optional[str] = None,
    ) -> dict[str, int]:
        """Записать новый ход в журнал; вернуть счётчики записанного.

        Результат: ``{"ok", "messages", "user", "assistant", "tool"}``.
        Никогда не бросает: ошибка → WARNING без текста сообщения и
        ``ok=0``.
        """
        counts = {"ok": 0, "messages": 0, "user": 0, "assistant": 0, "tool": 0}
        try:
            if not self.config.journal:
                return counts
            meta = self._resolve_meta(
                origin,
                source=source,
                channel=channel,
                chat_type=chat_type,
                chat_id=chat_id,
                thread_id=thread_id,
                author_id=author_id,
                author_name=author_name,
            )
            self.store.ensure_session(
                session_id, source=meta["source"], model=model
            )
            now = utcnow().isoformat()
            selected = self._select_new(
                result, history, session_id=session_id, resume=resume
            )
            if selected is None:
                selected = self._fallback_items(prompt, result, resume=resume)
            prompt_text = scrub_memory_context(str(prompt or ""))
            for message in selected:
                role = str(_field(message, "role", "") or "")
                if role not in JOURNAL_ROLES:
                    continue
                if resume and role == "user":
                    cleaned = scrub_memory_context(str(_field(message, "content", "") or ""))
                    if prompt_text and cleaned == prompt_text:
                        continue
                self._write_one(session_id, message, meta, now)
                counts[role] += 1
                counts["messages"] += 1
            if counts["messages"] > 0:
                self._soft_cap(session_id)
                self._update_summary(session_id)
            counts["ok"] = 1
            return counts
        except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
            # Текст исключения может содержать фрагменты сообщения — пишем
            # только тип ошибки.
            log.warning("Журнал хода не записан (%s)", type(exc).__name__)
            counts["ok"] = 0
            return counts

    def _fallback_items(
        self, prompt: Optional[str], result: Any, *, resume: bool
    ) -> list[Any]:
        """Fallback для FakeTurn/пустых ``result.messages``."""
        items: list[Any] = []
        if not resume and prompt:
            items.append({"role": "user", "content": prompt})
        final = _field(result, "final_response", None)
        if final:
            items.append({"role": "assistant", "content": final})
        return items

    def _write_one(
        self,
        session_id: str,
        message: Any,
        meta: dict[str, Any],
        now: str,
    ) -> None:
        """Записать одно сообщение с редакцией и лимитами."""
        role = str(_field(message, "role", "") or "")
        raw_content = _field(message, "content", None)
        message_meta = dict(meta)
        message_meta["created_at"] = now
        if role == "user":
            cleaned = scrub_memory_context(str(raw_content or ""))
            content = redact_for_storage(
                cleaned, max_chars=self.config.message_max_chars
            )
            self.store.add_message(
                session_id,
                "user",
                content,
                created_at=now,
                meta=message_meta,
            )
            return
        if role == "assistant":
            content = redact_for_storage(
                str(raw_content or ""), max_chars=self.config.message_max_chars
            )
            tool_calls = short_tool_calls(_field(message, "tool_calls", None))
            self.store.add_message(
                session_id,
                "assistant",
                content or None,
                tool_calls=tool_calls or None,
                created_at=now,
                meta=message_meta,
            )
            return
        # tool: однострочная сводка результата
        tool_name = _field(message, "tool_name", None)
        tool_call_id = _field(message, "tool_call_id", None)
        summary = tool_summary(
            raw_content, max_chars=self.config.tool_summary_chars
        )
        if tool_name == DELEGATE_TOOL:
            message_meta["source"] = "subagent"
        self.store.add_message(
            session_id,
            "tool",
            summary,
            tool_name=str(tool_name) if tool_name else None,
            tool_call_id=str(tool_call_id) if tool_call_id else None,
            created_at=now,
            meta=message_meta,
        )

    def _soft_cap(self, session_id: str) -> None:
        """Мягкий предел числа журнальных сообщений в сессии."""
        cap = int(self.config.max_messages_per_session or 0)
        if cap > 0:
            self.store.trim_journal_session(session_id, cap)

    def _update_summary(self, session_id: str) -> None:
        """Обновить саммари сессии (best-effort, если задан callback)."""
        if not self.config.summaries or self.summary_updater is None:
            return
        try:
            self.summary_updater(session_id)
        except Exception as exc:  # noqa: BLE001 — саммари не роняет ход
            log.warning("Журнал: саммари не обновлено (%s)", type(exc).__name__)


__all__ = [
    "DELEGATE_TOOL",
    "GATEWAY_CHANNELS",
    "JOURNAL_ROLES",
    "META_FIELDS",
    "SOURCES",
    "TOOL_ARGUMENTS_PREVIEW_CHARS",
    "TurnJournal",
    "short_tool_calls",
    "tool_summary",
]
