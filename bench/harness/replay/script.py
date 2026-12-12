"""Контракт replay-сценария `bench/tasks/<id>/replay.json`.

Детерминированные ответы модели без сети и секретов (см.
`openspec/changes/prokop-bench-gate/design.md`, D1). Сценарий — список
`responses`; каждая запись содержит либо `tool_calls`, либо `content`.
Подстановки: `{python}` → путь интерпретатора, `{{ENV:NAME}}` → значение
переменной окружения ребёнка. Исчерпание не бросает исключение, а возвращает
маркер `[REPLAY_EXHAUSTED]`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

SCHEMA = "prokop-bench-replay/1"
MODEL_DEFAULT = "bench-replay"
EXHAUSTED = "[REPLAY_EXHAUSTED]"
PYTHON_TOKEN = "{python}"
REPLAY_FILENAME = "replay.json"

#: `{{ENV:NAME}}` — имя переменной окружения.
_ENV_PATTERN = re.compile(r"\{\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}\}")


class ReplayError(ValueError):
    """Некорректный replay-сценарий. Текст называет поле и причину."""


def _validate_usage(raw: Any) -> dict[str, int]:
    if raw is None:
        return {"tokens_in": 0, "tokens_out": 0}
    if not isinstance(raw, dict):
        raise ReplayError("usage: ожидался словарь")
    usage: dict[str, int] = {}
    for key in ("tokens_in", "tokens_out"):
        value = raw.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ReplayError(f"usage.{key}: ожидалось целое число >= 0, получено {value!r}")
        usage[key] = value
    return usage


def _validate_tool_calls(raw: Any, index: int) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ReplayError(f"responses[{index}].tool_calls: ожидался непустой список")
    calls: list[dict[str, Any]] = []
    for position, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ReplayError(
                f"responses[{index}].tool_calls[{position}]: ожидался словарь"
            )
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ReplayError(
                f"responses[{index}].tool_calls[{position}].name: ожидалось имя инструмента"
            )
        arguments = item.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ReplayError(
                f"responses[{index}].tool_calls[{position}].arguments: ожидался словарь"
            )
        call_id = item.get("id") or f"c{position + 1}"
        calls.append({"id": str(call_id), "name": name, "arguments": arguments})
    return calls


def _validate_response(entry: Any, index: int) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ReplayError(f"responses[{index}]: ожидался словарь")
    has_tools = entry.get("tool_calls") is not None
    has_content = "content" in entry
    if not has_tools and not has_content:
        raise ReplayError(
            f"responses[{index}]: нужен ключ tool_calls или content"
        )

    response: dict[str, Any] = {}
    if has_tools:
        response["tool_calls"] = _validate_tool_calls(entry.get("tool_calls"), index)
    if has_content:
        content = entry.get("content")
        if content is not None and not isinstance(content, str):
            raise ReplayError(f"responses[{index}].content: ожидалась строка")
        response["content"] = content
    if entry.get("reasoning") is not None:
        response["reasoning"] = str(entry.get("reasoning"))
    return response


@dataclass
class ReplayScript:
    """Валидированный replay-сценарий."""

    model: str
    responses: list[dict[str, Any]]
    usage: dict[str, int] = field(default_factory=lambda: {"tokens_in": 0, "tokens_out": 0})
    path: Path | None = None

    @classmethod
    def from_dict(cls, data: Any, path: Path | None = None) -> "ReplayScript":
        if not isinstance(data, dict):
            raise ReplayError("replay.json: ожидался JSON-объект")
        schema = str(data.get("schema", ""))
        if schema != SCHEMA:
            raise ReplayError(
                f"schema: ожидалось {SCHEMA!r}, получено {schema!r}"
            )
        raw_responses = data.get("responses")
        if not isinstance(raw_responses, list) or not raw_responses:
            raise ReplayError("responses: ожидался непустой список")
        responses = [
            _validate_response(entry, index)
            for index, entry in enumerate(raw_responses)
        ]
        model = str(data.get("model") or MODEL_DEFAULT)
        usage = _validate_usage(data.get("usage"))
        return cls(model=model, responses=responses, usage=usage, path=path)

    @property
    def exhausted_marker(self) -> dict[str, str]:
        return {"content": EXHAUSTED}

    def response(self, index: int) -> dict[str, Any]:
        """Ответ по номеру вызова; исчерпание — маркер, не исключение."""
        if 0 <= index < len(self.responses):
            # Копия: подстановка не должна мутировать исходный сценарий.
            return json.loads(json.dumps(self.responses[index]))
        return dict(self.exhausted_marker)

    def substitute(self, value: Any, environ: Mapping[str, str] | None = None) -> Any:
        """Рекурсивно подставить `{python}` и `{{ENV:NAME}}` в строки."""
        env = os.environ if environ is None else environ

        def repl_env(match: re.Match[str]) -> str:
            return str(env.get(match.group(1), ""))

        if isinstance(value, str):
            text = _ENV_PATTERN.sub(repl_env, value)
            return text.replace(PYTHON_TOKEN, sys.executable)
        if isinstance(value, list):
            return [self.substitute(item, env) for item in value]
        if isinstance(value, dict):
            return {key: self.substitute(item, env) for key, item in value.items()}
        return value

    def prepared_response(
        self, index: int, environ: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        """Ответ по номеру вызова с подстановками."""
        return self.substitute(self.response(index), environ)

    def to_model_response(self, entry: dict[str, Any]):
        """Собрать `ModelResponse` из записи сценария.

        Импорт `prokop` ленивый: модуль replay используется и без загруженного
        ядра (например, в юнит-тестах контракта).
        """
        from prokop.transport.base import ModelResponse

        tool_calls = [
            {
                "id": str(call.get("id") or f"c{position + 1}"),
                "name": str(call.get("name")),
                "arguments": call.get("arguments") or {},
            }
            for position, call in enumerate(entry.get("tool_calls") or [])
        ]
        usage = self.usage or {}
        return ModelResponse(
            content=entry.get("content"),
            tool_calls=tool_calls,
            reasoning=entry.get("reasoning"),
            finish_reason="tool_calls" if tool_calls else "stop",
            tokens_in=int(usage.get("tokens_in", 0)),
            tokens_out=int(usage.get("tokens_out", 0)),
        )


def load_script(path: Path | str) -> ReplayScript:
    """Загрузить сценарий из файла."""
    path = Path(path)
    if not path.is_file():
        raise ReplayError(f"replay.json не найден: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"{path}: не читается ({exc})") from exc
    return ReplayScript.from_dict(data, path=path)


def script_path(task_dir: Path | str) -> Path:
    """Путь к сценарию задачи."""
    return Path(task_dir) / REPLAY_FILENAME


__all__ = [
    "SCHEMA",
    "MODEL_DEFAULT",
    "EXHAUSTED",
    "PYTHON_TOKEN",
    "REPLAY_FILENAME",
    "ReplayError",
    "ReplayScript",
    "load_script",
    "script_path",
]
