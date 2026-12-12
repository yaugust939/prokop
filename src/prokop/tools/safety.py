"""Разрешения для команд терминала.

Три уровня: жёсткий блок-лист (команды, не выполняемые никогда, даже в
режиме полного доверия), детектор опасных команд (требуется одобрение
пользователя) и пользовательский deny-лист по глоб-паттернам.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from enum import Enum
from typing import Iterable

#: Решение по команде.
class ApprovalDecision(Enum):
    ALLOWED = "allowed"
    NEEDS_APPROVAL = "needs_approval"
    BLOCKED = "blocked"


#: Жёсткий блок-лист: никогда не выполняются.
HARDLINE_PATTERNS: tuple[str, ...] = (
    r"\brm\s+(-[a-zA-Z]*[rR][a-zA-Z]*\s+)+/(\s|$)",        # рекурсивное удаление корня
    r"\brm\s+-[a-zA-Z]*[rR][a-zA-Z]*\s+/(etc|usr|bin|sbin|boot|home)\b",
    r"\bmkfs\b",
    r"\bdd\s+.*\bof=/dev/",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",            # fork-bomb
    r"\bkill\s+-1\b",
    r"\bkillall\s+-1\b",
    r"\b(shutdown|reboot|halt|poweroff)\b",
    r">\s*/dev/sda\b",
    # Удаление корня из кода: `shutil.rmtree('/')` и родственные вызовы.
    r"\brmtree\s*\(\s*(?:[\"'])?/{1,2}(?:[\"'])?\s*[,)]",
)

#: Опасные команды: требуется одобрение.
DANGEROUS_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\s+(-[a-zA-Z]*[rR][a-zA-Z]*\s+)+", "рекурсивное удаление"),
    (r"\bchmod\s+(-R\s+)?777\b", "chmod 777"),
    (r"\|\s*(ba)?sh\b", "передача вывода в оболочку"),
    (r"\bcurl\b.*\|\s*(ba)?sh\b", "загрузка и исполнение скрипта"),
    (r"\bwget\b.*\|\s*(ba)?sh\b", "загрузка и исполнение скрипта"),
    (r"\beval\b", "eval"),
    (r"(rmv|sudo)\s+rm\s+-rf", "sudo rm -rf"),
    (r">\s*/etc/", "перезапись системного файла"),
    (r"\bbase64\s+-d\b", "обфускация через base64"),
    (r"\bgit\s+push\s+.*(--force|-f)\b", "принудительный push"),
    (r"\bDROP\s+DATABASE\b", "удаление базы данных"),
)

_compiled_hardline = tuple(re.compile(p, re.IGNORECASE) for p in HARDLINE_PATTERNS)
_compiled_dangerous = tuple((re.compile(p, re.IGNORECASE), label) for p, label in DANGEROUS_PATTERNS)

#: Цели, удаление которых рекурсивно считается удалением корня/дома.
_ROOT_TARGETS = frozenset({"/", "/*", "~", "~/", "~/*", "$HOME", "$HOME/*"})


def _tokens(command: str) -> list[str]:
    """Разобрать команду в токены (кавычки снимаются, ошибки — грубый split)."""
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _is_root_target(token: str) -> bool:
    """Цель удаления — корень, корень целиком или домашний каталог."""
    text = token.strip().strip("'\"").strip()
    if text in _ROOT_TARGETS:
        return True
    return bool(re.fullmatch(r"/+", text) or re.fullmatch(r"/\*+", text))


def _is_destructive(command: str) -> bool:
    """Рекурсивное удаление корня или ``find / -delete`` — всегда запрет.

    Обходит кавычки и `//`, `/*`, `~`, `$HOME`: цель нормализуется до
    токенов, а не сравнивается с одной строкой-шаблоном.
    """
    tokens = _tokens(command)
    if not tokens:
        return False
    head = tokens[0].rsplit("/", 1)[-1]
    if head == "rm":
        flags = [token for token in tokens[1:] if token.startswith("-")]
        recursive = any(
            token == "--recursive" or ("r" in token.lower()) for token in flags
        )
        if recursive:
            targets = [token for token in tokens[1:] if not token.startswith("-")]
            if any(_is_root_target(target) for target in targets):
                return True
    if head == "find" and "-delete" in tokens:
        roots = [token for token in tokens[1:] if not token.startswith("-")]
        if any(_is_root_target(root) for root in roots):
            return True
    return False


def classify_command(command: str, deny_patterns: Iterable[str] = ()) -> ApprovalDecision:
    """Классифицировать команду терминала.

    Порядок: жёсткий блок-лист (в том числе на команде без кавычек) →
    рекурсивное удаление корня → пользовательский deny-лист → детектор
    опасных команд (тоже на команде без кавычек) → разрешено.

    Проверка «без кавычек» ловит склейку вида ``e''val``: без неё команда
    выглядела бы безобидной, а оболочка собрала бы ``eval``.
    """
    command = (command or "").strip()
    if not command:
        return ApprovalDecision.ALLOWED
    dequoted = command.replace("'", "").replace('"', "")

    for pattern in _compiled_hardline:
        if pattern.search(command) or pattern.search(dequoted):
            return ApprovalDecision.BLOCKED

    if _is_destructive(command):
        return ApprovalDecision.BLOCKED

    lowered = command.lower()
    for glob in deny_patterns:
        if glob and fnmatch.fnmatch(lowered, glob.lower()):
            return ApprovalDecision.BLOCKED

    for pattern, _label in _compiled_dangerous:
        if pattern.search(command) or pattern.search(dequoted):
            return ApprovalDecision.NEEDS_APPROVAL

    return ApprovalDecision.ALLOWED


def danger_label(command: str) -> str | None:
    """Метка опасности для отображения пользователю."""
    for pattern, label in _compiled_dangerous:
        if pattern.search(command or ""):
            return label
    return None
