"""Файловый провайдер памяти: факты и дайджесты ходов в профиле.

Хранилище — JSONL в домашнем каталоге профиля (``<профиль>/memory/``):
одна запись на строку. Файл только дописывается; при превышении предела
записей уплотняется атомарно. Битые строки пропускаются, поэтому частично
повреждённый файл не делает память нечитаемой.

Релевантность подбирается по пересечению токенов запроса и текста записи —
без внешних сервисов и зависимостей.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import MemoryProvider, normalize_key, one_line, render_parts

log = get_logger("memory.file")

#: Каталог памяти внутри профиля.
MEMORY_DIR = "memory"

#: Имя файла хранилища по умолчанию.
MEMORY_FILENAME = "memory.jsonl"

#: Предел числа записей по умолчанию.
DEFAULT_MAX_RECORDS = 2000

#: Сколько записей возвращать в подгрузке по умолчанию.
DEFAULT_PREFETCH_LIMIT = 5

#: Сколько символов стороны хода попадает в дайджест.
DEFAULT_TURN_LIMIT = 600

#: Максимальная длина ключа факта (символы).
KEY_MAX_LENGTH = 256

#: Максимальная длина значения факта (символы).
VALUE_MAX_LENGTH = 4000

#: Минимальная длина токена, учитываемого при подборе.
MIN_TOKEN_LENGTH = 3

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _tokens(text: str) -> set[str]:
    """Токены текста (регистр не учитывается, поддержка кириллицы)."""
    return {
        token
        for token in _TOKEN_RE.findall((text or "").lower())
        if len(token) >= MIN_TOKEN_LENGTH
    }


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value) if value > 0 else default


#: Повторные пробельные символы (включая переводы строк) в дайджесте.
#: (реализация — ``prokop.memory.provider.one_line``)


class FileMemoryProvider(MemoryProvider):
    """Постоянная память профиля в файле JSONL."""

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
    ) -> None:
        self.home = Path(home)
        self.path = self.home / MEMORY_DIR / filename
        self.max_records = int(max_records)
        self.prefetch_limit = int(prefetch_limit)
        self.turn_limit = int(turn_limit)
        self.session_id = session_id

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

    def is_available(self) -> bool:
        return True

    def system_prompt_block(self) -> str:
        return (
            "У агента есть постоянная память профиля, переживающая перезапуск. "
            "Факты сохраняются инструментом memory_save, ищутся memory_search, "
            "удаляются memory_forget."
        )

    async def prefetch(self, query: str) -> str:
        """Готовый текст предзагрузки (рендер структурных частей)."""
        return render_parts(self.prefetch_parts(query))

    def prefetch_parts(self, query: str = "") -> list[dict[str, Any]]:
        """Структурные части предзагрузки: факты с настоящим ключом и дайджесты."""
        parts: list[dict[str, Any]] = []
        for record in self._relevant(query, limit=self.prefetch_limit):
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
        return [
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
                self._append(
                    {
                        "kind": "fact",
                        "key": key,
                        "value": value,
                        "session": self.session_id,
                    }
                )
                return json.dumps({"ok": True, "key": key}, ensure_ascii=False)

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
        except Exception as exc:  # noqa: BLE001 — ошибка инструмента не роняет ход
            log.warning("Инструмент памяти %s завершился ошибкой: %s", name, exc)
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

        return await super().handle_tool_call(name, args)

    def backup_paths(self) -> list[str]:
        return [str(self.path)]

    # ── публичное (CLI, тесты) ────────────────────────────────────

    def facts(self) -> list[dict[str, Any]]:
        """Факты: последнее значение каждого ключа, свежие первыми."""
        return self._latest_facts(self._read())

    def search(
        self, query: str, *, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Найти записи по запросу (по умолчанию — предел подгрузки)."""
        return self._relevant(
            query, limit=self.prefetch_limit if limit is None else limit
        )

    def forget(self, key: str) -> bool:
        """Удалить факт по ключу (сравнение через ``normalize_key``)."""
        wanted = normalize_key(key)
        if not wanted:
            return False
        records = self._read()
        kept = [
            record
            for record in records
            if not (
                record.get("kind") == "fact"
                and normalize_key(record.get("key")) == wanted
            )
        ]
        if len(kept) == len(records):
            return False
        self._rewrite(kept)
        return True

    # ── хранилище ─────────────────────────────────────────────────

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
        self._compact_if_needed()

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
                os.replace(tmp_name, self.path)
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

    def _compact_if_needed(self) -> None:
        if self.max_records <= 0:
            return
        records = self._read()
        if len(records) <= self.max_records:
            return
        self._rewrite(self._select_for_compaction(records))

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

    # ── подбор ────────────────────────────────────────────────────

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

    def _relevant(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        records = self._read()
        if not records or limit <= 0:
            return []

        query_tokens = _tokens(query)
        if not query_tokens:
            return self._latest_facts(records)[:limit]

        # Порядок в файле = порядок записи: больший индекс означает более
        # свежую запись и разрешает ничьи по оценке релевантности.
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, record in enumerate(records):
            text = f"{record.get('key') or ''} {record.get('value') or ''}"
            score = len(query_tokens & _tokens(text))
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
