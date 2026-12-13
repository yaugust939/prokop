#!/usr/bin/env python3
"""Общие заготовки двух графов-роёв M4 (0.7.0).

Модуль держит то, что у ``sweep-domains`` и ``legal-deadlines`` общее: правило
слага, загрузчики входных JSON/YAML по переменным окружения, шаблоны целей и
контекстов, контракт сводки ``summary``.

Правила, которые здесь закреплены:

* вход читается **только на чтение** и только из каталога эксперимента: пути
  берутся из ``M4_DOMAINS`` / ``M4_PROBE`` / ``M4_DEADLINES``, иначе — дефолты
  рядом (``data/domains.yaml``, ``work/probe.json``, ``work/deadlines.json``);
  относительный путь из переменной окружения считается от каталога эксперимента,
  поэтому сборка графа не зависит от текущего каталога процесса;
* в ``goal`` и ``context`` не попадает ничего изменчивого: ни времени, ни
  случайности, ни абсолютных путей — иначе ``structure_hash`` перестанет быть
  отпечатком структуры;
* пропавший файл пробы или сроков не валит сборку: досье честно говорит «данных
  нет», и граф остаётся валидным (важно для офлайна и для чужой машины);
* из карточек сроков в контекст идут только ``id/title(≤120)/date/days_left/
  owner/case`` — тела карточек и всё лишнее остаются в источнике.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: Каталог эксперимента (``graphs/`` → на уровень выше).
EXPERIMENT_DIR = Path(__file__).resolve().parent.parent

DEFAULT_DOMAINS = EXPERIMENT_DIR / "data" / "domains.yaml"
DEFAULT_PROBE = EXPERIMENT_DIR / "work" / "probe.json"
DEFAULT_DEADLINES = EXPERIMENT_DIR / "work" / "deadlines.json"

#: Переменные окружения, которыми подменяются входные файлы.
ENV_DOMAINS = "M4_DOMAINS"
ENV_PROBE = "M4_PROBE"
ENV_DEADLINES = "M4_DEADLINES"
ENV_WRITE = "M4_WRITE"

#: Правило идентификатора узла (то же, что у валидатора графа).
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# --- контракт сводки -------------------------------------------------------
# Сводка шага — одна строка: вердикт и доказательство. По этой строке ветвление
# графа принимает решение, поэтому формат жёсткий и проверяемый машиной.

#: Что обязан вернуть исполнитель шага — дословная подсказка для промпта.
SUMMARY_CONTRACT = "VERDICT=OK|WARN|FAIL;EVIDENCE=<факт из досье, одна фраза>"
#: Допустимые вердикты.
SUMMARY_VERDICTS = ("OK", "WARN", "FAIL")
#: Разбор сводки: ``VERDICT=<вердикт>;EVIDENCE=<непустое доказательство>``.
SUMMARY_RE = re.compile(r"^VERDICT=(OK|WARN|FAIL);EVIDENCE=(?P<evidence>\S.*)$")
#: Сколько символов доказательства считаем достаточным (нижняя граница).
EVIDENCE_MIN_CHARS = 8

# --- правила дайджеста сроков ----------------------------------------------

#: Поля карточки, которые доходят до контекста шага (без тел и без лишнего).
DEADLINE_FIELDS = ("id", "title", "date", "days_left", "owner", "case")
#: Предел длины заголовка карточки в контексте.
TITLE_LIMIT = 120
#: Сколько ближайших сроков берём в дайджест.
NEAR_LIMIT = 30
#: Окно «P0» в днях: срок наступит в пределах недели (0..7).
P0_WINDOW_DAYS = 7
#: Маркер в сводке ``triage``, по которому ветвление понимает «просрочки нет».
ESCALATE_MARK = "OVERDUE=0"

# --- шаблоны целей и контекстов --------------------------------------------

#: Правила досье хоста: что считать и как отвечать.
DOSSIER_RULES = (
    "Ты смотришь один хост из реестра доменов. В контексте — досье: DNS, TLS, HTTP "
    "и заметка реестра. Оцени, что сломано и что делать вебмастеру. Ничего не запускай "
    "и не меняй на хосте: только чтение и суждение по досье."
)

#: Правила сведения 13 досье в одну картину.
CONSOLIDATE_RULES = (
    "Ты сводишь досье 13 хостов в одну картину. В контексте — результаты веток. "
    "Не пересказывай каждую ветку: назови красное (что сломано), зелёное (что в порядке), "
    "и сгруппируй причины: просроченный сертификат, чужое имя в сертификате, нет DNS, "
    "сайт отдаёт ошибку. Дай список действий по приоритету."
)

#: Правила финального отчёта роя.
REPORT_RULES = (
    "Собери короткий отчёт по партии хостов: сколько проверено, сколько красных, "
    "три главные проблемы и что делать на этой неделе. Отчёт — для вебмастера, "
    "без пересказа досье."
)

#: Цель шага сведения.
CONSOLIDATE_GOAL = "Сведи 13 досье хостов в одну картину: красное, зелёное, причины, приоритет действий."
#: Цель финального отчёта.
REPORT_GOAL = (
    "Собери отчёт по партии хостов: счёт, три главные проблемы, действия на неделю."
)

#: Правила шага триажа сроков.
TRIAGE_RULES = (
    "Перед тобой срез сроков юридической картотеки. Собери дайджест для юриста: "
    "что просрочено, что наступит в ближайшие дни, кто владелец. "
    "Сводку дай строкой контракта: OPEN=<n>;OVERDUE=<m>;P0=<k>, где P0 — сроки "
    f"в пределах {P0_WINDOW_DAYS} дней. Шаги и записи не выполняй."
)

#: Цель шага триажа.
TRIAGE_GOAL = (
    "Собери дайджест сроков: просрочено, ближайшие, владельцы; сводка OPEN/OVERDUE/P0."
)

#: Записка эскалации (просрочки есть).
ESCALATION_NOTE = (
    "Просрочки есть. Назови поимённо сроки с days_left < 0, оцени последствия "
    "пропуска и предложи очередность разбора. Требуется решение юриста, а не "
    "молчаливое продление сроков."
)

#: Записка рутины (просрочек нет).
ROUTINE_NOTE = (
    "Просрочек нет. Подтверди, что сроки в порядке, назови ближайший и владельца, "
    "и предложи плановую проверку без срочных действий."
)

#: Цель шага отчёта по срокам.
DEADLINE_REPORT_GOAL = "Собери отчёт по срокам: состояние, риски, что делать юристу."

#: Правила шага «заявка на запись» (только payload, без исполнения).
WRITE_RULES = (
    "Сформируй ровно payload запроса на запись в картотеку: какие карточки и какие поля "
    "меняются, новое значение, основание. Запись НЕ выполняй: ни файлов, ни API — "
    "только текст запроса для человека. Если основание не указано в контексте, "
    "поставь REQUIRES=human."
)

#: Цель шага «заявка на запись».
WRITE_GOAL = (
    "Сформируй payload записи в картотеку (без исполнения) для подтверждения человеком."
)

#: Кого звать на гейт записи.
WRITE_WAIT_ATTENTION = "юрист / человек"
#: Почему гейт записи нужен.
WRITE_WAIT_REASON = (
    "запись в чужой контур (SERV_URIST) — только после явного подтверждения"
)


# --- пути и окружение ------------------------------------------------------


def sys_path(*extra: str | Path) -> list[str]:
    """Поставить каталог модуля (и доп. пути) в начало ``sys.path``.

    Нужен файлам графов и тестам: CLI грузит граф по пути, и без этого
    ``import _common`` не находится.
    """
    entries = [Path(__file__).resolve().parent, *(Path(item) for item in extra)]
    added: list[str] = []
    for entry in reversed(entries):
        text = str(entry)
        if text not in sys.path:
            sys.path.insert(0, text)
            added.append(text)
    return added


def _env_path(name: str, default: Path) -> Path:
    """Файл входа: значение переменной окружения (относительно эксперимента) или дефолт."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (EXPERIMENT_DIR / path).resolve()


def write_enabled(explicit: bool | None = None) -> bool:
    """Режим записи: явный аргумент, иначе ``M4_WRITE`` (0/1)."""
    if explicit is not None:
        return bool(explicit)
    raw = (os.environ.get(ENV_WRITE) or "").strip()
    if raw in ("", "0", "false", "False"):
        return False
    if raw in ("1", "true", "True"):
        return True
    raise ValueError(f"{ENV_WRITE}={raw!r}: допустимо 0 или 1")


def slug(value: Any) -> str:
    """Проверить и вернуть слаг по правилу ``^[a-z0-9][a-z0-9_-]{0,63}$``."""
    text = str(value if value is not None else "").strip()
    if not SLUG_RE.match(text):
        raise ValueError(f"слаг {value!r} не по правилу {SLUG_RE.pattern}")
    return text


# --- загрузчики входа ------------------------------------------------------


def _short(value: Any, limit: int = 160) -> str:
    """Однострочный обрезанный текст (в контекст не тащим длинные хвосты)."""
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _load_json(path: Path) -> Any:
    """JSON или ``None``: отсутствие файла — штатная ситуация, не сбой."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def load_domains() -> list[dict[str, Any]]:
    """Записи ``domains.yaml`` (13 штук, порядок файла сохраняется)."""
    path = _env_path(ENV_DOMAINS, DEFAULT_DOMAINS)
    if not path.is_file():
        raise FileNotFoundError(f"нет входного файла хостов: {path} (M4_DOMAINS)")
    try:
        import yaml  # PyYAML — зависимость проекта
    except ImportError as exc:  # pragma: no cover - окружение проекта всегда с PyYAML
        raise RuntimeError("нужен PyYAML (зависимость проекта)") from exc
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, list) or not hosts:
        raise ValueError(f"в {path} нет списка hosts")
    return [dict(item) for item in hosts if isinstance(item, dict)]


def load_probe() -> list[dict[str, Any]]:
    """Записи ``probe.json``; нет файла — пустой список (досье скажет «пробы нет»)."""
    data = _load_json(_env_path(ENV_PROBE, DEFAULT_PROBE))
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return [dict(item) for item in hosts or [] if isinstance(item, dict)]


def load_deadlines() -> dict[str, Any]:
    """``deadlines.json``; нет файла — пустой срез (дайджест скажет «данных нет»)."""
    data = _load_json(_env_path(ENV_DEADLINES, DEFAULT_DEADLINES))
    return data if isinstance(data, dict) else {}


# --- досье хоста -----------------------------------------------------------


def probe_index(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Индекс пробы по имени хоста."""
    return {str(record.get("host") or ""): record for record in records}


def _fmt_days(value: Any) -> str:
    """Дни до истечения: ``+60`` / ``-5`` / ``n/a``."""
    if not isinstance(value, int) or isinstance(value, bool):
        return "n/a"
    return f"{value:+d}"


def _tls_line(probe: dict[str, Any]) -> str:
    """Строка TLS из записи пробы."""
    error = probe.get("tls_error")
    parts: list[str] = []
    if error:
        parts.append(f"проверка не прошла: {error}")
    else:
        parts.append("проверка пройдена")
    if probe.get("not_after"):
        parts.append(
            f"до {probe['not_after']}, осталось {_fmt_days(probe.get('days_left'))} дн."
        )
    if probe.get("issuer"):
        parts.append(f"издатель {_short(probe['issuer'], 60)}")
    if probe.get("subject_cn"):
        parts.append(f"CN {_short(probe['subject_cn'], 80)}")
    if probe.get("tls_error_detail") and error:
        parts.append(f"деталь: {_short(probe['tls_error_detail'], 120)}")
    return "TLS: " + "; ".join(parts)


def host_dossier(host: dict[str, Any], probe: dict[str, Any] | None) -> str:
    """Досье одного хоста для шага-ветки: только факты, без путей и времени."""
    head = (
        f"Хост: {host.get('host', '')} · slug {host.get('slug', '')} · "
        f"строка реестра {host.get('registry_row', '?')}"
    )
    lines = [head]
    if probe is None:
        lines.append(
            "Проба: данных нет (work/probe.json не найден) — судить по заметке реестра."
        )
    else:
        if probe.get("dns_ok"):
            ips = ", ".join(str(ip) for ip in probe.get("ips") or []) or "нет адресов"
            lines.append(f"DNS: ok → {_short(ips, 120)}")
        else:
            lines.append(f"DNS: провал ({_short(probe.get('dns_error'), 120)})")
        lines.append(_tls_line(probe))
        status = probe.get("http_status")
        if status is not None:
            lines.append(f"HTTP: {status}")
        else:
            lines.append(
                f"HTTP: нет статуса ({_short(probe.get('http_error'), 120) or 'проба не дошла'})"
            )
        reds = probe.get("reds") or []
        lines.append(
            "Флаги: " + (", ".join(str(flag) for flag in reds) if reds else "нет")
        )
    note = _short(host.get("note"), 200)
    if note:
        lines.append(f"Заметка реестра: {note}")
    lines.append(f"Ответ: {SUMMARY_CONTRACT}")
    return "\n".join(lines)


# --- дайджест сроков -------------------------------------------------------


def deadline_title(item: dict[str, Any]) -> str:
    """Заголовок карточки (≤120) или пустая строка, если заголовка нет."""
    return _short(item.get("title"), TITLE_LIMIT)


def near_deadlines(
    source: dict[str, Any], limit: int = NEAR_LIMIT
) -> list[dict[str, Any]]:
    """Ближайшие сроки: ``limit`` записей, просрочка и ближайшие — первыми."""
    items = [dict(item) for item in source.get("items") or [] if isinstance(item, dict)]
    items.sort(
        key=lambda item: (int(item.get("days_left") or 0), str(item.get("id") or ""))
    )
    return items[:limit]


#: Как поле карточки попадает в строку дайджеста (порядок задаёт ``DEADLINE_FIELDS``).
_DEADLINE_RENDER: dict[str, Callable[[dict[str, Any]], str]] = {
    "id": lambda item: str(item.get("id") or ""),
    "title": deadline_title,
    "date": lambda item: f"date={item.get('date') or 'n/a'}",
    "days_left": lambda item: f"days_left={_fmt_days(item.get('days_left'))}",
    "owner": lambda item: f"owner={_short(item.get('owner'), 40) or 'n/a'}",
    "case": lambda item: f"case={_short(item.get('case'), 40) or 'n/a'}",
}


def deadline_parts(item: dict[str, Any]) -> list[str]:
    """Поля карточки для дайджеста: ровно ``DEADLINE_FIELDS``, без дубля id в заголовке."""
    node_id = str(item.get("id") or "")
    parts: list[str] = []
    for field in DEADLINE_FIELDS:
        text = _DEADLINE_RENDER[field](item)
        if field == "title" and (not text.strip() or text == node_id):
            continue
        parts.append(text)
    return parts


def deadlines_digest(source: dict[str, Any], limit: int = NEAR_LIMIT) -> str:
    """Дайджест сроков для триажа: только ``id/title/date/days_left/owner/case``."""
    items = near_deadlines(source, limit)
    if not items:
        return (
            "Сроки: данных нет (work/deadlines.json не найден или пуст).\n"
            f"Ответ обязателен строкой: OPEN=0;OVERDUE=0;P0=0 и {SUMMARY_CONTRACT}"
        )
    overdue = sum(1 for item in items if int(item.get("days_left") or 0) < 0)
    header = (
        f"Сроки: картотека DL, срез на {source.get('as_of') or 'n/a'}, "
        f"всего в области {source.get('in_scope', len(items))}, "
        f"просрочено {source.get('overdue', overdue)}, "
        f"в пределах {source.get('horizon_days', 30)} дней "
        f"{source.get('by_horizon', {}).get('count', 'n/a')}."
    )
    contract_line = (
        "Сводка обязательна строкой: OPEN=<n>;OVERDUE=<m>;P0=<k>, "
        f"P0 — сроки в пределах {P0_WINDOW_DAYS} дней."
    )
    lines = [
        header,
        f"Показаны {len(items)} ближайших (не больше {limit}).",
        contract_line,
        "",
    ]
    for item in items:
        lines.append("- " + " · ".join(deadline_parts(item)))
    if not any(deadline_title(item) for item in items):
        hint = (
            "Заголовков карточек в срезе нет (в deadlines.json только id): оценивай по срокам, "
            "владельцам и делам, названия не выдумывай."
        )
        lines += ["", hint]
    lines.append("")
    lines.append(f"Ответ: {SUMMARY_CONTRACT}")
    return "\n".join(lines)


def summary_ok(text: str) -> bool:
    """Сводка соответствует контракту ``VERDICT=…;EVIDENCE=…``."""
    match = SUMMARY_RE.match((text or "").strip())
    return bool(match) and len(match.group("evidence").strip()) >= EVIDENCE_MIN_CHARS


def parse_summary(text: str) -> tuple[str, str] | None:
    """(вердикт, доказательство) или ``None``, если сводка не по контракту."""
    match = SUMMARY_RE.match((text or "").strip())
    if not match:
        return None
    verdict = match.group(1)
    if verdict not in SUMMARY_VERDICTS:
        return None
    return verdict, match.group("evidence").strip()


__all__ = [
    "CONSOLIDATE_GOAL",
    "CONSOLIDATE_RULES",
    "DEADLINE_FIELDS",
    "DEADLINE_REPORT_GOAL",
    "DEFAULT_DEADLINES",
    "DEFAULT_DOMAINS",
    "DEFAULT_PROBE",
    "DOSSIER_RULES",
    "ENV_DEADLINES",
    "ENV_DOMAINS",
    "ENV_PROBE",
    "ENV_WRITE",
    "ESCALATE_MARK",
    "ESCALATION_NOTE",
    "EVIDENCE_MIN_CHARS",
    "EXPERIMENT_DIR",
    "NEAR_LIMIT",
    "P0_WINDOW_DAYS",
    "REPORT_GOAL",
    "REPORT_RULES",
    "ROUTINE_NOTE",
    "SLUG_RE",
    "SUMMARY_CONTRACT",
    "SUMMARY_RE",
    "SUMMARY_VERDICTS",
    "TITLE_LIMIT",
    "TRIAGE_GOAL",
    "TRIAGE_RULES",
    "WRITE_GOAL",
    "WRITE_RULES",
    "WRITE_WAIT_ATTENTION",
    "WRITE_WAIT_REASON",
    "deadline_title",
    "deadlines_digest",
    "host_dossier",
    "load_deadlines",
    "load_domains",
    "load_probe",
    "near_deadlines",
    "parse_summary",
    "probe_index",
    "slug",
    "summary_ok",
    "sys_path",
    "write_enabled",
]
