"""Верификация сводки субагента (W11).

Режимы:

- ``off`` — поведение 0.7.0 байт-в-байт: сводка доставляется как есть, второй
  ход и проверяющий ребёнок не запускаются;
- ``self`` — второй ход того же ребёнка просит перепроверить собственную сводку;
- ``reviewer`` — отдельный ``leaf``-ребёнок без инструментов выносит вердикт.

Верификация идёт в границах бюджета дерева: лишнего бюджета она не получает.
Отказ проверяющего **не блокирует** доставку и **не меняет** статус субагента —
к тексту сводки лишь добавляется блок замечаний (``format_verify_block``),
поэтому один форматтер используется и насосом, и графом. Вердикт — JSON-объект
``{"ok", "issues", "corrected"}``; разбор терпим к тексту вокруг объекта,
неразобранный ответ — ``None`` (проверка просто не даёт вердикта).

Секреты и ПДн в блок не попадают: форматтер печатает только замечания и
исправленную сводку, которые вернул проверяющий.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.subagents.config import SubagentsConfig, clamp_max_depth
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.roles import Role

#: Логгер подсистемы проверки: причины пропуска фиксируются в журнале.
log = get_logger("subagents.verify")

#: Верификация выключена: поведение 0.7.0 без изменений.
VERIFY_OFF = "off"
#: Второй ход того же ребёнка перепроверяет собственную сводку.
VERIFY_SELF = "self"
#: Отдельный лист-ребёнок без инструментов выносит вердикт.
VERIFY_REVIEWER = "reviewer"
#: Допустимые режимы верификации.
VERIFY_MODES = (VERIFY_OFF, VERIFY_SELF, VERIFY_REVIEWER)
#: Режим по умолчанию: поведение 0.7.0 не меняется.
DEFAULT_VERIFY_MODE = VERIFY_OFF

#: Назначение проверяющего ребёнка: отличает его от рабочих детей.
VERIFY_PURPOSE = "verify"
#: Маркер исчерпания повторов в сводке — такую сводку не проверяем.
REPLAY_EXHAUSTED_MARKER = "[REPLAY_EXHAUSTED]"
#: Порог содержательности сводки (символы) для детерминированной проверки.
MIN_SUMMARY_CHARS = 8

#: Инструкция проверяющего ребёнка (становится его целью, не текстом задачи).
REVIEWER_INSTRUCTIONS = (
    "Ты — проверяющий субагент. Проверь СВОДКУ из контекста: отвечает ли она на "
    "ЗАДАЧУ и не противоречит ли МАТЕРИАЛУ. Не переписывай материал целиком и не "
    "выдумывай придирок. Ответь одним JSON-объектом без текста вокруг: "
    '{"ok": true|false, "issues": ["..."], "corrected": "..."}. '
    "ok = true — сводка корректна; ok = false — перечисли конкретные замечания в "
    "issues; corrected — исправленная сводка, только когда без неё замечания "
    "непонятны. Инструменты тебе недоступны: опирайся только на контекст."
)

#: Промпт второго хода ребёнка в режиме ``self``: самопроверка сводки.
SELF_CHECK_PROMPT = (
    "Перепроверь только что выданную сводку по исходной задаче. Если она верна, "
    'ответь одним JSON-объектом {"ok": true}. Иначе верни '
    '{"ok": false, "issues": ["..."], "corrected": "..."} с конкретными '
    "замечаниями и, при необходимости, исправленной сводкой. Не добавляй текст "
    "вокруг JSON и не меняй задачу."
)

#: Хвостовые запятые перед закрывающей скобкой — частая ошибка модели.
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
#: Слова, которые считаются «истиной»/«ложью» при терпимом разборе ``ok``.
_TRUE_WORDS = frozenset({"true", "1", "yes", "ok", "да", "верно"})
_FALSE_WORDS = frozenset({"false", "0", "no", "нет", "неверно"})


def log_verify_skip(
    mode: Any, reason: str, *, subagent_id: Optional[str] = None
) -> str:
    """Зафиксировать причину пропуска проверки и вернуть её.

    Причина — короткий текст без содержимого сводки (статус, порог, бюджет),
    поэтому в журнал не попадают ПДн и секреты. Пишется в обоих режимах
    (``self`` и ``reviewer``), чтобы пропуск не был молчаливым.
    """
    suffix = f" субагент {subagent_id}" if subagent_id else ""
    log.info(
        "верификация пропущена (%s%s): %s",
        normalize_verify_mode(mode),
        suffix,
        reason,
    )
    return reason


def normalize_verify_mode(value: Any) -> str:
    """Привести режим верификации к ``off``/``self``/``reviewer``.

    Регистр не важен; мусор, ``None`` и неизвестные строки трактуются как
    ``off``: включить проверку можно только явным допустимым значением.
    """
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in VERIFY_MODES:
            return mode
    return VERIFY_OFF


@dataclass(frozen=True)
class VerifyVerdict:
    """Вердикт проверки сводки.

    ``ok`` — сводка принята; ``issues`` — конкретные замечания; ``corrected`` —
    исправленная сводка, если проверяющий её предложил. Отказ не меняет статус
    субагента и не блокирует доставку.
    """

    ok: bool
    issues: tuple[str, ...] = ()
    corrected: Optional[str] = None

    @property
    def rejected(self) -> bool:
        """Вердикт — отказ (для читаемости в вызывающем коде)."""
        return not self.ok

    def to_dict(self) -> dict[str, Any]:
        """Представление вердикта для журнала и тестов."""
        return {
            "ok": self.ok,
            "issues": list(self.issues),
            "corrected": self.corrected,
        }


def _coerce_bool(value: Any) -> Optional[bool]:
    """Терпимо привести значение ``ok`` к bool; неразборчивое — ``None``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
    return None


def _coerce_issues(value: Any) -> list[str]:
    """Привести замечания к списку непустых строк."""
    if value is None:
        return []
    if isinstance(value, str):
        body = value.strip()
        return [body] if body else []
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    issues: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            issues.append(text)
    return issues


def _coerce_text(value: Any) -> Optional[str]:
    """Привести исправленную сводку к непустой строке или ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _load_object(candidate: str) -> Optional[dict[str, Any]]:
    """Разобрать JSON/питоноподобный объект терпимо к хвостовым запятым."""
    for text in (candidate, _TRAILING_COMMA.sub(r"\1", candidate)):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            try:
                value = ast.literal_eval(text)
            except (TypeError, ValueError, SyntaxError):
                continue
        if isinstance(value, dict):
            return value
    return None


def parse_verdict(text: Any) -> Optional[VerifyVerdict]:
    """Разобрать вердикт проверяющего из ответа модели.

    Берётся от первого ``{`` до последнего ``}``, поэтому текст вокруг объекта
    (пояснения, ограждения кода) не мешает. Не разобралось, это не объект или
    в нём нет ни одного известного ключа — ``None``.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    raw = _load_object(text[start : end + 1])
    if raw is None:
        return None
    if not ({"ok", "issues", "corrected"} & set(raw)):
        return None
    issues = _coerce_issues(raw.get("issues"))
    ok_value = _coerce_bool(raw.get("ok")) if "ok" in raw else None
    if ok_value is None:
        # ``ok`` не задан или неразборчив — выводим из наличия замечаний.
        ok_value = not issues
    return VerifyVerdict(
        ok=ok_value,
        issues=tuple(issues),
        corrected=_coerce_text(raw.get("corrected")),
    )


@dataclass(frozen=True)
class ReviewerSpec:
    """Описание проверяющего ребёнка: та же глубина, без инструментов.

    ``purpose = "verify"`` отличает проверку от рабочего порождения, а
    ``verify = "off"`` запрещает рекурсивную верификацию самого проверяющего.
    """

    goal: str
    context: str = ""
    role: str = Role.LEAF.value
    depth: int = 1
    purpose: str = VERIFY_PURPOSE
    verify: str = VERIFY_OFF
    tools: tuple[dict[str, Any], ...] = ()
    model: Optional[str] = None
    #: Снимок секции ``subagents``: уходит в описание ребёнка-проверяющего.
    config: Optional[SubagentsConfig] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "depth", clamp_max_depth(self.depth))

    def to_child_spec(self) -> ChildSpec:
        """Описание проверяющего как ``ChildSpec`` без потери контракта.

        Проверяющий остаётся ``leaf`` без инструментов, с ``purpose="verify"``
        и ``verify="off"`` — иначе он получил бы инструменты родителя и мог бы
        проверяться повторно (риск рекурсии). Глубина — как у проверяемого,
        ``config`` — снимок секции (если задан).
        """
        return ChildSpec(
            goal=self.goal,
            context=self.context,
            role=self.role,
            depth=self.depth,
            config=self.config,
            model=self.model,
            verify=VERIFY_OFF,
            purpose=VERIFY_PURPOSE,
            allow_tools=False,
        )


def _clean(value: Any) -> str:
    """Текст раздела контекста без ведущих/хвостовых пробелов."""
    if value is None:
        return ""
    return str(value).strip()


def build_reviewer_spec(
    task: str,
    material: str = "",
    summary: str = "",
    *,
    depth: int = 1,
    model: Optional[str] = None,
    config: Optional[SubagentsConfig] = None,
) -> ReviewerSpec:
    """Собрать описание проверяющего ребёнка.

    Цель — инструкция проверяющего, контекст — три раздела ЗАДАЧА/МАТЕРИАЛ/
    СВОДКА. Инструментов нет (``tools = ()``), глубина — как у проверяемого
    ребёнка, модель может быть задана отдельно (``verify_model``), ``config`` —
    снимок секции ``subagents`` для ``to_child_spec``.
    """
    context = "\n\n".join(
        (
            f"ЗАДАЧА:\n{_clean(task)}",
            f"МАТЕРИАЛ:\n{_clean(material)}",
            f"СВОДКА:\n{_clean(summary)}",
        )
    )
    return ReviewerSpec(
        goal=REVIEWER_INSTRUCTIONS,
        context=context,
        depth=depth,
        model=model,
        config=config,
    )


def _issues_count_word(count: int) -> str:
    """Склонение слова «замечание» для счётчика в блоке проверки."""
    if count % 10 == 1 and count % 100 != 11:
        return "замечание"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "замечания"
    return "замечаний"


def format_verify_block(
    mode: Any, verdict: Optional[VerifyVerdict] = None
) -> str:
    """Блок проверки для текста доставки (один для насоса и графа).

    Режим ``off`` не добавляет ничего. Отказ печатает строку
    «Проверка: не пройдена (N замечаний)», пункты замечаний и предлагаемую
    правку; принятый вердикт — «Проверка: пройдена». Отсутствие вердикта
    печатается как «доставлено без изменений» — пропуск проверки не блокирует
    сводку.
    """
    normalized = normalize_verify_mode(mode)
    if normalized == VERIFY_OFF:
        return ""
    if verdict is None:
        return "Проверка: вердикт не получен — сводка доставлена без изменений"
    if verdict.ok:
        return "Проверка: пройдена"
    count = len(verdict.issues)
    parts = [f"Проверка: не пройдена ({count} {_issues_count_word(count)})"]
    parts.extend(f"- {issue}" for issue in verdict.issues)
    if verdict.corrected:
        parts.append(f"Предлагаемая правка: {verdict.corrected}")
    return "\n".join(parts)


def deterministic_precheck(
    result: SubagentResult, *, min_chars: int = MIN_SUMMARY_CHARS
) -> Optional[str]:
    """Дешёвая проверка сводки до вызова модели.

    Возвращает причину пропуска или ``None``, если сводку стоит проверять.
    Проверяются: статус ``done`` (не ``truncated``/``stopped``), непустая
    сводка, длина не меньше порога и отсутствие маркера ``[REPLAY_EXHAUSTED]``.
    """
    try:
        threshold = max(1, int(min_chars))
    except (TypeError, ValueError):
        threshold = MIN_SUMMARY_CHARS
    status = str(getattr(result, "status", "") or "").strip().lower()
    if status in (
        SubagentStatus.TRUNCATED.value,
        SubagentStatus.STOPPED.value,
    ):
        return f"сводка не проверяется: статус {status}"
    if status != SubagentStatus.DONE.value:
        return f"статус не done: {status or '—'}"
    summary = str(getattr(result, "summary", "") or "").strip()
    if not summary:
        return "пустая сводка"
    if REPLAY_EXHAUSTED_MARKER in summary:
        return f"сводка содержит {REPLAY_EXHAUSTED_MARKER}"
    if len(summary) < threshold:
        return f"сводка короче порога ({len(summary)} < {threshold})"
    return None
