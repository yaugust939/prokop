"""Разрешение записей памяти: актуальность, дедупликация и полное забывание.

Два независимых контракта:

- :func:`resolve` — чистая функция над записями: факты дедуплицируются по
  ключу (свежесть по ``at``, затем по ``id``), устаревшие
  (``superseded_by``) отбрасываются, дайджесты схлопываются по тексту и,
  если включён TTL, теряют просроченные. TTL по умолчанию выключен
  (``digest_ttl_days=0``).
- :func:`forget` — операция над хранилищами профиля: JSONL
  (``memory/memory.jsonl``), индекс памяти (``memory/memory.db``),
  полнотекстовые индексы сообщений (``state.db``) и надгробия забытого.
  Источником истины для памяти остаётся JSONL: индекс пересобирается из
  него, поэтому база и оба FTS не расходятся. ``messages.content`` не
  трогается — забытое уходит из индексов, а надгробие (терм, основы и
  ``message_cutoff``) не даёт перестройке вернуть его обратно.

Модуль не знает о системном промпте и не импортирует ``config``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import normalize_key, one_line
from prokop.memory.store import DB_FILENAME as INDEX_FILENAME
from prokop.memory.store import FACT_KIND, MemoryStore, fold, lexeme, tokens_of
from prokop.paths import MEMORY_DIR, database_path, replace_file
from prokop.store import tombstones
from prokop.store.search import sanitize_query
from prokop.timeutil import utcnow

log = get_logger("memory.resolver")

#: Имя файла памяти профиля (совпадает с ``memory.file_provider``).
MEMORY_FILENAME = "memory.jsonl"

#: Суффикс резервной копии JSONL перед перезаписью.
BACKUP_SUFFIX = ".bak"

#: Полнотекстовые индексы сообщений в ``state.db``.
MESSAGES_FTS_TABLES = ("messages_fts", "messages_fts_tri")

#: Метка времени-заглушки: записи без ``at`` считаются самыми старыми.
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Record:
    """Запись памяти в представлении, не зависящем от хранилища."""

    kind: str
    value: str
    key: str = ""
    key_display: str = ""
    session: Optional[str] = None
    at: Optional[str] = None
    superseded_by: Optional[int] = None
    expires_at: Optional[str] = None
    id: Optional[int] = None
    #: Источник записи (scoped-память, ``max:group:-100``); ``None`` — глобальная.
    source: Optional[str] = None
    #: Признак «запись пришла из FTS»; выставляет источник кандидатов.
    fts_hit: bool = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | "Record") -> "Record":
        """Привести строку индекса или JSONL к :class:`Record`."""
        if isinstance(data, cls):
            return data
        raw_key = data.get("key")
        kind = data.get("kind")
        if not kind:
            # Legacy-запись без ``kind``: с ключом — факт, без — дайджест.
            kind = FACT_KIND if raw_key else "digest"
        return cls(
            kind=str(kind),
            value=str(data.get("value") or ""),
            key=normalize_key(raw_key),
            key_display=one_line(raw_key),
            session=_opt_str(data.get("session")),
            at=_opt_str(data.get("at")),
            superseded_by=_opt_int(data.get("superseded_by")),
            expires_at=_opt_str(data.get("expires_at")),
            id=_opt_int(data.get("id")),
            source=_opt_str(data.get("source")),
            fts_hit=bool(data.get("fts_hit", False)),
        )

    def as_mapping(self) -> dict[str, Any]:
        """Обратное представление: словарь в формате JSONL.

        Без служебных полей индекса (``id``, ``superseded_by``): они нужны
        только внутри хранилища и не попадают в CLI/инструменты.
        """
        data: dict[str, Any] = {"kind": self.kind, "value": self.value}
        if self.key_display:
            data["key"] = self.key_display
        if self.session:
            data["session"] = self.session
        if self.at:
            data["at"] = self.at
        if self.expires_at:
            data["expires_at"] = self.expires_at
        if self.source:
            data["source"] = self.source
        return data


@dataclass(frozen=True)
class ForgetReport:
    """Итог забывания: сколько записей убрано из каждого хранилища."""

    key: str
    all: bool = False
    jsonl: int = 0
    index: int = 0
    messages: int = 0

    @property
    def total(self) -> int:
        return self.jsonl + self.index + self.messages


def parse_timestamp(value: Any) -> Optional[datetime]:
    """Разобрать метку времени ISO-8601; наивная трактуется как UTC."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def digest_fingerprint(value: str) -> str:
    """Отпечаток текста дайджеста: ``sha256(normalize_key(value))``."""
    return hashlib.sha256(normalize_key(value).encode("utf-8")).hexdigest()


# ── разрешение записей ───────────────────────────────────────────────


def resolve(
    records: Iterable[Mapping[str, Any] | Record],
    *,
    now: Optional[datetime | str] = None,
    digest_ttl_days: int = 0,
) -> list[Record]:
    """Оставить актуальные записи: факты по ключу, дайджесты по тексту.

    - факты с ``superseded_by`` отбрасываются, из остальных по каждому ключу
      остаётся самый свежий (``at``, затем ``id``, затем порядок в наборе);
    - дайджесты дедуплицируются по ``sha256(normalize_key(value))``, остаётся
      свежий;
    - ``digest_ttl_days > 0`` выбрасывает дайджесты старше срока (дата — ``at``);
      ``0`` — TTL выключен, значение по умолчанию;
    - явный ``expires_at`` действует всегда и для любого вида записи.

    Порядок в наборе — последний tie-break: JSONL только дописывается, поэтому
    при равных ``at`` и отсутствии ``id`` (легаси-файл) свежее то, что позже.
    Порядок результата детерминирован: факты (свежие первыми), затем дайджесты.
    """
    moment = parse_timestamp(now) or utcnow()
    ttl = max(int(digest_ttl_days or 0), 0)
    facts: dict[str, tuple[tuple[datetime, int, int], Record]] = {}
    digests: dict[str, tuple[tuple[datetime, int, int], Record]] = {}

    for order, raw in enumerate(records):
        item = Record.from_mapping(raw)
        if not item.value.strip() and not item.key:
            continue
        if _expired(item, moment):
            continue
        stamp = (*_freshness(item), order)
        if item.kind == FACT_KIND:
            if item.superseded_by is not None or not item.key:
                continue
            current = facts.get(item.key)
            if current is None or stamp > current[0]:
                facts[item.key] = (stamp, item)
            continue
        if not item.value.strip():
            continue
        if ttl and _digest_expired(item, moment, ttl):
            continue
        fingerprint = digest_fingerprint(item.value)
        current = digests.get(fingerprint)
        if current is None or stamp > current[0]:
            digests[fingerprint] = (stamp, item)

    ordered_facts = [
        item for _stamp, item in sorted(facts.values(), key=lambda pair: pair[0], reverse=True)
    ]
    ordered_digests = [
        item for _stamp, item in sorted(digests.values(), key=lambda pair: pair[0], reverse=True)
    ]
    return ordered_facts + ordered_digests


def _freshness(record: Record) -> tuple[datetime, int]:
    return (parse_timestamp(record.at) or _EPOCH, record.id or 0)


def _expired(record: Record, moment: datetime) -> bool:
    expires = parse_timestamp(record.expires_at)
    return expires is not None and expires <= moment


def _digest_expired(record: Record, moment: datetime, ttl_days: int) -> bool:
    stamp = parse_timestamp(record.at)
    if stamp is None:
        return False  # без метки не наказываем: данные не теряем
    return stamp < moment - timedelta(days=ttl_days)


# ── забывание ────────────────────────────────────────────────────────


def forget(
    home: Path | str,
    key: str,
    *,
    all: bool = False,
    sessions_db: Path | str | None = None,
    jsonl: Path | str | None = None,
    index_db: Path | str | None = None,
) -> ForgetReport:
    """Забыть ключ в трёх хранилищах профиля (или всё при ``all=True``).

    Удаляются: факты с этим ключом **и** дайджесты, в которых есть то же слово
    (по основе, а не по подстроке: ``город`` не тронет «городская», ``дом`` —
    «домашний»); совпадающие строки ``messages_fts``/``_tri`` в ``state.db``.
    Все вхождения слова в другие факты не трогаются — это уровень «следов» W2.
    Сверх этого в ``state.db`` пишется надгробие: терм, его основы и граница
    ``message_cutoff`` (наибольший ``messages.id`` на момент забывания), чтобы
    перестройка индексов не вернула забытое в поиск.

    Перед перезаписью JSONL рядом кладётся одноразовая ``.bak`` (решение D8:
    повторные перезаписи её не затирают) — страховка для ``forget(key)``.
    ``all=True`` — полное стирание: ``.bak`` удаляется, чтобы забытое не
    оставалось открытым текстом, а надгробие «всё забыто» накрывает сообщения
    по срезу ``id``. Текст сообщений (``messages.content``) не меняется.

    ``jsonl``/``index_db``/``sessions_db`` передаёт вызывающий, знающий
    фактические пути профиля (нестандартное имя файла памяти и т. п.).
    """
    home = Path(home)
    wanted = fold(normalize_key(key))
    everything = bool(all)
    jsonl_path = Path(jsonl) if jsonl else home / MEMORY_DIR / MEMORY_FILENAME
    index_path = Path(index_db) if index_db else home / MEMORY_DIR / INDEX_FILENAME
    state_db = Path(sessions_db) if sessions_db else database_path(home)

    if not everything and not wanted:
        return ForgetReport(key=str(key or ""), all=everything)

    jsonl_removed = _forget_jsonl(jsonl_path, wanted, everything)
    if everything:
        _drop_backup(jsonl_path)
    index_removed = _sync_index(index_path, jsonl_path)
    messages_removed = _forget_messages(
        state_db, _messages_query(wanted), everything
    )
    _remember_forget(state_db, wanted, everything)

    report = ForgetReport(
        key=str(key or ""),
        all=everything,
        jsonl=jsonl_removed,
        index=index_removed,
        messages=messages_removed,
    )
    log.info(
        "Забывание %s: jsonl=%s, индекс=%s, сообщения=%s (всё=%s)",
        report.key or "«всё»",
        report.jsonl,
        report.index,
        report.messages,
        report.all,
    )
    return report


def _forget_jsonl(path: Path, wanted: str, everything: bool) -> int:
    """Убрать записи из JSONL; ``0`` — нечего удалять или запись не удалась."""
    if not path.exists():
        return 0
    records, broken = _read_jsonl(path)
    kept = [] if everything else [r for r in records if not _matches(r, wanted)]
    removed = len(records) - len(kept)
    if not removed:
        return 0
    if broken:
        log.warning(
            "В %s нечитаемых строк: %s — они сохраняются в %s и не переносятся",
            path.name,
            broken,
            path.name + BACKUP_SUFFIX,
        )
    if not _rewrite_jsonl(path, kept, keep_backup=not everything, force_backup=broken > 0):
        return 0
    return removed


def _matches(record: Mapping[str, Any], wanted: str) -> bool:
    """Совпадает ли запись с ключом.

    Факт — по нормализованному ключу (``ё``/``е`` не различаются). Дайджест —
    по **основам слов**: «договор» находит «договором», но «город» не находит
    «городская», а «дом» — «домашний» (иначе короткий ключ удалял лишнее).
    """
    raw_key = record.get("key")
    kind = str(record.get("kind") or (FACT_KIND if raw_key else ""))
    if kind == FACT_KIND:
        return fold(normalize_key(raw_key)) == wanted
    wanted_stems = {lexeme(token) for token in tokens_of(wanted)}
    if not wanted_stems:
        return False
    value_stems = {
        lexeme(token) for token in tokens_of(record.get("value"), min_length=1)
    }
    return wanted_stems <= value_stems


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Прочитать записи JSONL; битые строки пропускаются и считаются."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Память не прочитана: %s", exc)
        return [], 0
    records: list[dict[str, Any]] = []
    broken = 0
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            broken += 1
            continue
        if isinstance(data, dict):
            records.append(data)
        else:
            broken += 1
    return records, broken


def _replace(tmp_name: str, target: Path, *, attempts: int = 3) -> None:
    """Атомарная подмена файла (Windows-блокировки — :func:`prokop.paths.replace_file`)."""
    replace_file(tmp_name, target, attempts=attempts)


def _rewrite_jsonl(
    path: Path,
    records: list[dict[str, Any]],
    *,
    keep_backup: bool = True,
    force_backup: bool = False,
) -> bool:
    """Атомарно перезаписать JSONL, оставив ``.bak`` с прежним содержимым.

    Копия одноразовая (как в ``file_provider`` и в решении D8): первая же
    перезапись в профиле сохраняет исходный файл, повторные её не затирают —
    поэтому точкой восстановления остаётся самое раннее состояние.
    ``keep_backup=False`` — полное стирание без копии (``forget --all``);
    ``force_backup=True`` — обновить копию, потому что в файле есть нечитаемые
    строки и иначе они бы пропали без следа.
    """
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if keep_backup and (force_backup or not backup.exists()):
            shutil.copyfile(path, backup)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            _replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError as exc:
        log.warning("Память не перезаписана: %s", exc)
        return False
    return True


def _drop_backup(path: Path) -> None:
    """Удалить одноразовую копию: при полном забывании она хранит стёртое."""
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    try:
        if backup.exists():
            backup.unlink()
    except OSError as exc:
        log.warning("Резервная копия не удалена: %s", exc)


def _sync_index(db_path: Path, jsonl: Path) -> int:
    """Пересобрать индекс памяти из JSONL; возвращает число ушедших записей.

    Индекс производный: после правки файла он собирается заново, поэтому база
    и оба FTS гарантированно совпадают с источником истины.
    """
    if not db_path.exists():
        return 0
    try:
        store = MemoryStore(db_path)
    except sqlite3.Error as exc:
        log.warning("Индекс памяти не открыт: %s", exc)
        return 0
    try:
        before = store.counts()["records"]
        store.delete_all()
        if jsonl.exists():
            store.migrate_jsonl(jsonl)
        store.rebuild_superseded()
        return max(before - store.counts()["records"], 0)
    except sqlite3.Error as exc:
        log.warning("Индекс памяти не пересобран: %s", exc)
        return 0
    finally:
        store.close()


def _spelling_variants(wanted: str, *, limit: int = 16) -> list[str]:
    """Написания ключа, различающиеся ``е``/``ё`` (по одной подмене).

    ``wanted`` приходит в е-форме (``fold``), а сообщения в ``messages_fts``
    хранят исходный текст: «ёлка» и «елка» для FTS5 — разные слова. Поэтому к
    е-форме добавляются варианты с ``ё`` на месте каждой ``е``; для ключа
    «елка» это даёт «ёлка». Число вариантов ограничено, порядок стабилен.
    """
    base = fold(wanted)
    variants = [base]
    for index, char in enumerate(base):
        if char != "е" or len(variants) >= limit:
            continue
        variants.append(base[:index] + "ё" + base[index + 1 :])
    return variants


def _messages_query(wanted: str) -> str:
    """FTS-запрос по сообщениям: е- и ё-написания ключа через OR.

    Индексы сообщений хранят исходный текст, поэтому одного ``fold`` мало:
    ``forget("елка")`` обязан найти и «ёлку» (и наоборот).
    """
    queries = [
        sanitize_query(variant) for variant in _spelling_variants(wanted)
    ]
    return " OR ".join(dict.fromkeys(query for query in queries if query))


def _forget_messages(db_path: Path, fts_query: str, everything: bool) -> int:
    """Убрать совпадающие строки из ``messages_fts`` и ``_tri`` в ``state.db``.

    Совпадение определяется по объединению обоих индексов: обычный токенизатор
    даёт точное слово, триграммный — словоформы («договор» → «договора»,
    «договором»). Иначе в одном из индексов остался бы след забытого ключа.
    """
    if not db_path.exists():
        return 0
    if not everything and not fts_query:
        return 0
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        log.warning("База сообщений не открыта: %s", exc)
        return 0
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        present = [table for table in MESSAGES_FTS_TABLES if table in tables]
        if not present:
            return 0
        if everything:
            removed = max(
                int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in present
            )
            for table in present:
                conn.execute(f"DELETE FROM {table}")
            conn.commit()
            return removed

        ids: set[int] = set()
        for table in present:
            ids.update(
                int(row[0])
                for row in conn.execute(
                    f"SELECT rowid FROM {table} WHERE {table} MATCH ?", (fts_query,)
                )
            )
        if ids:
            for table in present:
                conn.executemany(
                    f"DELETE FROM {table} WHERE rowid = ?", [(i,) for i in ids]
                )
        conn.commit()
        return len(ids)
    except sqlite3.Error as exc:
        log.warning("Забывание в сообщениях не удалось: %s", exc)
        return 0
    finally:
        conn.close()


def _remember_forget(db_path: Path, wanted: str, everything: bool) -> None:
    """Записать надгробие забытого в существующую ``state.db``.

    Надгробие хранит терм, его основы и ``message_cutoff`` — наибольший
    ``messages.id`` на момент забывания: перестройка индекса не вернёт
    забытое, а сообщения, пришедшие позже, останутся искомыми. База не
    создаётся побочно: забывание не должно рождать ``state.db``.
    """
    if not db_path.exists():
        return
    if not everything and not wanted:
        return
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        log.warning("Надгробие не записано, база не открыта: %s", exc)
        return
    try:
        cutoff = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        )
        if everything:
            tombstones.record_all(conn, cutoff)
        else:
            tombstones.record_term(conn, wanted, cutoff)
        conn.commit()
    except sqlite3.Error as exc:
        log.warning("Надгробие забытого не записано: %s", exc)
    finally:
        conn.close()


# ── мелочи ───────────────────────────────────────────────────────────


def _opt_str(value: Any) -> Optional[str]:
    text = str(value) if value is not None else ""
    return text or None


def _opt_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
