"""Тесты сбора результата: разбор NDJSON-фикстуры и retry ``--fork``.

Фикстура ``fixtures/opencode_run_1.19.6.ndjson`` — **синтетическая** копия
потока ``opencode run --format json``: BOM от обёртки консоли, мусорные
строки прокси, ``message.updated`` с текстом и инструментами, финальное
``result``. Платного прогона и обращений к сети здесь нет: поток
разбирается напрямую через ``collect.parse_stream``.

Регресс W9-01: ``--fork`` передаётся только вместе с ``--session``
(сессия первой попытки) или ``--continue``; без сессии повтор идёт без
``--fork``. Отсутствие бинаря — ``OrchestratorError`` без значений env.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prokop.orchestrator import collect as collect_mod
from prokop.orchestrator.collect import (
    NO_BINARY_MESSAGE,
    OrchestratorError,
    SessionResult,
    parse_stream,
    retry_config,
    run_with_retry,
)
from prokop.orchestrator.spawn import SpawnConfig, build_command

#: Синтетический NDJSON-поток (BOM + мусор + события + ``result``).
FIXTURE = Path(__file__).parent / "fixtures" / "opencode_run_1.19.6.ndjson"

#: Сколько валидных JSON-событий в фикстуре (остальные строки — шум).
FIXTURE_EVENTS = 6

SYNTHETIC_SESSION = "ses_synthetic_0001"


def _fixture_lines() -> list[str]:
    return FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)


def _cfg(**over) -> SpawnConfig:
    data = {"prompt": "синтетика", "project": "synthetic-proj"}
    data.update(over)
    return SpawnConfig(**data)


# --- разбор фикстуры -------------------------------------------------------


def test_fixture_exists_and_starts_with_bom() -> None:
    assert FIXTURE.is_file(), f"нет фикстуры: {FIXTURE}"
    assert FIXTURE.read_bytes().startswith(b"\xef\xbb\xbf"), "ожидался BOM в начале"


def test_fixture_result_fields_are_parsed() -> None:
    result = parse_stream(_fixture_lines())
    assert result.ok is True
    assert result.session_id == SYNTHETIC_SESSION
    assert result.cost == pytest.approx(0.0123)
    assert result.tokens_input == 1200
    assert result.tokens_output == 340
    assert result.duration_ms == 45123
    assert result.result == "Готово: правка внесена, тесты зелёные."
    assert result.timed_out is False


def test_fixture_bom_and_noise_are_ignored() -> None:
    result = parse_stream(_fixture_lines())
    # Мусор (текст прокси, обрезанный JSON, пустая строка, хвост) не
    # становится событием и не роняет разбор.
    assert len(result.events) == FIXTURE_EVENTS
    assert all(isinstance(e, dict) and "type" in e for e in result.events)


def test_fixture_last_text_is_last_message_updated() -> None:
    result = parse_stream(_fixture_lines())
    assert result.last_text == "Шаг 2: правлю collect.py, повтор без сессии не форкаем"


def test_fixture_has_no_secrets_or_personal_paths() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    for marker in ("sk-", "C:\\Users\\", "/home/"):
        assert marker not in text, f"фикстура содержит {marker!r}"


def test_parse_stream_empty_is_not_ok() -> None:
    result = parse_stream([])
    assert result.events == []
    assert result.result is None
    assert result.ok is False


# --- retry: --fork только с сессией или --continue -------------------------


def test_retry_config_forks_with_first_attempt_session() -> None:
    cfg = _cfg()
    retried = retry_config(cfg, SYNTHETIC_SESSION)
    assert retried.fork is True
    assert retried.session_id == SYNTHETIC_SESSION
    cmd = build_command(retried, "opencode")
    assert "--fork" in cmd and "--session" in cmd
    assert cmd[cmd.index("--session") + 1] == SYNTHETIC_SESSION


def test_retry_config_does_not_fork_without_session() -> None:
    retried = retry_config(_cfg(), None)
    assert retried.fork is False
    assert "--fork" not in build_command(retried, "opencode")


def test_retry_config_forks_with_continue() -> None:
    retried = retry_config(_cfg(continue_session=True), None)
    assert retried.fork is True
    assert "--continue" in build_command(retried, "opencode")


def test_retry_config_keeps_declared_session() -> None:
    retried = retry_config(_cfg(session_id="ses_declared"), None)
    assert retried.fork is True
    assert retried.session_id == "ses_declared"


def test_continue_with_session_and_fork_command_layout() -> None:
    """``--continue`` + ``--session`` + ``--fork``: что именно уходит в CLI."""
    cfg = _cfg(session_id="ses_declared", continue_session=True)
    cmd = build_command(retry_config(cfg, "ses_declared"), "opencode")

    assert cmd[:3] == ["opencode", "run", "синтетика"]
    assert "--session" in cmd and cmd[cmd.index("--session") + 1] == "ses_declared"
    assert "--continue" in cmd
    assert "--fork" in cmd
    # Порядок как в build_command: --session, затем --continue, затем --fork.
    assert cmd.index("--session") < cmd.index("--continue") < cmd.index("--fork")


def test_run_with_retry_keeps_continue_and_adds_fork(monkeypatch) -> None:
    seen: list[SpawnConfig] = []

    def fake(cfg: SpawnConfig) -> SessionResult:
        seen.append(cfg)
        if len(seen) == 1:
            return SessionResult(timed_out=True)  # сессии сервер не вернул
        return SessionResult(result="готово", session_id="ses_1")

    monkeypatch.setattr(collect_mod, "collect_once", fake)
    result = run_with_retry(_cfg(continue_session=True))

    assert result.result == "готово"
    assert seen[0].continue_session is True and seen[0].fork is False
    # --continue даёт право на --fork даже когда session_id не пришёл.
    assert seen[1].continue_session is True and seen[1].fork is True
    cmd = build_command(seen[1], "opencode")
    assert "--continue" in cmd and "--fork" in cmd


def test_run_with_retry_forks_with_session_from_first_attempt(monkeypatch) -> None:
    seen: list[SpawnConfig] = []

    def fake(cfg: SpawnConfig) -> SessionResult:
        seen.append(cfg)
        if len(seen) == 1:
            return SessionResult(session_id=SYNTHETIC_SESSION, timed_out=True)
        return SessionResult(session_id=SYNTHETIC_SESSION, result="после форка")

    monkeypatch.setattr(collect_mod, "collect_once", fake)
    result = run_with_retry(_cfg())

    assert result.result == "после форка"
    assert len(seen) == 2
    assert seen[0].fork is False and seen[0].session_id is None
    assert seen[1].fork is True
    assert seen[1].session_id == SYNTHETIC_SESSION


def test_run_with_retry_retries_without_fork_when_no_session(monkeypatch) -> None:
    seen: list[SpawnConfig] = []

    def fake(cfg: SpawnConfig) -> SessionResult:
        seen.append(cfg)
        if len(seen) == 1:
            return SessionResult(timed_out=True)  # сессии нет
        return SessionResult(result="второй заход")

    monkeypatch.setattr(collect_mod, "collect_once", fake)
    result = run_with_retry(_cfg(continue_session=False))

    assert result.result == "второй заход"
    assert [c.fork for c in seen] == [False, False]
    assert seen[1].session_id is None


def test_run_with_retry_does_not_retry_on_success(monkeypatch) -> None:
    seen: list[SpawnConfig] = []

    def fake(cfg: SpawnConfig) -> SessionResult:
        seen.append(cfg)
        return SessionResult(result="сразу ок", session_id=SYNTHETIC_SESSION)

    monkeypatch.setattr(collect_mod, "collect_once", fake)
    assert run_with_retry(_cfg()).result == "сразу ок"
    assert len(seen) == 1


def test_run_with_retry_single_attempt_does_not_fork(monkeypatch) -> None:
    seen: list[SpawnConfig] = []

    def fake(cfg: SpawnConfig) -> SessionResult:
        seen.append(cfg)
        return SessionResult(session_id=SYNTHETIC_SESSION, timed_out=True)

    monkeypatch.setattr(collect_mod, "collect_once", fake)
    result = run_with_retry(_cfg(), max_attempts=1)

    assert result.timed_out is True
    assert len(seen) == 1


# --- отсутствие бинаря: OrchestratorError без утечки env --------------------


def test_missing_binary_raises_orchestrator_error_without_env_leak(
    tmp_path: Path, monkeypatch
) -> None:
    secret_dir = tmp_path / "secret-abc123"
    monkeypatch.setenv("OPENCODE_BIN", str(secret_dir / "opencode"))

    with pytest.raises(OrchestratorError) as excinfo:
        run_with_retry(_cfg())

    message = str(excinfo.value)
    assert message == NO_BINARY_MESSAGE
    assert "secret-abc123" not in message
    assert str(tmp_path) not in message
    # Причина не прицеплена: путь из окружения не виден и через traceback.
    assert excinfo.value.__cause__ is None


def test_parse_stream_ignores_non_string_lines() -> None:
    result = parse_stream([None, 42, json.dumps({"type": "result", "result": "x"})])
    assert result.result == "x"
