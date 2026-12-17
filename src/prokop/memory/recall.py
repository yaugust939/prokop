"""Recall прошлых сессий: окно времени, FTS саммари/журнала, впрыск (0.19.0).

- :func:`parse_time_window` — распознать относительное/абсолютное окно запроса
  (RU/EN: сегодня/вчера/позавчера, «N дней назад», «неделю назад», «на прошлой
  неделе», ISO ``YYYY-MM-DD``) и вернуть сутки в UTC ``[start, end)``.
- :func:`recall` — найти прошлые сессии в пределах ``scope``: окно времени →
  саммари, пересекающие окно (или сообщения окна с ленивой сборкой саммари);
  без окна — FTS по ``session_summaries_fts`` + ``messages_fts`` с
  ранжированием «совпадение + свежесть» и дедупом по ``session_id``.
- :func:`format_recall_block` — блок ``Из прошлых сессий:`` в бюджете
  ``max_chars`` с редакцией секретов.

Scope: ``ALL`` — любой ``source_key``; ``LOCAL`` — только локальные сессии
(``source_key IS NULL``); конкретная строка — gateway-чат.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, NamedTuple, Optional
from zoneinfo import ZoneInfo

from prokop.log import get_logger
from prokop.memory.redact import redact_for_storage
from prokop.memory.session_summary import update_session_summary
from prokop.store.search import (
    ANY,
    meta_source_key,
    search_journal,
    search_summaries,
)

#: Scope «любой источник» (операторский CLI).
ALL = "ALL"
#: Scope «только локальные сессии» (``source_key IS NULL``).
LOCAL = "LOCAL"

#: Заголовок блока прошлых сессий.
RECALL_HEADER = "Из прошлых сессий:"

#: Бюджет блока по умолчанию (символы).
DEFAULT_RECALL_BUDGET_CHARS = 800

#: Ограничения длины полей строки блока.
TOPIC_RENDER_CHARS = 140
DONE_RENDER_CHARS = 160

_URL_STRIP_CHARS = ".,;:!?)\"'`»"


class TimeWindow(NamedTuple):
    """Окно времени ``[start, end)`` в UTC (ISO-строки)."""

    start: str
    end: str


#: Числительные словами (RU/EN) для «N дней/недель назад».
_NUMBER_WORDS = {
    "один": 1, "одну": 1, "одна": 1, "два": 2, "две": 2, "три": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8,
    "девять": 9, "десять": 10, "one": 1, "two": 2, "three": 3,
    "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10,
}

_TODAY_RE = re.compile(r"(?<![\w])(сегодня|today)(?![\w])", re.IGNORECASE)
_DAY_BEFORE_RE = re.compile(
    r"(?<![\w])(позавчера|day\s+before\s+yesterday)(?![\w])", re.IGNORECASE
)
_YESTERDAY_RE = re.compile(r"(?<![\w])(вчера|yesterday)(?![\w])", re.IGNORECASE)
_LAST_WEEK_RE = re.compile(
    r"(на\s+прошлой\s+неделе|(?<![\w])last\s+week(?![\w]))", re.IGNORECASE
)
_WEEKS_AGO_RU_RE = re.compile(
    r"(?:(\d+|[а-яё]+)\s+)?(?:недел[юиь]|недели|недель)\s+назад",
    re.IGNORECASE,
)
_WEEKS_AGO_EN_RE = re.compile(
    r"(?:(\d+|[a-z]+)\s+)?weeks?\s+ago", re.IGNORECASE
)
_DAYS_AGO_RU_RE = re.compile(
    r"(?:(\d+|[а-яё]+)\s+)?(?:день|дня|дней)\s+назад", re.IGNORECASE
)
_DAYS_AGO_EN_RE = re.compile(
    r"(?:(\d+|[a-z]+)\s+)?days?\s+ago", re.IGNORECASE
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")


def _parse_number(token: Optional[str]) -> Optional[int]:
    if token is None:
        return 1
    value = str(token).strip().lower()
    if not value:
        return 1
    if value.isdigit():
        number = int(value)
        return number if number >= 0 else None
    return _NUMBER_WORDS.get(value)


log = get_logger("memory.recall")


def _resolve_tz(tz_name: Optional[str]) -> Any:
    name = str(tz_name or "UTC")
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        log.warning("memory recall: неизвестный часовой пояс %s — используется UTC", name)
        return timezone.utc


def _normalize_now(now: Any, tz: Any) -> datetime:
    if now is None:
        return datetime.now(tz=tz)
    if isinstance(now, datetime):
        value = now
    elif isinstance(now, date):
        value = datetime.combine(now, time(0, 0))
    else:
        value = datetime.fromisoformat(str(now))
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    return value.astimezone(tz)


def _local_window(day: date, tz: Any) -> TimeWindow:
    """Локальные сутки ``day`` → окно UTC ``[start, end)``."""
    start_local = datetime.combine(day, time(0, 0), tzinfo=tz)
    end_local = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz)
    return TimeWindow(
        start=start_local.astimezone(timezone.utc).isoformat(),
        end=end_local.astimezone(timezone.utc).isoformat(),
    )


def parse_time_window(
    query: Any,
    now: Optional[datetime] = None,
    tz_name: str = "UTC",
) -> Optional[TimeWindow]:
    """Распознать время в запросе → окно UTC ``[start, end)`` или ``None``.

    Понимает RU/EN: ``сегодня``/``today``, ``вчера``/``yesterday``,
    ``позавчера``, «N день/дня/дней назад», «неделю назад», «N недель назад»,
    «на прошлой неделе», ``N days ago`` / ``last week``, а также ISO-дату
    ``YYYY-MM-DD``. Сутки считаются в поясе ``tz_name`` вокруг ``now``
    (по умолчанию — текущее время пояса) и переводятся в UTC.
    """
    text = str(query or "")
    if not text.strip():
        return None
    tz = _resolve_tz(tz_name)
    current = _normalize_now(now, tz)
    today = current.date()

    if _DAY_BEFORE_RE.search(text):
        return _local_window(today - timedelta(days=2), tz)
    if _TODAY_RE.search(text):
        return _local_window(today, tz)
    if _YESTERDAY_RE.search(text):
        return _local_window(today - timedelta(days=1), tz)

    if _LAST_WEEK_RE.search(text):
        monday = today - timedelta(days=today.weekday())
        start_day = monday - timedelta(days=7)
        start_local = datetime.combine(start_day, time(0, 0), tzinfo=tz)
        end_local = datetime.combine(monday, time(0, 0), tzinfo=tz)
        return TimeWindow(
            start=start_local.astimezone(timezone.utc).isoformat(),
            end=end_local.astimezone(timezone.utc).isoformat(),
        )

    for pattern in (_WEEKS_AGO_RU_RE, _WEEKS_AGO_EN_RE):
        match = pattern.search(text)
        if match:
            weeks = _parse_number(match.group(1))
            if weeks:
                return _local_window(today - timedelta(days=7 * weeks), tz)

    for pattern in (_DAYS_AGO_RU_RE, _DAYS_AGO_EN_RE):
        match = pattern.search(text)
        if match:
            days = _parse_number(match.group(1))
            if days is not None:
                return _local_window(today - timedelta(days=days), tz)

    iso = _ISO_DATE_RE.search(text)
    if iso:
        try:
            target = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
        return _local_window(target, tz)
    return None


# --- scope и преобразования -------------------------------------------------


def _scope_filter(scope: Any) -> Any:
    """``scope`` → фильтр для ``source_key``: ANY / None / строка."""
    if scope is ANY or scope is None:
        return ANY
    text = str(scope)
    if text.upper() == ALL:
        return ANY
    if text.upper() == LOCAL or text == "":
        return None
    return text


def _json_field(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def _iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _summary_line(summary: str, prefix: str) -> str:
    for line in str(summary or "").splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _hit_from_summary(row: dict[str, Any]) -> dict[str, Any]:
    """Строка ``session_summaries`` → хит recall."""
    summary = str(row.get("summary") or "")
    topics = _json_field(row.get("topics"), [])
    if not isinstance(topics, list):
        topics = []
    participants = _json_field(row.get("participants"), [])
    if not isinstance(participants, list):
        participants = []
    tools = _json_field(row.get("tools"), {})
    if not isinstance(tools, dict):
        tools = {}
    files = _json_field(row.get("files"), [])
    if not isinstance(files, list):
        files = []
    links = _json_field(row.get("links"), [])
    if not isinstance(links, list):
        links = []
    open_questions = _json_field(row.get("open_questions"), [])
    if not isinstance(open_questions, list):
        open_questions = []
    facts = _json_field(row.get("facts"), [])
    if not isinstance(facts, list):
        facts = []

    first_at = row.get("first_at")
    last_at = row.get("last_at")
    stamp = str(last_at or first_at or row.get("updated_at") or row.get("created_at") or "")
    day = stamp[:10] if stamp else ""
    topic = _summary_line(summary, "Тема: ")
    if not topic and topics:
        topic = str(topics[0])
    done = _summary_line(summary, "Что сделано: ")
    return {
        "session_id": str(row.get("session_id") or ""),
        "date": day,
        "source_key": row.get("source_key"),
        "source": row.get("source"),
        "platform": row.get("platform"),
        "chat_type": row.get("chat_type"),
        "chat_id": row.get("chat_id"),
        "thread_id": row.get("thread_id"),
        "message_count": int(row.get("message_count") or 0),
        "first_at": first_at,
        "last_at": last_at,
        "summary": summary,
        "topic": topic,
        "done": done,
        "topics": topics,
        "participants": participants,
        "tools": tools,
        "files": files,
        "links": links,
        "open_questions": open_questions,
        "facts": facts,
    }


def _summary_source_filter(row: dict[str, Any], source_filter: Any) -> bool:
    if source_filter is ANY:
        return True
    key = row.get("source_key")
    if source_filter is None:
        return key is None or key == ""
    return key == source_filter


# --- recall -----------------------------------------------------------------


def recall(
    store: Any,
    query: str,
    *,
    scope: Any = LOCAL,
    now: Optional[datetime] = None,
    tz_name: str = "UTC",
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Найти прошлые сессии по запросу в пределах ``scope``.

    При распознанном окне времени возвращаются саммари, пересекающие окно;
    если саммари нет — сообщения окна и ленивая сборка саммари
    (:func:`update_session_summary`). Без окна — FTS по саммари и журналу,
    ранжирование «совпадение + свежесть», дедуп по ``session_id``.
    """
    max_hits = max(int(limit or 0), 0)
    if max_hits == 0:
        return []
    source_filter = _scope_filter(scope)
    window = parse_time_window(query, now, tz_name)
    if window is not None:
        return _recall_in_window(
            store,
            source_filter,
            window,
            limit=max_hits,
            query=query,
            now=now,
            tz_name=tz_name,
        )
    return _recall_fts(store, query, source_filter, limit=max_hits)


def _recall_in_window(
    store: Any,
    source_filter: Any,
    window: TimeWindow,
    *,
    limit: int,
    query: str,
    now: Optional[datetime],
    tz_name: str,
) -> list[dict[str, Any]]:
    """Recall по окну времени: саммари, пересекающие окно, или сообщения."""
    rows = store.list_summaries(
        source_key=source_filter,
        since=window.start,
        until=window.end,
    )
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not _summary_source_filter(row, source_filter):
            continue
        first = _iso_dt(row.get("first_at") or row.get("created_at"))
        last = _iso_dt(row.get("last_at") or row.get("updated_at") or row.get("created_at"))
        if first is None or last is None:
            continue
        start_dt = _iso_dt(window.start)
        end_dt = _iso_dt(window.end)
        overlaps = first < end_dt and last >= start_dt
        if not overlaps:
            continue
        session_id = str(row.get("session_id") or "")
        if session_id in seen:
            continue
        seen.add(session_id)
        hits.append(_hit_from_summary(row))

    if not hits:
        # Ленивая сборка: сообщения в окне → саммари сессий.
        conn = store.connection()
        message_rows = conn.execute(
            """SELECT m.session_id AS session_id,
                      COALESCE(mm.created_at, m.created_at) AS stamp,
                      mm.source AS source, mm.channel AS channel,
                      mm.chat_type AS chat_type, mm.chat_id AS chat_id,
                      mm.thread_id AS thread_id
               FROM messages m
               LEFT JOIN message_meta mm ON mm.message_id = m.id
               WHERE COALESCE(mm.created_at, m.created_at) >= ?
                 AND COALESCE(mm.created_at, m.created_at) < ?
               ORDER BY stamp DESC""",
            (window.start, window.end),
        ).fetchall()
        session_order: list[str] = []
        for item in message_rows:
            row = dict(item)
            if source_filter is ANY:
                pass
            elif source_filter is None:
                if meta_source_key(row) is not None:
                    continue
            else:
                if meta_source_key(row) != source_filter:
                    continue
            session_id = str(row.get("session_id") or "")
            if session_id and session_id not in session_order:
                session_order.append(session_id)
        for session_id in session_order:
            if len(hits) >= limit:
                break
            try:
                update_session_summary(store, session_id)
            except Exception:  # noqa: BLE001 — ленивая сборка best-effort
                continue
            summary_row = store.get_summary(session_id)
            if summary_row is None:
                continue
            hit = _hit_from_summary(summary_row)
            hits.append(hit)

    hits.sort(
        key=lambda item: (
            str(item.get("last_at") or item.get("first_at") or ""),
            str(item.get("session_id") or ""),
        ),
        reverse=True,
    )
    return hits[:limit]


def _recall_fts(
    store: Any,
    query: str,
    source_filter: Any,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Recall без окна: FTS саммари + журнала, совпадение и свежесть."""
    conn = store.connection()
    fetch_limit = max(limit * 4, 20)
    summary_hits = search_summaries(
        conn, query, limit=fetch_limit, source_key=source_filter
    )
    journal_hits = search_journal(
        conn, query, limit=fetch_limit, source_key=source_filter
    )

    candidates: dict[str, dict[str, Any]] = {}
    for match in summary_hits:
        session_id = str(match.get("session_id") or "")
        if not session_id:
            continue
        row = store.get_summary(session_id)
        if row is None or not _summary_source_filter(row, source_filter):
            continue
        hit = _hit_from_summary(row)
        hit["_score"] = 1.0
        candidates[session_id] = hit

    for match in journal_hits:
        session_id = str(match.get("session_id") or "")
        if not session_id:
            continue
        if session_id in candidates:
            candidates[session_id]["_score"] = max(
                float(candidates[session_id].get("_score") or 0.0), 1.0
            ) + 0.1
            continue
        row = store.get_summary(session_id)
        if row is None:
            try:
                update_session_summary(store, session_id)
            except Exception:  # noqa: BLE001 — ленивая сборка best-effort
                row = None
            else:
                row = store.get_summary(session_id)
        if row is None or not _summary_source_filter(row, source_filter):
            continue
        hit = _hit_from_summary(row)
        hit["_score"] = 0.7
        candidates[session_id] = hit

    if not candidates:
        return []
    stamps = {
        sid: (_iso_dt(hit.get("last_at") or hit.get("first_at")) or datetime.min.replace(tzinfo=timezone.utc))
        for sid, hit in candidates.items()
    }
    known = [stamp for stamp in stamps.values() if stamp.year > 1]
    oldest = min(known) if known else None
    newest = max(known) if known else None
    span = (newest - oldest).total_seconds() if known and newest and oldest else 0.0
    for sid, hit in candidates.items():
        recency = 0.0
        if span > 0 and stamps[sid].year > 1:
            recency = (stamps[sid] - oldest).total_seconds() / span
        hit["_recency"] = recency
    ordered = sorted(
        candidates.values(),
        key=lambda hit: (
            -(float(hit.get("_score") or 0.0) + 0.25 * float(hit.get("_recency") or 0.0)),
            -(stamps[str(hit.get("session_id"))].timestamp() if stamps[str(hit.get("session_id"))].year > 1 else 0.0),
            str(hit.get("session_id") or ""),
        ),
    )
    result: list[dict[str, Any]] = []
    for hit in ordered[:limit]:
        hit.pop("_score", None)
        hit.pop("_recency", None)
        result.append(hit)
    return result


# --- формат блока -----------------------------------------------------------


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def format_recall_block(
    hits: Any,
    max_chars: int = DEFAULT_RECALL_BUDGET_CHARS,
) -> str:
    """Отрендерить хиты в блок ``Из прошлых сессий:`` в бюджете ``max_chars``.

    Формат строки: ``- YYYY-MM-DD (source_key, N сообщ.): Тема: …; Что
    сделано: …``. Секреты маскируются ``redact_for_storage``, дубли по
    ``session_id`` и одинаковые строки отбрасываются, длина блока не
    превышает ``max_chars``.
    """
    budget = int(max_chars)
    if budget <= 0:
        return ""
    items = list(hits or [])
    if not items:
        return ""
    header = RECALL_HEADER
    if len(header) > budget:
        return redact_for_storage(header, max_chars=budget)
    lines = [header]
    used = len(header)
    seen_sessions: set[str] = set()
    seen_lines: set[str] = set()
    for hit in items:
        if not isinstance(hit, dict):
            continue
        session_id = str(hit.get("session_id") or "")
        if session_id and session_id in seen_sessions:
            continue
        if session_id:
            seen_sessions.add(session_id)
        day = str(hit.get("date") or "")
        if not day:
            stamp = str(hit.get("last_at") or hit.get("first_at") or "")
            day = stamp[:10] if stamp else "—"
        source_key = hit.get("source_key") or "local"
        count = int(hit.get("message_count") or 0)
        topic = _one_line(hit.get("topic") or "")
        if not topic:
            topics = hit.get("topics") or []
            if isinstance(topics, list) and topics:
                topic = _one_line(topics[0])
        done = _one_line(hit.get("done") or "")
        topic = redact_for_storage(topic, max_chars=TOPIC_RENDER_CHARS)
        done = redact_for_storage(done, max_chars=DONE_RENDER_CHARS)
        line = (
            f"- {day} ({source_key}, {count} сообщ.): "
            f"Тема: {topic or '—'}; Что сделано: {done or '—'}"
        )
        line = redact_for_storage(line)
        if line in seen_lines:
            continue
        seen_lines.add(line)
        if used + 1 + len(line) <= budget:
            lines.append(line)
            used += 1 + len(line)
        else:
            remaining = budget - used - 1
            if remaining > 20:
                trimmed = redact_for_storage(line, max_chars=remaining)
                if trimmed and trimmed not in seen_lines:
                    lines.append(trimmed)
            break
    text = "\n".join(lines)
    return redact_for_storage(text, max_chars=budget)


__all__ = [
    "ALL",
    "DEFAULT_RECALL_BUDGET_CHARS",
    "LOCAL",
    "RECALL_HEADER",
    "TimeWindow",
    "format_recall_block",
    "parse_time_window",
    "recall",
]
