"""Файловый провайдер памяти: факты и дайджесты ходов в профиле.

Хранилище — JSONL в домашнем каталоге профиля (``<профиль>/memory/``):
одна запись на строку. Файл только дописывается; при превышении предела
записей уплотняется атомарно. Битые строки пропускаются, поэтому частично
повреждённый файл не делает память нечитаемой.

Рядом — производный индекс ``memory.db`` (SQLite FTS5, :mod:`prokop.memory.store`):
он ускоряет поиск и даёт структуру актуальности. Индекс **догоняет** файл:

- watermark ``(размер, mtime_ns)`` в ``memory_meta`` позволяет не читать JSONL,
  когда он не менялся;
- миграция выполняется только при изменении файла или пустом индексе;
- ``_append`` дописывает файл и делает upsert одной записи в индекс;
- любая ошибка SQLite — WARNING и прозрачный откат на прежний путь по файлу
  (``retrieval="legacy"`` полностью выключает индекс: одна строка конфига).

Источник истины — JSONL; индекс можно удалить в любой момент.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import MemoryProvider, normalize_key, one_line
from prokop.memory.recall import LOCAL as RECALL_LOCAL
from prokop.memory.recall import format_recall_block, recall
from prokop.memory.redact import redact_for_storage
from prokop.memory.resolver import ForgetReport, forget as forget_memory, resolve
from prokop.memory.retrieval import (
    MIN_TOKEN_LENGTH,  # реэкспорт: прежнее место константы (переехала в retrieval)
    RetrievalConfig,
    rank,
    render_block,
    select_parts,
    tokens,
)
from prokop.memory.settings import SessionsConfig, SourcesConfig
from prokop.memory.sources import (
    DM_CHAT_TYPES,
    SourceMemory,
    SourceStore,
    make_source_key,
    parse_source_key,
)
from prokop.memory.store import DB_FILENAME as INDEX_FILENAME
from prokop.memory.store import (
    JSONL_WATERMARK_KEY,
    MemoryStore,
    normalize_allowed_sources,
    source_allowed,
)
from prokop.paths import replace_file, sources_database_path
from prokop.timeutil import utcnow

log = get_logger("memory.file")

#: Каталог памяти внутри профиля.
MEMORY_DIR = "memory"

#: Имя файла хранилища по умолчанию.
MEMORY_FILENAME = "memory.jsonl"

#: Режимы поиска: ``index`` — гибрид по индексу, ``legacy`` — по файлу.
RETRIEVAL_MODES = ("index", "legacy")

#: Предел числа записей по умолчанию.
DEFAULT_MAX_RECORDS = 2000

#: Сколько записей возвращать в подгрузке по умолчанию.
DEFAULT_PREFETCH_LIMIT = 5

#: Сколько символов стороны хода попадает в дайджест.
DEFAULT_TURN_LIMIT = 600

#: Бюджет блока предзагрузки (символы).
DEFAULT_BUDGET_CHARS = 2000

#: Порог релевантности гибридного отбора.
DEFAULT_MIN_SCORE = 0.35

#: Во сколько раз больше кандидатов брать из индекса, чем нужно на выходе.
CANDIDATE_FACTOR = 8

#: Минимум кандидатов, запрашиваемых у индекса.
MIN_CANDIDATES = 50

#: Максимальная длина ключа факта (символы).
KEY_MAX_LENGTH = 256

#: Максимальная длина значения факта (символы).
VALUE_MAX_LENGTH = 4000

#: Максимальная длина заметки источника (символы).
NOTE_VALUE_MAX_LENGTH = 1000

#: Сентинел «не передан»: отличить явный ``allowed_sources=None`` от значения по умолчанию.
_SCOPE_DEFAULT = object()

#: Минимальная длина токена, учитываемого при подборе.
#: (каноническая реализация — :mod:`prokop.memory.retrieval`)


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value) if value > 0 else default


def _mode(value: Any) -> str:
    """Режим поиска: неизвестное значение сводится к ``index``."""
    text = str(value or "").strip().lower()
    return text if text in RETRIEVAL_MODES else "index"


class FileMemoryProvider(MemoryProvider):
    """Постоянная память профиля: JSONL + производный индекс SQLite."""

    name = "file"

    def __init__(
        self,
        home: Path,
        *,
        filename: str = MEMORY_FILENAME,
        max_records: int = DEFAULT_MAX_RECORDS,
        prefetch_limit: int = DEFAULT_PREFETCH_LIMIT,
        turn_limit: int = DEFAULT_TURN_LIMIT,
        session_id: Optional[str] = None,
        index_path: Optional[Path] = None,
        retrieval: str = "index",
        budget_chars: int = DEFAULT_BUDGET_CHARS,
        digest_ttl_days: int = 0,
        min_score: float = DEFAULT_MIN_SCORE,
        sessions_config: Optional[SessionsConfig] = None,
        sources_config: Optional[SourcesConfig] = None,
        state_db_path: Optional[Path] = None,
        sources_db_path: Optional[Path] = None,
    ) -> None:
        self.home = Path(home)
        self.path = self.home / MEMORY_DIR / filename
        self.max_records = int(max_records)
        self.prefetch_limit = int(prefetch_limit)
        self.turn_limit = int(turn_limit)
        self.session_id = session_id
        self.index_path = (
            Path(index_path)
            if index_path is not None
            else self.home / MEMORY_DIR / INDEX_FILENAME
        )
        self.retrieval = _mode(retrieval)
        self.budget_chars = _positive_int(budget_chars, DEFAULT_BUDGET_CHARS)
        self.digest_ttl_days = max(int(digest_ttl_days or 0), 0)
        self.min_score = float(min_score)
        self.sessions_config = sessions_config or SessionsConfig()
        self.sources_config = sources_config or SourcesConfig()
        self.state_db_path = (
            Path(state_db_path)
            if state_db_path is not None
            else self.home / "state.db"
        )
        self.sources_db_path = (
            Path(sources_db_path)
            if sources_db_path is not None
            else sources_database_path(self.home)
        )
        self.agent_context: Optional[dict[str, Any]] = None
        self.platform: Optional[str] = None
        self._scope_known = False
        self._source_memory_obj: Optional[SourceMemory] = None
        if self.sources_config.enabled:
            self._source_memory_obj = SourceMemory(
                SourceStore(self.sources_db_path), config=self.sources_config
            )
        self._store: Optional[MemoryStore] = None
        self._index_broken = False

    # ── контракт ──────────────────────────────────────────────────

    def init(
        self,
        *,
        session_id: Optional[str] = None,
        home: Optional[str] = None,
        platform: Optional[str] = None,
        agent_context: Optional[dict[str, Any]] = None,
        agent_identity: Optional[dict[str, Any]] = None,
    ) -> None:
        if session_id:
            self.session_id = session_id
        if platform:
            self.platform = str(platform)
        if agent_context is not None:
            self.agent_context = (
                dict(agent_context) if isinstance(agent_context, dict) else {}
            )
            self._scope_known = True
            if not self.platform:
                ctx_platform = self.agent_context.get("platform")
                if ctx_platform:
                    self.platform = str(ctx_platform)

    # ── scope источника (память 3.0) ──────────────────────────────

    def current_source_key(self) -> Optional[str]:
        """Ключ текущего gateway-чата (``None`` вне gateway/для локального хода)."""
        ctx = self.agent_context or {}
        key = ctx.get("source_key")
        if key:
            return str(key)
        chat_type = ctx.get("chat_type")
        chat_id = ctx.get("chat_id")
        platform = ctx.get("platform") or self.platform
        if (
            platform
            and chat_type
            and chat_id
            and str(chat_type).lower() != "local"
        ):
            return make_source_key(platform, chat_type, chat_id)
        return None

    def _is_dm(self) -> bool:
        """Текущий gateway-чат — личная переписка."""
        ctx = self.agent_context or {}
        chat_type = str(ctx.get("chat_type") or "").lower()
        if chat_type in DM_CHAT_TYPES:
            return True
        key = self.current_source_key()
        if not key:
            return False
        try:
            _platform, key_type, _chat_id = parse_source_key(key)
        except ValueError:
            return False
        return str(key_type).lower() in DM_CHAT_TYPES

    def _allowed_sources(self) -> Optional[list[Optional[str]]]:
        """Фильтр фактов по scope; ``None`` — старый вызов без контекста."""
        if not self._scope_known:
            return None
        key = self.current_source_key()
        if key:
            return [None, "", key]
        return [None, ""]

    def is_available(self) -> bool:
        return True

    def system_prompt_block(self) -> str:
        return (
            "У агента есть постоянная память профиля, переживающая перезапуск. "
            "Факты сохраняются инструментом memory_save, ищутся memory_search, "
            "удаляются memory_forget."
        )

    async def prefetch(self, query: str) -> str:
        """Готовый текст предзагрузки; бюджет блока действует в обоих режимах."""
        return render_block(
            self.prefetch_parts(query), budget_chars=self.budget_chars
        )

    def prefetch_parts(self, query: str = "") -> list[dict[str, Any]]:
        """Структурные части предзагрузки: факты/дайджесты и блоки 3.0.

        При ``memory.sessions.enabled`` добавляется блок прошлых сессий
        (``Из прошлых сессий:``), при ``memory.sources.enabled`` — карточка
        текущего источника (``Источник:``). Выключенные секции не меняют
        прежний ответ 0.18.1.
        """
        parts = list(self._base_parts(query))
        if self.sources_config.enabled:
            card = self._source_card()
            if card:
                parts.append({"kind": "text", "key": None, "text": card})
        if self.sessions_config.enabled and self.sessions_config.summaries:
            block = self._recall_block(query)
            if block:
                parts.append({"kind": "text", "key": None, "text": block})
        return parts

    def _base_parts(self, query: str = "") -> list[dict[str, Any]]:
        """Факты/дайджесты: индексный отбор или легаси-путь (с фильтром scope)."""
        store = self._index()
        if store is None:
            return self._legacy_parts(query)
        try:
            candidates = store.candidates(
                query,
                limit=self._candidate_limit(),
                allowed_sources=self._allowed_sources(),
            )
        except sqlite3.Error as exc:
            self._disable_index("поиск в индексе не удался", exc)
            return self._legacy_parts(query)
        records = resolve(
            candidates, now=utcnow(), digest_ttl_days=self.digest_ttl_days
        )
        return select_parts(records, query, self._retrieval_config())

    def _source_card(self) -> str:
        """Карточка текущего источника для впрыска (группы/каналы, ЛС по флагу)."""
        key = self.current_source_key()
        if not key:
            return ""
        if self._is_dm():
            if not self.sources_config.inject_dm:
                return ""
        elif not self.sources_config.inject:
            return ""
        memory = self._source_memory_obj
        if memory is None:
            return ""
        try:
            card = memory.render_card(
                key, max_chars=self.sources_config.prompt_budget_chars
            )
        except Exception as exc:  # noqa: BLE001 — карточка не роняет ход
            log.warning("Карточка источника недоступна (%s)", type(exc).__name__)
            return ""
        return card if card and card.strip() else ""

    def _recall_block(self, query: str) -> str:
        """Блок прошлых сессий (``Из прошлых сессий:``) в бюджете recall."""
        if not query or not str(query).strip():
            return ""
        if not self.state_db_path.exists():
            return ""
        key = self.current_source_key()
        limit = int(self.sessions_config.recall_limit or 0)
        if limit <= 0:
            return ""
        store = None
        try:
            from prokop.store.sessions import SessionStore

            store = SessionStore(
                self.state_db_path.parent, self.state_db_path.name
            )
            if key:
                hits = recall(store, query, scope=key, limit=limit)
                if self._is_dm():
                    hits = self._merge_hits(
                        hits,
                        recall(store, query, scope=RECALL_LOCAL, limit=limit),
                        limit=limit,
                    )
            else:
                hits = recall(store, query, scope=RECALL_LOCAL, limit=limit)
            if not hits:
                return ""
            return format_recall_block(
                hits, max_chars=self.sessions_config.recall_budget_chars
            )
        except Exception as exc:  # noqa: BLE001 — recall не роняет ход
            log.warning("Recall прошлых сессий недоступен (%s)", type(exc).__name__)
            return ""
        finally:
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()

    @staticmethod
    def _merge_hits(
        first: list[dict[str, Any]],
        second: list[dict[str, Any]],
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Слить хиты DM (текущий чат + локальные) без дублей по сессии."""
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for hit in [*first, *second]:
            session_id = str(hit.get("session_id") or "")
            if session_id and session_id in seen:
                continue
            if session_id:
                seen.add(session_id)
            merged.append(hit)
            if len(merged) >= limit:
                break
        return merged

    async def sync_turn(
        self,
        user_message: str,
        assistant_message: str,
        messages: list[dict[str, Any]],
    ) -> None:
        digest = self._digest(user_message, assistant_message)
        if digest:
            self._append({"kind": "turn", "value": digest, "session": self.session_id})

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": "memory_save",
                    "description": "Сохранить факт в постоянную память профиля.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string", "description": "Ключ факта"},
                            "value": {"type": "string", "description": "Значение факта"},
                        },
                        "required": ["key", "value"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "memory_search",
                    "description": "Найти записи в постоянной памяти по запросу.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Поисковый запрос"},
                            "limit": {"type": "integer", "description": "Сколько записей вернуть"},
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "memory_forget",
                    "description": "Удалить факт из постоянной памяти по ключу.",
                    "parameters": {
                        "type": "object",
                        "properties": {"key": {"type": "string", "description": "Ключ факта"}},
                        "required": ["key"],
                    },
                },
            },
        ]
        if self.sources_config.enabled:
            schemas.extend(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "source_note",
                            "description": (
                                "Сохранить заметку о текущем чате-источнике "
                                "(только в gateway-чате)."
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "key": {
                                        "type": "string",
                                        "description": "Ключ заметки",
                                    },
                                    "value": {
                                        "type": "string",
                                        "description": "Значение заметки",
                                    },
                                },
                                "required": ["key", "value"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "source_read",
                            "description": (
                                "Прочитать карточку, участников и заметки "
                                "текущего чата-источника."
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "query": {
                                        "type": "string",
                                        "description": "Фильтр по участникам/заметкам",
                                    },
                                    "limit": {
                                        "type": "integer",
                                        "description": "Сколько записей вернуть",
                                    },
                                },
                            },
                        },
                    },
                ]
            )
        return schemas

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> str:
        try:
            if name == "memory_save":
                # Ключ — одна строка без переводов строк; значение тоже одной
                # строкой: одна запись = одна строка предзагрузки.
                key = one_line(args.get("key"))
                if not key:
                    return json.dumps({"error": "не задан ключ"}, ensure_ascii=False)
                if len(key) > KEY_MAX_LENGTH:
                    return json.dumps(
                        {"error": f"ключ длиннее {KEY_MAX_LENGTH} символов"},
                        ensure_ascii=False,
                    )
                value = one_line(args.get("value"))
                if not value:
                    return json.dumps({"error": "пустое значение"}, ensure_ascii=False)
                if len(value) > VALUE_MAX_LENGTH:
                    return json.dumps(
                        {"error": f"значение длиннее {VALUE_MAX_LENGTH} символов"},
                        ensure_ascii=False,
                    )
                payload: dict[str, Any] = {
                    "kind": "fact",
                    "key": key,
                    "value": value,
                    "session": self.session_id,
                }
                source_key = (
                    self.current_source_key()
                    if self.sources_config.enabled
                    else None
                )
                if source_key:
                    payload["source"] = source_key
                self._append(payload)
                answer: dict[str, Any] = {"ok": True, "key": key}
                if source_key:
                    answer["source"] = source_key
                return json.dumps(answer, ensure_ascii=False)

            if name == "memory_search":
                query = str(args.get("query") or "")
                limit = _positive_int(args.get("limit"), self.prefetch_limit)
                records = self.search(query, limit=limit)
                return json.dumps(
                    {"query": query, "records": records, "count": len(records)},
                    ensure_ascii=False,
                )

            if name == "memory_forget":
                key = str(args.get("key") or "").strip()
                if not key:
                    return json.dumps({"error": "не задан ключ"}, ensure_ascii=False)
                return json.dumps(
                    {"ok": self.forget(key), "key": key}, ensure_ascii=False
                )

            if name == "source_note":
                return self._tool_source_note(args)

            if name == "source_read":
                return self._tool_source_read(args)
        except Exception as exc:  # noqa: BLE001 — ошибка инструмента не роняет ход
            log.warning("Инструмент памяти %s завершился ошибкой: %s", name, exc)
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

        return await super().handle_tool_call(name, args)

    def _tool_source_note(self, args: dict[str, Any]) -> str:
        """Инструмент ``source_note``: заметка о текущем gateway-чате."""
        if not self.sources_config.enabled:
            return json.dumps({"error": "память источников выключена"}, ensure_ascii=False)
        source_key = self.current_source_key()
        if not source_key:
            return json.dumps(
                {"error": "source_note доступен только в чате источника (gateway)"},
                ensure_ascii=False,
            )
        key = one_line(args.get("key"))
        if not key:
            return json.dumps({"error": "не задан ключ"}, ensure_ascii=False)
        if len(key) > KEY_MAX_LENGTH:
            return json.dumps(
                {"error": f"ключ длиннее {KEY_MAX_LENGTH} символов"},
                ensure_ascii=False,
            )
        value = one_line(args.get("value"))
        if not value:
            return json.dumps({"error": "пустое значение"}, ensure_ascii=False)
        if len(value) > NOTE_VALUE_MAX_LENGTH:
            return json.dumps(
                {"error": f"значение длиннее {NOTE_VALUE_MAX_LENGTH} символов"},
                ensure_ascii=False,
            )
        value = redact_for_storage(value, max_chars=NOTE_VALUE_MAX_LENGTH)
        memory = self._source_memory_obj
        if memory is None:
            return json.dumps(
                {"error": "память источников не инициализирована"}, ensure_ascii=False
            )
        note = memory.set_note(source_key, key, value)
        if note is None:
            return json.dumps({"error": "пустое значение"}, ensure_ascii=False)
        return json.dumps(
            {"ok": True, "source_key": source_key, "key": key},
            ensure_ascii=False,
        )

    def _tool_source_read(self, args: dict[str, Any]) -> str:
        """Инструмент ``source_read``: карточка, участники и заметки чата."""
        if not self.sources_config.enabled:
            return json.dumps({"error": "память источников выключена"}, ensure_ascii=False)
        source_key = self.current_source_key()
        if not source_key:
            return json.dumps(
                {"error": "source_read доступен только в чате источника (gateway)"},
                ensure_ascii=False,
            )
        memory = self._source_memory_obj
        if memory is None:
            return json.dumps(
                {"error": "память источников не инициализирована"}, ensure_ascii=False
            )
        query = str(args.get("query") or "").strip().casefold()
        limit = _positive_int(args.get("limit"), 0)
        source = memory.get_source(source_key)
        participants = memory.participants(source_key)
        notes = memory.notes(source_key)
        if query:
            participants = [
                row
                for row in participants
                if query
                in " ".join(
                    str(row.get(field) or "")
                    for field in ("user_id", "name", "username")
                ).casefold()
            ]
            notes = [
                row
                for row in notes
                if query
                in f"{row.get('key') or ''} {row.get('value') or ''}".casefold()
            ]
        if limit > 0:
            participants = participants[:limit]
            notes = notes[:limit]
        card = memory.render_card(
            source_key, max_chars=self.sources_config.prompt_budget_chars
        )
        return json.dumps(
            {
                "source_key": source_key,
                "found": source is not None,
                "source": source,
                "card": card,
                "participants": participants,
                "notes": notes,
                "participants_count": len(participants),
                "notes_count": len(notes),
            },
            ensure_ascii=False,
            default=str,
        )

    def backup_paths(self) -> list[str]:
        """Файл памяти и индекс: оба нужны для полного снимка профиля."""
        paths = [str(self.path), str(self.index_path)]
        if self.sources_config.enabled:
            paths.append(str(self.sources_db_path))
        return paths

    async def shutdown(self) -> None:
        """Закрыть соединение с индексом (файл — источник истины)."""
        self._close_store()
        memory = self._source_memory_obj
        if memory is not None:
            close = getattr(getattr(memory, "store", None), "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()

    # ── публичное (CLI, тесты) ────────────────────────────────────

    def facts(self) -> list[dict[str, Any]]:
        """Факты: актуальное значение каждого ключа, свежие первыми."""
        records = self._active_records()
        resolved = resolve(
            records, now=utcnow(), digest_ttl_days=self.digest_ttl_days
        )
        return [item.as_mapping() for item in resolved if item.kind == "fact"]

    def search(
        self,
        query: str,
        *,
        limit: Optional[int] = None,
        allowed_sources: Any = _SCOPE_DEFAULT,
    ) -> list[dict[str, Any]]:
        """Найти записи по запросу (по умолчанию — предел подгрузки).

        ``allowed_sources`` — фильтр scope для инструмента ``memory_search``;
        без явного значения берётся scope текущего хода (старый вызов без
        контекста фильтра не применяет).
        """
        wanted = self.prefetch_limit if limit is None else max(int(limit), 0)
        allowed = (
            self._allowed_sources()
            if allowed_sources is _SCOPE_DEFAULT
            else allowed_sources
        )
        store = self._index()
        if store is None:
            return self._relevant(query, limit=wanted, allowed_sources=allowed)
        try:
            candidates = store.candidates(
                query,
                limit=self._candidate_limit(wanted),
                allowed_sources=allowed,
            )
        except sqlite3.Error as exc:
            self._disable_index("поиск в индексе не удался", exc)
            return self._relevant(query, limit=wanted, allowed_sources=allowed)
        records = resolve(
            candidates, now=utcnow(), digest_ttl_days=self.digest_ttl_days
        )
        config = self._retrieval_config(limit=wanted)
        return [
            record.as_mapping() for _score, record in rank(records, query, config)
        ]

    def forget(self, key: str, *, all: bool = False) -> bool:
        """Удалить факт по ключу; ``True`` — что-то действительно убрано.

        Совместимая сигнатура: подробности (сколько ушло из каждого хранилища)
        отдаёт :meth:`forget_report`.
        """
        return self.forget_report(key, all=all).total > 0

    def forget_report(self, key: str, *, all: bool = False) -> ForgetReport:
        """Полное забывание через :func:`prokop.memory.resolver.forget`.

        Пути передаются фактические: провайдер может работать с нестандартным
        именем файла памяти или расположением индекса. При включённых секциях
        3.0 дополнительно чистятся саммари/заметки, содержащие забытый ключ.
        """
        report = forget_memory(
            self.home,
            key,
            all=all,
            sessions_db=self.state_db_path,
            jsonl=self.path,
            index_db=self.index_path,
        )
        # Индекс пересобран резолвером в отдельном соединении: закрываем своё,
        # ставим watermark по факту — следующий доступ не будет пересобирать.
        self._close_store()
        self._sync_watermark()
        if not all and key:
            if self.sessions_config.enabled:
                self._forget_summaries_for_key(key)
            if self.sources_config.enabled:
                self._forget_source_notes_for_key(key)
        return report

    def _forget_summaries_for_key(self, key: str) -> int:
        """Удалить саммари, в тексте которых встречается забытый ключ."""
        if not self.state_db_path.exists():
            return 0
        needle = normalize_key(key)
        if not needle:
            return 0
        store = None
        removed = 0
        try:
            from prokop.store.sessions import SessionStore

            store = SessionStore(
                self.state_db_path.parent, self.state_db_path.name
            )
            rows = store.connection().execute(
                "SELECT session_id, summary FROM session_summaries"
            ).fetchall()
            for row in rows:
                text = str(row["summary"] or "").casefold()
                if needle in text:
                    if store.delete_summary(str(row["session_id"])):
                        removed += 1
        except Exception as exc:  # noqa: BLE001 — чистка саммари не роняет forget
            log.warning("Саммари по ключу не очищены (%s)", type(exc).__name__)
        finally:
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
        return removed

    def _forget_source_notes_for_key(self, key: str) -> int:
        """Удалить заметки источников с забытым ключом (без создания БД)."""
        memory = self._source_memory_obj
        if memory is None:
            return 0
        needle = normalize_key(key)
        removed = 0
        try:
            for source in memory.list_sources():
                source_key = str(source.get("source_key") or "")
                if not source_key:
                    continue
                for note in memory.notes(source_key):
                    if normalize_key(note.get("key")) == needle:
                        if memory.store.delete_note(source_key, str(note.get("key"))):
                            removed += 1
        except Exception as exc:  # noqa: BLE001 — чистка заметок не роняет forget
            log.warning("Заметки источников не очищены (%s)", type(exc).__name__)
        return removed

    def forget_source(self, source_key: str) -> dict[str, int]:
        """Забыть один источник: scoped-факты, журнал, метаданные и саммари.

        Чистит JSONL/индекс памяти (записи с ``source == source_key``) и
        ``state.db`` (сообщения/``message_meta``/саммари этого чата). Без
        файлов возвращает нули и не создаёт базы. ``sources.db`` чистит
        вызывающий (CLI/обвязка) через :class:`SourceStore`.
        """
        key = str(source_key)
        removed = {
            "jsonl": 0,
            "index": 0,
            "messages": 0,
            "meta": 0,
            "summaries": 0,
        }
        if self.path.exists():
            records = self._read()
            kept = [
                record
                for record in records
                if str(record.get("source") or "") != key
            ]
            dropped = len(records) - len(kept)
            if dropped:
                self._rewrite(kept)
                removed["jsonl"] = dropped
                self._close_store()
                if self.index_path.exists():
                    try:
                        with MemoryStore(self.index_path) as store:
                            before = store.counts()["records"]
                            store.delete_all()
                            if self.path.exists():
                                store.migrate_jsonl(self.path)
                            store.rebuild_superseded()
                            removed["index"] = max(
                                before - store.counts()["records"], 0
                            )
                            store.set_meta(
                                JSONL_WATERMARK_KEY, self._file_stats() or ""
                            )
                    except sqlite3.Error as exc:
                        log.warning("Индекс памяти не пересобран: %s", exc)
        if self.state_db_path.exists():
            store = None
            try:
                from prokop.store.sessions import SessionStore

                store = SessionStore(
                    self.state_db_path.parent, self.state_db_path.name
                )
                counts = store.delete_journal_source(key)
                removed["messages"] = int(counts.get("messages") or 0)
                removed["meta"] = int(counts.get("meta") or 0)
                removed["summaries"] = int(counts.get("summaries") or 0)
            except ValueError:
                log.warning("Источник %s: некорректный ключ", key)
            except Exception as exc:  # noqa: BLE001 — чистка журнала не роняет forget
                log.warning("Журнал источника не очищен (%s)", type(exc).__name__)
            finally:
                if store is not None:
                    with contextlib.suppress(Exception):
                        store.close()
        return removed

    # ── индекс ────────────────────────────────────────────────────

    def _index(self, *, sync: bool = True) -> Optional[MemoryStore]:
        """Лениво открыть индекс и (по умолчанию) синхронизировать его с JSONL."""
        if self.retrieval != "index" or self._index_broken:
            return None
        need_sync = sync
        if self._store is None:
            if not self.path.exists() and not self.index_path.exists():
                return None  # пустой профиль: файлов не создаём
            try:
                self._store = MemoryStore(self.index_path)
            except sqlite3.Error as exc:
                self._disable_index("индекс памяти не открыт", exc)
                return None
            need_sync = True  # новое соединение: индекс мог отстать от файла
        if not need_sync:
            return self._store
        try:
            self._ensure_fresh(self._store)
        except sqlite3.Error as exc:
            self._disable_index("индекс памяти не синхронизирован", exc)
            return None
        return self._store

    def _ensure_fresh(self, store: MemoryStore) -> None:
        """Мигрировать JSONL в индекс, только если файл изменился или пуст."""
        stats = self._file_stats()
        stored = store.get_meta(JSONL_WATERMARK_KEY)
        if stats is not None and stats == stored and store.counts()["records"] > 0:
            return
        store.delete_all()
        if stats is not None:
            report = store.migrate_jsonl(self.path)
            store.rebuild_superseded()
            log.debug("Индекс памяти обновлён из JSONL: %s", report)
        store.set_meta(JSONL_WATERMARK_KEY, stats or "")

    def _index_append(self, payload: dict[str, Any]) -> None:
        """Best-effort upsert одной записи: файл уже дописан."""
        store = self._index(sync=False)
        if store is None:
            return
        try:
            if store.insert_record(payload) and payload.get("kind") == "fact":
                store.rebuild_superseded()
        except sqlite3.Error as exc:
            self._disable_index("запись в индекс не удалась", exc)

    def _record_watermark(self) -> None:
        stats = self._file_stats()
        store = self._store
        if store is None or stats is None:
            return
        with contextlib.suppress(sqlite3.Error):
            store.set_meta(JSONL_WATERMARK_KEY, stats)

    def _clear_watermark(self) -> None:
        store = self._store
        if store is None:
            return
        with contextlib.suppress(sqlite3.Error):
            store.set_meta(JSONL_WATERMARK_KEY, "")

    def _sync_watermark(self) -> None:
        """Поставить watermark по текущему файлу (после внешней пересборки).

        Резолвер пересобирает индекс в своём соединении и файл не меняет,
        поэтому watermark можно выставить сразу — без лишней пересборки при
        следующем доступе.
        """
        if self.retrieval != "index" or self._index_broken:
            return
        stats = self._file_stats()
        if stats is None or not self.index_path.exists():
            return
        try:
            with MemoryStore(self.index_path) as store:
                store.set_meta(JSONL_WATERMARK_KEY, stats)
        except sqlite3.Error as exc:
            log.warning("Watermark индекса не обновлён: %s", exc)

    def _file_stats(self) -> Optional[str]:
        """Отпечаток JSONL для watermark: размер и ``mtime_ns``."""
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return f"{stat.st_size}:{stat.st_mtime_ns}"

    def _disable_index(self, message: str, exc: BaseException) -> None:
        """Отключить индекс до конца жизни провайдера (прозрачный fallback)."""
        log.warning(
            "%s (%s): поиск пойдёт по файлу памяти (легаси-путь)", message, exc
        )
        self._index_broken = True
        store, self._store = self._store, None
        if store is not None:
            with contextlib.suppress(sqlite3.Error):
                store.close()

    def _close_store(self) -> None:
        store, self._store = self._store, None
        if store is not None:
            with contextlib.suppress(sqlite3.Error):
                store.close()

    def _candidate_limit(self, wanted: Optional[int] = None) -> int:
        base = self.prefetch_limit if wanted is None else int(wanted)
        return max(base * CANDIDATE_FACTOR, MIN_CANDIDATES)

    def _retrieval_config(self, *, limit: Optional[int] = None) -> RetrievalConfig:
        return RetrievalConfig(
            budget_chars=self.budget_chars,
            prefetch_limit=self.prefetch_limit if limit is None else int(limit),
            min_score=self.min_score,
            mode=self.retrieval,
        )

    def _active_records(self) -> list[Any]:
        """Актуальные записи: из индекса, при сбое — из файла."""
        store = self._index()
        if store is None:
            return self._read()
        try:
            return store.iter_active()
        except sqlite3.Error as exc:
            self._disable_index("чтение индекса не удалось", exc)
            return self._read()

    # ── хранилище ─────────────────────────────────────────────────

    def _legacy_parts(self, query: str = "") -> list[dict[str, Any]]:
        """Прежний путь: подбор по токенам прямо по JSONL."""
        parts: list[dict[str, Any]] = []
        for record in self._relevant(
            query,
            limit=self.prefetch_limit,
            allowed_sources=self._allowed_sources(),
        ):
            if record.get("kind") == "fact":
                parts.append(
                    {
                        "kind": "fact",
                        "key": str(record.get("key") or ""),
                        "text": str(record.get("value") or ""),
                    }
                )
            else:
                parts.append(
                    {
                        "kind": "digest",
                        "key": None,
                        "text": str(record.get("value") or ""),
                    }
                )
        return parts

    def _read(self) -> list[dict[str, Any]]:
        """Прочитать записи; битые строки пропускаются."""
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            log.warning("Память недоступна: %s", exc)
            return []

        records: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                records.append(data)
        return records

    def _append(self, record: dict[str, Any]) -> None:
        payload = {"at": datetime.now().isoformat(timespec="seconds"), **record}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("Не удалось записать в память: %s", exc)
            return
        self._index_append(payload)
        if self._compact_if_needed():
            self._clear_watermark()  # файл переписан: индекс пересоберётся
        else:
            self._record_watermark()

    def _rewrite(self, records: list[dict[str, Any]]) -> None:
        """Атомарно перезаписать хранилище (с одноразовой резервной копией)."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._backup_once()
            fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    for record in records:
                        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                replace_file(tmp_name, self.path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        except OSError as exc:
            log.warning("Не удалось перезаписать память: %s", exc)

    def _backup_once(self) -> None:
        """Одна резервная копия ``*.bak`` перед первой перезаписью в профиле.

        Включение файловой памяти ничего не удаляет и не перезаписывает: первая
        же перезапись (уплотнение или ``forget``) сохраняет предыдущую версию
        файла рядом. Повторные перезаписи копию не затирают.
        """
        backup = self.path.with_name(self.path.name + ".bak")
        if backup.exists() or not self.path.exists():
            return
        try:
            shutil.copyfile(self.path, backup)
        except OSError as exc:
            log.warning("Резервная копия памяти не создана: %s", exc)

    def _compact_if_needed(self) -> bool:
        """Уплотнить файл под ``max_records``; ``True`` — файл переписан."""
        if self.max_records <= 0:
            return False
        records = self._read()
        if len(records) <= self.max_records:
            return False
        self._rewrite(self._select_for_compaction(records))
        return True

    @staticmethod
    def _is_fact_record(record: dict[str, Any]) -> bool:
        """Факт: ``kind="fact"`` либо legacy-запись без ``kind``."""
        return record.get("kind") in (None, "", "fact")

    def _select_for_compaction(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Отобрать записи под ``max_records``: дайджесты вытесняются раньше фактов.

        Правило: ``keep = факты + дайджесты ≤ max_records``, где сначала
        вытесняются дайджесты (``kind != "fact"``), и только если их не хватает —
        самые старые факты. Внутри класса сохраняются самые свежие: по ``at``,
        при равенстве/отсутствии метки — по порядку в файле (позже = свежее).
        """
        limit = self.max_records
        if limit <= 0:
            return records

        entries = list(enumerate(records))

        def freshness(item: tuple[int, dict[str, Any]]) -> tuple[str, int]:
            index, record = item
            return str(record.get("at") or ""), index

        facts = [item for item in entries if self._is_fact_record(item[1])]
        turns = [item for item in entries if not self._is_fact_record(item[1])]

        kept_facts = sorted(facts, key=freshness)[-limit:]
        remaining = max(limit - len(kept_facts), 0)
        kept_turns = sorted(turns, key=freshness)[-remaining:] if remaining else []

        kept_indexes = {index for index, _record in kept_facts}
        kept_indexes.update(index for index, _record in kept_turns)
        return [
            record for index, record in entries if index in kept_indexes
        ]

    # ── подбор (легаси-путь) ──────────────────────────────────────

    @staticmethod
    def _latest_facts(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Последнее значение каждого ключа, свежие первыми.

        Свежесть определяется порядком в файле (запись только дописывается),
        а не меткой времени: метки имеют секундную точность и могут совпасть.
        Ключи сравниваются нормализованно (``normalize_key``).
        """
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for record in reversed(records):
            if record.get("kind") != "fact":
                continue
            key = normalize_key(record.get("key"))
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(record)
        return out

    @staticmethod
    def _latest_fact_indexes(records: list[dict[str, Any]]) -> dict[str, int]:
        """Индекс самой свежей записи факта по нормализованному ключу."""
        latest: dict[str, int] = {}
        for index, record in enumerate(records):
            if record.get("kind") != "fact":
                continue
            key = normalize_key(record.get("key"))
            if key:
                latest[key] = index
        return latest

    def _relevant(
        self,
        query: str,
        *,
        limit: int,
        allowed_sources: Optional[list[Optional[str]]] = None,
    ) -> list[dict[str, Any]]:
        records = self._read()
        allowed = normalize_allowed_sources(allowed_sources)
        if allowed is not None:
            records = [
                record
                for record in records
                if source_allowed(record.get("source"), allowed)
            ]
        if not records or limit <= 0:
            return []

        query_tokens = tokens(query)
        if not query_tokens:
            return self._latest_facts(records)[:limit]

        # Порядок в файле = порядок записи: больший индекс означает более
        # свежую запись и разрешает ничьи по оценке релевантности.
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, record in enumerate(records):
            text = f"{record.get('key') or ''} {record.get('value') or ''}"
            score = len(query_tokens & tokens(text))
            if score:
                scored.append((score, index, record))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        latest = self._latest_fact_indexes(records)
        out: list[dict[str, Any]] = []
        for _score, index, record in scored:
            if record.get("kind") == "fact":
                key = normalize_key(record.get("key"))
                if key and latest.get(key) != index:
                    continue  # устаревшее значение того же факта
            out.append(record)
            if len(out) >= limit:
                break
        return out

    def _digest(self, user_message: str, assistant_message: str) -> str:
        """Дайджест хода одной строкой: без переводов строк и повторных пробелов.

        Многострочный дайджест при печати в предзагрузке давал строки-продолжения
        вида ``- адрес: …``, которые неотличимы от фактов. Поэтому текст хода
        сплющивается до одной строки до обрезки по лимиту.
        """
        user = one_line(user_message, self.turn_limit)
        assistant = one_line(assistant_message, self.turn_limit)
        parts = []
        if user:
            parts.append(f"запрос: {user}")
        if assistant:
            parts.append(f"ответ: {assistant}")
        return " | ".join(parts)
