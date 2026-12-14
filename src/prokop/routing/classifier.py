"""Эвристический классификатор задачи — без сети, LLM и зависимостей.

Классификация детерминированная и локальная: только строковые признаки.
Вид задачи определяет маршрут модели в роутере. Строгий приоритет:

``vision`` → ``long_context`` → ``subagent`` → ``tools`` → ``code`` → ``text``.

Оценка объёма контекста — грубая и документированная: ``max(1, chars // 3)``
символов на токен (единый приблизительный коэффициент для RU/EN, который
не требует токенизатора и не ходит в сеть).
"""

from __future__ import annotations

from dataclasses import dataclass

#: Виды задач, для которых роутер строит маршруты.
TASK_KINDS: tuple[str, ...] = (
    "text",
    "code",
    "long_context",
    "tools",
    "vision",
    "subagent",
)

#: Допустимый минимум оценки контекста (символов на токен).
_CHARS_PER_TOKEN = 3

#: Признаки задачи на код (RU/EN). Сравнение регистронезависимое.
CODE_MARKERS: tuple[str, ...] = (
    # EN / разметка и синтаксис
    "```",
    "def ",
    "class ",
    "import ",
    "traceback",
    "pytest",
    "stack trace",
    "npm ",
    "pip ",
    # расширения файлов
    ".py",
    ".js",
    ".ts",
    ".go",
    ".rs",
    ".sql",
    # команды
    "git ",
    # RU-маркеры кода
    "функци",
    "скрипт",
    "код",
    "программ",
    "отлад",
    "рефактор",
    "импорт",
    "модул",
    "класс ",
    "массив",
    "цикл",
    "переменн",
    "ошибк",
    "трейсбек",
    "тест",
    "баг",
)


@dataclass(frozen=True)
class TaskRequest:
    """Описание задачи для классификатора.

    ``text`` — пользовательский ввод; флаги — признаки окружения вызова;
    ``context_chars`` — известный объём контекста в символах (если не задан,
    берётся длина ``text``).
    """

    text: str
    has_tools: bool = False
    has_vision: bool = False
    is_subagent: bool = False
    context_chars: int | None = None


def estimate_tokens(chars: int) -> int:
    """Оценка числа токенов по числу символов: ``max(1, chars // 3)``.

    Коэффициент единый для RU/EN: это критерий порога, а не биллинг.
    Отрицательное или нулевое значение схлопывается к ``1``.
    """
    try:
        value = int(chars)
    except (TypeError, ValueError):
        value = 0
    return max(1, max(0, value) // _CHARS_PER_TOKEN)


def _looks_like_code(text: str) -> bool:
    """Есть ли в тексте признак задачи на код (RU/EN)."""
    lowered = text.lower()
    return any(marker in lowered for marker in CODE_MARKERS)


def classify(request: TaskRequest, *, long_context_tokens: int = 24000) -> str:
    """Классифицировать задачу в один из :data:`TASK_KINDS`.

    Приоритет строгий: vision → long_context → subagent → tools → code →
    text. ``long_context`` срабатывает, когда оценка объёма контекста
    (``estimate_tokens``) не меньше порога ``long_context_tokens``.
    """
    text = request.text if isinstance(request.text, str) else ""
    if request.has_vision:
        return "vision"
    chars = request.context_chars if request.context_chars is not None else len(text)
    if estimate_tokens(chars) >= int(long_context_tokens):
        return "long_context"
    if request.is_subagent:
        return "subagent"
    if request.has_tools:
        return "tools"
    if _looks_like_code(text):
        return "code"
    return "text"
