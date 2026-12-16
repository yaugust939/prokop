"""Детерминированное саммари сессии (память 3.0, 0.19.0).

Саммари собирается без сети, модели и часов: два вызова :func:`summarize`
на одних и тех же данных дают одинаковую строку. Разделы идут в фиксированном
порядке:

``Сессия`` → ``Источник`` → ``Период`` → ``Тема`` → ``Участники`` →
``Что сделано`` → ``Открытые вопросы`` → ``Факты``.

Вход — строки/объекты из ``SessionStore``: сессия (``sessions``), сообщения
(``messages``) и метаданные (``message_meta``). Текст проходит редакцию
:func:`prokop.memory.redact.redact_for_storage`. Итог обрезается по бюджету
``max_chars`` по границе строки с многоточием.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from prokop.memory.redact import redact_for_storage
from prokop.memory.settings import SessionsConfig
from prokop.memory.store import lexeme, tokens_of
from prokop.store.sessions import SUMMARY_COLUMNS

#: Максимальная длина одного запроса user в разделе «Тема».
TOPIC_ITEM_CHARS = 160
#: Сколько первых запросов user попадает в «Тему».
TOPIC_ITEMS = 2
#: Сколько ключевых слов попадает в «Тему».
KEYWORD_LIMIT = 8
#: Пределы списков раздела «Что сделано».
TOOLS_LIMIT = 10
FILES_LIMIT = 5
LINKS_LIMIT = 5
#: Предел фактов в разделе «Факты».
FACTS_LIMIT = 5
#: Длина превью значения факта.
FACT_VALUE_CHARS = 80
#: Длина фрагмента открытого вопроса / маркера.
OPEN_ITEM_CHARS = 120

#: Каналы gateway (для выделения ``source_key``/``platform``).
GATEWAY_CHANNELS = ("max", "telegram", "vk")

#: Частые слова, не попадающие в ключевые слова.
STOP_WORDS = frozenset(
    {
        # русские
        "это", "этот", "эта", "эти", "того", "так", "там", "тут", "уже",
        "еще", "ещё", "или", "если", "когда", "где", "кто", "что", "как",
        "мне", "меня", "мой", "моя", "мои", "моё", "мое", "тебя", "тебе",
        "они", "она", "оно", "его", "ее", "её", "их", "все", "всё", "был",
        "была", "было", "были", "есть", "будет", "можно", "нужно", "надо",
        "нет", "для", "при", "про", "без", "над", "под", "через", "после",
        "перед", "между", "чтобы", "потому", "поэтому", "также", "только",
        "даже", "очень", "более", "менее", "свой", "своя", "свои", "сейчас",
        "потом", "здесь", "куда", "зачем", "почему", "какой", "какая",
        "какие", "каких", "такой", "такая", "такие", "него", "неё", "нее",
        "ним", "ними", "нас", "нам", "вас", "вам", "вы", "мы", "ты", "она",
        "пожалуйста", "давай", "дайте", "сделай", "скажи", "напиши",
        # английские
        "the", "and", "for", "with", "that", "this", "you", "are", "was",
        "were", "have", "has", "from", "not", "but", "can", "will", "what",
        "how", "why", "where", "who", "all", "any", "its", "it's", "our",
        "your", "please", "just", "into", "about", "there", "their", "them",
        "then", "than", "also", "been", "being", "would", "could", "should",
    }
)

#: Маркеры незавершённой работы в тексте сообщений.
OPEN_MARKERS = ("todo", "не завершено", "осталось", "следующий шаг")

#: Служебные токены-маркеры редакции, не попадающие в ключевые слова.
_REDACT_MARKERS = frozenset({"email", "phone", "digits", "redacted"})

#: Регулярка URL.
_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
#: Регулярка путей (POSIX/Windows, относительные файлы с расширением).
_PATH_RE = re.compile(
    r"(?<![\w:])"
    r"(?:"
    r"[A-Za-z]:\\[^\s\"'`<>|]+"
    r"|(?:\.{0,2}/)?(?:[\w.-]+/)+[\w.-]+(?:\.[A-Za-z0-9]{1,8})?"
    r"|[\w-]+\.(?:py|js|ts|tsx|jsx|md|json|ya?ml|toml|ini|cfg|txt|pdf|docx?"
    r"|xlsx?|csv|db|sql|html?|css|sh|ps1|bat|log|png|jpe?g|gif|svg|zip)"
    r")"
)
#: Хвостовая пунктуация, не входящая в URL/путь.
_TRAILING = ".,;:!?)\"'`»"


@dataclass
class SessionSummaryData:
    """Структурированное саммари сессии (под колонки ``session_summaries``)."""

    session_id: str
    summary: str
    topics: list[str] = field(default_factory=list)
    participants: list[dict[str, Any]] = field(default_factory=list)
    tools: dict[str, int] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    source: Optional[str] = None
    source_key: Optional[str] = None
    platform: Optional[str] = None
    chat_type: Optional[str] = None
    chat_id: Optional[str] = None
    thread_id: Optional[str] = None
    first_at: Optional[str] = None
    last_at: Optional[str] = None
    message_count: int = 0
    last_message_id: Optional[int] = None

    def to_columns(self) -> dict[str, Any]:
        """Словарь колонок ``session_summaries`` (без ``session_id``)."""
        columns = {
            "source": self.source,
            "source_key": self.source_key,
            "platform": self.platform,
            "chat_type": self.chat_type,
            "chat_id": self.chat_id,
            "thread_id": self.thread_id,
            "summary": self.summary,
            "topics": self.topics,
            "participants": self.participants,
            "tools": self.tools,
            "files": self.files,
            "links": self.links,
            "open_questions": self.open_questions,
            "facts": self.facts,
            "first_at": self.first_at,
            "last_at": self.last_at,
            "message_count": self.message_count,
            "last_message_id": self.last_message_id,
        }
        return {column: columns.get(column) for column in SUMMARY_COLUMNS}


# --- вспомогательные чтения -------------------------------------------------


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле объекта или словаря (duck-typing)."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _one_line(text: Any) -> str:
    """Текст в одну строку (пробелы схлопнуты)."""
    return " ".join(str(text or "").split())


def _clip(text: Any, limit: int) -> str:
    """Отредактированная строка не длиннее ``limit``."""
    value = redact_for_storage(_one_line(text))
    if len(value) <= limit:
        return value
    if limit <= 1:
        return "…"[:limit]
    return value[: limit - 1].rstrip() + "…"


def _parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None


def _tool_calls(message: Any) -> list[dict[str, Any]]:
    """Нормализовать ``tool_calls`` сообщения (строка JSON или список)."""
    raw = _get(message, "tool_calls", None)
    if raw is None:
        return []
    data = _parse_json(raw) if isinstance(raw, str) else raw
    if not isinstance(data, list):
        return []
    result: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        arguments = item.get("arguments")
        function = item.get("function")
        if isinstance(function, dict):
            name = name or function.get("name")
            if arguments is None:
                arguments = function.get("arguments")
        result.append({"name": str(name or ""), "arguments": arguments})
    return result


def _parse_arguments(arguments: Any) -> dict[str, Any]:
    """Аргументы вызова инструмента → словарь (если это JSON-объект)."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        data = _parse_json(arguments)
        if isinstance(data, dict):
            return data
    return {}


def _meta_for_message(
    message: Any, index: int, meta_list: list[dict[str, Any]], by_id: dict[Any, dict]
) -> dict[str, Any]:
    """Найти строку ``message_meta`` для сообщения (по id, иначе по индексу)."""
    message_id = _get(message, "id", None)
    if message_id is not None and message_id in by_id:
        return by_id[message_id]
    if index < len(meta_list):
        candidate = meta_list[index]
        if isinstance(candidate, dict):
            cand_id = candidate.get("message_id")
            if message_id is None or cand_id is None or cand_id == message_id:
                return candidate
    return {}


def _source_info(
    session: Any, metas: list[dict[str, Any]]
) -> dict[str, Optional[str]]:
    """Источник сессии из ``message_meta``/сессии."""
    source = _get(session, "source", None)
    channel = chat_type = chat_id = thread_id = None
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        if channel is None and meta.get("channel"):
            channel = str(meta["channel"])
            source = meta.get("source") or source
        if chat_type is None and meta.get("chat_type"):
            chat_type = str(meta["chat_type"])
        if chat_id is None and meta.get("chat_id"):
            chat_id = str(meta["chat_id"])
        if thread_id is None and meta.get("thread_id"):
            thread_id = str(meta["thread_id"])
        if channel is not None and chat_type is not None and chat_id is not None:
            break
    source_key = None
    platform = None
    if channel in GATEWAY_CHANNELS and chat_type and chat_id:
        source_key = f"{channel}:{chat_type}:{chat_id}"
        platform = channel
    return {
        "source": str(source) if source else None,
        "channel": channel,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "source_key": source_key,
        "platform": platform,
    }


def _source_line(
    session: Any, info: dict[str, Optional[str]]
) -> str:
    channel = info.get("channel")
    chat_type = info.get("chat_type")
    chat_id = info.get("chat_id")
    source = info.get("source")
    if channel:
        parts = [channel]
        if chat_type:
            parts.append(chat_type)
        if chat_id:
            parts.append(chat_id)
        label = "/".join(parts)
    else:
        label = source or "local"
    title = _one_line(redact_for_storage(_get(session, "title", "") or ""))
    if title:
        label = f"{label} {title}"
    return label


# --- извлечение разделов ----------------------------------------------------


def _topics_and_keywords(
    messages: list[Any],
) -> tuple[list[str], list[str]]:
    """Первые запросы user и частотные ключевые слова."""
    topics: list[str] = []
    for message in messages:
        if str(_get(message, "role", "") or "") != "user":
            continue
        text = _clip(_get(message, "content", ""), TOPIC_ITEM_CHARS)
        if text:
            topics.append(text)
        if len(topics) >= TOPIC_ITEMS:
            break

    counts: Counter[str] = Counter()
    for message in messages:
        role = str(_get(message, "role", "") or "")
        if role not in ("user", "assistant"):
            continue
        text = redact_for_storage(str(_get(message, "content", "") or ""))
        for token in tokens_of(text, min_length=3):
            if token in STOP_WORDS or token in _REDACT_MARKERS:
                continue
            stem = lexeme(token)
            if (
                not stem
                or stem in STOP_WORDS
                or stem in _REDACT_MARKERS
                or "***" in token
            ):
                continue
            counts[stem] += 1
    keywords = [
        word
        for word, _count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ][:KEYWORD_LIMIT]
    return topics, keywords


def _participants(
    messages: list[Any],
    metas_by_index: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Участники из ``message_meta``: имя, id, число сообщений."""
    stats: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, meta in enumerate(metas_by_index):
        if not isinstance(meta, dict) or not meta:
            continue
        user_id = meta.get("author_id")
        name = meta.get("author_name")
        username = meta.get("username")
        if user_id is None and name is None:
            continue
        key = str(user_id if user_id is not None else name)
        if key not in stats:
            stats[key] = {
                "user_id": str(user_id) if user_id is not None else None,
                "name": str(name) if name else None,
                "username": str(username) if username else None,
                "message_count": 0,
            }
            order.append(key)
        entry = stats[key]
        entry["message_count"] += 1
        if entry["name"] is None and name:
            entry["name"] = str(name)
        if entry["username"] is None and username:
            entry["username"] = str(username)
    participants = [stats[key] for key in order]
    for item in participants:
        item["name"] = redact_for_storage(item["name"]) if item["name"] else None
        if item["username"]:
            item["username"] = redact_for_storage(item["username"])
    participants.sort(
        key=lambda item: (
            -int(item.get("message_count") or 0),
            str(item.get("user_id") or item.get("name") or ""),
        )
    )
    if not participants:
        return [], "—"
    rendered: list[str] = []
    for item in participants:
        name = item.get("name") or item.get("username") or item.get("user_id") or "?"
        user_id = item.get("user_id") or name
        rendered.append(
            f"{name} ({user_id}; сообщений {int(item.get('message_count') or 0)})"
        )
    return participants, ", ".join(rendered)


def _extract_tools(messages: list[Any]) -> tuple[dict[str, int], str]:
    """Счётчики инструментов из ``tool_calls`` и tool-сообщений."""
    counts: Counter[str] = Counter()
    first_seen: dict[str, int] = {}
    position = 0
    for message in messages:
        role = str(_get(message, "role", "") or "")
        if role == "assistant":
            for call in _tool_calls(message):
                name = call.get("name") or ""
                if not name:
                    continue
                counts[name] += 1
                first_seen.setdefault(name, position)
                position += 1
        elif role == "tool":
            name = str(_get(message, "tool_name", "") or "")
            if name:
                counts[name] += 1
                first_seen.setdefault(name, position)
                position += 1
    tools = dict(counts)
    ordered = sorted(
        counts.items(), key=lambda item: (-item[1], first_seen.get(item[0], 0), item[0])
    )
    shown = [f"{name}×{count}" for name, count in ordered[:TOOLS_LIMIT]]
    return tools, (", ".join(shown) if shown else "—")


def _texts_for_links(messages: list[Any]) -> list[str]:
    """Тексты сообщений и аргументов вызовов для поиска путей/URL."""
    texts: list[str] = []
    for message in messages:
        content = _get(message, "content", None)
        if content:
            texts.append(str(content))
        if str(_get(message, "role", "") or "") == "assistant":
            for call in _tool_calls(message):
                arguments = call.get("arguments")
                if arguments is None:
                    continue
                if isinstance(arguments, str):
                    texts.append(arguments)
                else:
                    try:
                        texts.append(
                            json.dumps(arguments, ensure_ascii=False, default=str)
                        )
                    except (TypeError, ValueError):
                        texts.append(str(arguments))
    return texts


def _extract_links(texts: Iterable[str]) -> tuple[list[str], list[str]]:
    """URL и пути: дедуп в порядке первого появления, с редакцией."""
    links: list[str] = []
    seen_links: set[str] = set()
    rest_texts: list[str] = []
    for text in texts:
        def _collect(match: re.Match[str]) -> str:
            url = match.group(0).rstrip(_TRAILING)
            if url and url not in seen_links and len(links) < LINKS_LIMIT:
                seen_links.add(url)
                links.append(redact_for_storage(url))
            elif url and url not in seen_links:
                seen_links.add(url)
            return " "

        rest_texts.append(_URL_RE.sub(_collect, text))

    files: list[str] = []
    seen_files: set[str] = set()
    for text in rest_texts:
        for match in _PATH_RE.finditer(text):
            path = match.group(0).rstrip(_TRAILING)
            if not path or path in seen_files:
                continue
            seen_files.add(path)
            if len(files) < FILES_LIMIT:
                files.append(redact_for_storage(path))
    return files, links


def _extract_open_questions(messages: list[Any]) -> tuple[list[str], str]:
    """Открытые вопросы, маркеры незавершённого и ошибки инструментов."""
    items: list[str] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        value = _clip(text, OPEN_ITEM_CHARS)
        if value and value not in seen:
            seen.add(value)
            items.append(value)

    assistant_after = [False] * len(messages)
    has_assistant = False
    for index in range(len(messages) - 1, -1, -1):
        assistant_after[index] = has_assistant
        message = messages[index]
        if str(_get(message, "role", "") or "") == "assistant":
            content = str(_get(message, "content", "") or "").strip()
            if content or _tool_calls(message):
                has_assistant = True

    for index, message in enumerate(messages):
        role = str(_get(message, "role", "") or "")
        content = _one_line(_get(message, "content", ""))
        if not content:
            continue
        if role == "user" and "?" in content and not assistant_after[index]:
            add(content)
        lowered = content.lower()
        if any(marker in lowered for marker in OPEN_MARKERS):
            add(content)

    tool_errors = 0
    for message in messages:
        if str(_get(message, "role", "") or "") != "tool":
            continue
        content = str(_get(message, "content", "") or "")
        if '{"error"' in content or '"error":' in content:
            tool_errors += 1
    if tool_errors:
        items.append(f"ошибки инструментов: {tool_errors}")
    if not items:
        return [], "нет"
    return items, "; ".join(items)


def _fact_from_mapping(data: dict[str, Any]) -> Optional[str]:
    if not data:
        return None
    key = data.get("key")
    value = data.get("value")
    if key is None or value is None:
        return None
    key_text = _one_line(redact_for_storage(key))
    value_text = _clip(value, FACT_VALUE_CHARS)
    if not key_text:
        return None
    return f"{key_text}={value_text}"


def _extract_facts(messages: list[Any]) -> tuple[list[str], str]:
    """Факты из вызовов ``memory_save`` и tool-сводок."""
    facts: list[str] = []
    seen: set[str] = set()

    def add(text: Optional[str]) -> None:
        if not text or text in seen or len(facts) >= FACTS_LIMIT:
            return
        seen.add(text)
        facts.append(text)

    for message in messages:
        role = str(_get(message, "role", "") or "")
        if role == "assistant":
            for call in _tool_calls(message):
                if call.get("name") != "memory_save":
                    continue
                add(_fact_from_mapping(_parse_arguments(call.get("arguments"))))
        elif role == "tool":
            content = str(_get(message, "content", "") or "")
            data = _parse_json(content)
            if isinstance(data, dict):
                add(_fact_from_mapping(data))
            tool_name = str(_get(message, "tool_name", "") or "")
            if tool_name == "memory_save":
                match = re.search(r"key\s*[=:]\s*([^,;\n]+)[,;]\s*value\s*[=:]\s*(.+)", content)
                if match:
                    add(f"{match.group(1).strip()}={match.group(2).strip()[:FACT_VALUE_CHARS]}")
    if not facts:
        return [], "—"
    return facts, "; ".join(facts)


# --- основной сбор ----------------------------------------------------------


def summarize(
    session: Any,
    messages: Any,
    meta: Any = None,
    *,
    max_chars: int = 1200,
) -> SessionSummaryData:
    """Собрать детерминированное саммари сессии.

    Чистая функция: без сети, модели и часов. Повторный вызов на тех же
    данных даёт ту же строку. ``session`` — строка ``sessions`` или словарь;
    ``messages`` — сообщения сессии в порядке позиций; ``meta`` — список
    словарей ``message_meta``.
    """
    session_id = str(
        _get(session, "id", None)
        or _get(session, "session_id", None)
        or ""
    )
    message_list = list(messages or [])
    meta_list = [item for item in (meta or []) if isinstance(item, dict)]
    by_id: dict[Any, dict[str, Any]] = {}
    for item in meta_list:
        mid = item.get("message_id")
        if mid is not None:
            by_id[mid] = item
    metas_by_index = [
        _meta_for_message(message, index, meta_list, by_id)
        for index, message in enumerate(message_list)
    ]

    info = _source_info(session, meta_list)

    # Период и счётчики: из сообщений (fallback — метаданные/сессия).
    stamps: list[str] = []
    last_message_id: Optional[int] = None
    for index, message in enumerate(message_list):
        stamp = _get(message, "created_at", None)
        if not stamp:
            stamp = metas_by_index[index].get("created_at")
        if stamp:
            stamps.append(str(stamp))
        mid = _get(message, "id", None)
        if isinstance(mid, int):
            last_message_id = mid if last_message_id is None else max(last_message_id, mid)
    first_at = stamps[0] if stamps else _get(session, "started_at", None)
    last_at = stamps[-1] if stamps else _get(session, "last_activity", None)
    first_at = str(first_at) if first_at else None
    last_at = str(last_at) if last_at else None
    message_count = len(message_list)

    topics, keywords = _topics_and_keywords(message_list)
    participants, participants_line = _participants(message_list, metas_by_index)
    tools, tools_line = _extract_tools(message_list)
    files, links = _extract_links(_texts_for_links(message_list))
    open_questions, open_line = _extract_open_questions(message_list)
    facts, facts_line = _extract_facts(message_list)

    topics_line = " | ".join(topics) if topics else "—"
    keywords_line = ", ".join(keywords) if keywords else "—"
    files_line = ", ".join(files) if files else "—"
    links_line = ", ".join(links) if links else "—"

    lines = [
        f"Сессия: {session_id or '—'}",
        f"Источник: {_source_line(session, info)}",
        f"Период: {first_at or '—'} .. {last_at or '—'}; сообщений: {message_count}",
        f"Тема: {topics_line}; ключевые слова: {keywords_line}",
        f"Участники: {participants_line}",
        (
            f"Что сделано: инструменты: {tools_line}; "
            f"файлы: {files_line}; ссылки: {links_line}"
        ),
        f"Открытые вопросы: {open_line}",
        f"Факты: {facts_line}",
    ]
    text = "\n".join(lines)
    text = redact_for_storage(text)
    budget = int(max_chars)
    if budget <= 0:
        text = ""
    elif len(text) > budget:
        if budget == 1:
            text = "…"
        else:
            cut = text[: budget - 1]
            newline = cut.rfind("\n")
            if newline > 0:
                cut = cut[:newline]
            text = cut.rstrip() + "…"

    return SessionSummaryData(
        session_id=session_id,
        summary=text,
        topics=topics,
        participants=participants,
        tools=tools,
        files=files,
        links=links,
        open_questions=open_questions,
        facts=facts,
        source=info.get("source"),
        source_key=info.get("source_key"),
        platform=info.get("platform"),
        chat_type=info.get("chat_type"),
        chat_id=info.get("chat_id"),
        thread_id=info.get("thread_id"),
        first_at=first_at,
        last_at=last_at,
        message_count=message_count,
        last_message_id=last_message_id,
    )


def update_session_summary(
    store: Any,
    session_id: str,
    *,
    sessions_config: Optional[SessionsConfig] = None,
    max_chars: Optional[int] = None,
) -> Optional[SessionSummaryData]:
    """Пересобрать саммари сессии из ``SessionStore`` и сделать upsert.

    ``upsert_summary`` сам обновляет FTS-индексы саммари. При
    ``sessions_config.summaries == False`` ничего не пишет и возвращает
    ``None``. Возвращает собранные данные или ``None``, если сессии и
    сообщений нет.
    """
    config = sessions_config or SessionsConfig()
    if not config.summaries:
        return None
    session = store.get_session(session_id)
    messages = store.get_messages(session_id, active_only=False)
    if session is None and not messages:
        return None
    meta = store.get_session_meta(session_id)
    budget = int(max_chars if max_chars is not None else config.summary_max_chars)
    data = summarize(
        session or {"id": session_id}, messages, meta, max_chars=budget
    )
    store.upsert_summary(session_id, data=data.to_columns())
    return data


__all__ = [
    "FACTS_LIMIT",
    "FILES_LIMIT",
    "KEYWORD_LIMIT",
    "LINKS_LIMIT",
    "OPEN_MARKERS",
    "STOP_WORDS",
    "TOOLS_LIMIT",
    "TOPIC_ITEM_CHARS",
    "TOPIC_ITEMS",
    "SessionSummaryData",
    "summarize",
    "update_session_summary",
]
