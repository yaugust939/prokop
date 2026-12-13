"""Nudge learning loop: служебное сообщение «есть что сохранить?».

Nudge — это tool-сообщение в конце хода с маркерами ``<learning-nudge>…``.
Оно живёт только в истории (``TurnResult.messages``), но **не уходит модели**:
``AgentTurn._api_messages`` вычищает его перед каждым вызовом провайдера.
Поэтому дополнительные вызовы модели не появляются, а системный промпт не
пересобирается.

Модуль намеренно не пишет на диск: финализация хода не должна создавать
кандидатов (это делает CLI после хода) и не должна стоить дороже ~20 мс.
"""

from __future__ import annotations

import re
from typing import Any, Optional

#: Маркеры nudge-сообщения.
NUDGE_OPEN = "<learning-nudge>"
NUDGE_CLOSE = "</learning-nudge>"

#: Потолок длины nudge-сообщения вместе с маркерами.
NUDGE_MAX_CHARS = 480

#: Имя инструмента и идентификатор вызова для nudge-сообщения.
NUDGE_TOOL_NAME = "learning_nudge"
NUDGE_TOOL_CALL_ID = "learning-nudge"

#: Порог значимости хода по умолчанию (сколько признаков должно сработать).
NUDGE_THRESHOLD = 2

_PAIRED_RE = re.compile(re.escape(NUDGE_OPEN) + r".*?" + re.escape(NUDGE_CLOSE), re.DOTALL)
_PAIRED_FULL_RE = re.compile(
    r"^" + re.escape(NUDGE_OPEN) + r"(.*?)" + re.escape(NUDGE_CLOSE) + r"$", re.DOTALL
)


def is_nudge_message(message: Any) -> bool:
    """Nudge-сообщение ли это (по ``tool_name == "learning_nudge"``)."""
    if message is None:
        return False
    if isinstance(message, dict):
        name = message.get("tool_name")
    else:
        name = getattr(message, "tool_name", None)
    return name == NUDGE_TOOL_NAME


def scrub_nudge(text: Optional[str]) -> str:
    """Вырезать nudge-блоки из текста (включая незакрытый хвост)."""
    if not text:
        return ""
    cleaned = _PAIRED_RE.sub("", text)
    if NUDGE_OPEN in cleaned:
        # Незакрытый nudge: всё после открывающего маркера — служебное.
        cleaned = cleaned.split(NUDGE_OPEN, 1)[0]
    return cleaned.strip()


def wrap_nudge(text: str) -> str:
    """Обернуть текст в маркеры nudge, вычистив прежние блоки и обрезав длину.

    Обёртка идемпотентна: если на вход пришло уже обёрнутое сообщение, берётся
    его содержимое (маркеры не дублируются). Пустой текст даёт пустую строку.
    """
    raw = (text or "").strip()
    match = _PAIRED_FULL_RE.match(raw)
    body = match.group(1).strip() if match else scrub_nudge(raw)
    if not body:
        return ""
    budget = NUDGE_MAX_CHARS - len(NUDGE_OPEN) - len(NUDGE_CLOSE)
    if len(body) > budget:
        body = body[: max(0, budget - 1)].rstrip() + "…"
    return f"{NUDGE_OPEN}{body}{NUDGE_CLOSE}"


def build_nudge(signals: Any) -> str:
    """Текст nudge по признакам хода (без маркеров, их ставит :func:`wrap_nudge`)."""
    features = ", ".join(getattr(signals, "features", ()) or ()) or "—"
    tools = ", ".join(getattr(signals, "tools", ())[:4] or ()) or "—"
    return (
        f"Ход был сложным (сигналы: {features}; инструменты: {tools}). "
        "Если работа повторяемая, сохрани её как навык: кандидат записан в "
        "learning/candidates, публикация — только командой "
        "prokop skills promote <id>."
    )


class NudgeHook:
    """Хук конца хода: решает, нужен ли nudge, и возвращает его текст.

    Пишет только в память процесса (никаких файлов): кандидаты собирает
    CLI после хода, а сам ход остаётся дешёвым.
    """

    def __init__(
        self,
        *,
        max_candidates_per_day: int = 3,
        practices_dir: Optional[str] = None,
        threshold: int = NUDGE_THRESHOLD,
    ) -> None:
        self.max_candidates_per_day = max_candidates_per_day
        self.practices_dir = practices_dir
        self.threshold = threshold

    async def on_turn_end(self, messages: Any) -> Optional[str]:
        """Текст nudge для значимого хода; ``None`` — ход не значим."""
        from prokop.learning.signals import analyze_messages

        signals = analyze_messages(messages)
        if signals.score < self.threshold:
            return None
        return build_nudge(signals)
