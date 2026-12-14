"""Тесты эвристического классификатора задач (без сети)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from prokop.routing.classifier import (
    CODE_MARKERS,
    TASK_KINDS,
    TaskRequest,
    classify,
    estimate_tokens,
)

CLASSIFIER_PATH = Path(__file__).resolve().parents[1] / "prokop" / "routing" / "classifier.py"


def test_task_kinds_tuple_matches_contract():
    assert TASK_KINDS == ("text", "code", "long_context", "tools", "vision", "subagent")


def test_estimate_tokens_minimum_and_formula():
    assert estimate_tokens(0) == 1
    assert estimate_tokens(1) == 1
    assert estimate_tokens(2) == 1
    assert estimate_tokens(3) == 1
    assert estimate_tokens(9) == 3
    assert estimate_tokens(30000) == 10000
    assert estimate_tokens(-5) == 1


def test_empty_input_classifies_as_text():
    assert classify(TaskRequest("")) == "text"
    assert classify(TaskRequest("   ")) == "text"


def test_plain_text_is_text():
    assert classify(TaskRequest("привет")) == "text"
    assert classify(TaskRequest("расскажи кратко про морские приливы")) == "text"


@pytest.mark.parametrize(
    "text",
    [
        "напиши функцию на python",
        "исправь ошибку в скрипте",
        "посмотри Traceback",
        "запусти pytest",
        "```python\nprint('hi')\n```",
        "def solve(x): return x",
        "class Foo:\n    pass",
        "import os",
        "поправь файл main.py",
        "сделай миграцию в schema.sql",
        "git status",
        "отрефактор код модуля",
    ],
)
def test_code_markers_ru_and_en(text):
    assert classify(TaskRequest(text)) == "code"


def test_code_markers_include_required_english_tokens():
    lowered = {m.lower() for m in CODE_MARKERS}
    for marker in ("```", "def ", "class ", "import ", "traceback", "pytest", ".py", ".sql", "git "):
        assert marker in lowered


def test_priority_vision_beats_everything():
    request = TaskRequest(
        "def f(): pass",
        has_tools=True,
        has_vision=True,
        is_subagent=True,
        context_chars=10_000_000,
    )
    assert classify(request) == "vision"


def test_priority_long_context_beats_subagent_tools_code():
    request = TaskRequest(
        "def f(): pass",
        has_tools=True,
        has_vision=False,
        is_subagent=True,
        context_chars=72_000,  # estimate_tokens == 24000
    )
    assert classify(request) == "long_context"


def test_priority_subagent_beats_tools_and_code():
    request = TaskRequest("def f(): pass", has_tools=True, is_subagent=True)
    assert classify(request) == "subagent"


def test_priority_tools_beats_code():
    request = TaskRequest("def f(): pass", has_tools=True)
    assert classify(request) == "tools"


def test_priority_code_beats_text():
    assert classify(TaskRequest("поправь код")) == "code"


def test_long_context_boundary_uses_estimate_tokens():
    threshold = 100
    # estimate_tokens(chars) == threshold ⇔ chars // 3 == threshold
    chars_equal = threshold * 3
    chars_below = chars_equal - 1
    assert estimate_tokens(chars_equal) == threshold
    assert estimate_tokens(chars_below) == threshold - 1
    assert classify(TaskRequest(""), long_context_tokens=threshold) == "text"
    assert (
        classify(TaskRequest("", context_chars=chars_below), long_context_tokens=threshold)
        == "text"
    )
    assert (
        classify(TaskRequest("", context_chars=chars_equal), long_context_tokens=threshold)
        == "long_context"
    )


def test_long_context_uses_text_length_when_context_chars_missing():
    # 72000 символов → 24000 токенов = порог по умолчанию
    assert classify(TaskRequest("x" * 72000)) == "long_context"
    assert classify(TaskRequest("x" * 71999)) == "text"


def test_classify_is_deterministic():
    request = TaskRequest("напиши функцию на python", has_tools=False)
    results = {classify(request) for _ in range(5)}
    assert results == {"code"}


def test_classifier_has_no_network_imports():
    source = CLASSIFIER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = {"httpx", "requests", "urllib", "socket", "http", "aiohttp"}
    for name in imported:
        root = name.split(".")[0]
        assert root not in forbidden, f"классификатор импортирует сетевой модуль: {name}"
    assert "httpx" not in source.lower()
