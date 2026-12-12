"""Запуск настоящего `prokop.cli.main.main()` на replay-транспорте.

Подменяется только сетевой слой (`bench.harness.replay.shim`), вызывается
настоящий CLI в изолированном профиле (`PROKOP_HOME`), а рабочая директория
задаётся `PROKOP_WORKSPACE`. Так replay проверяет реальную петлю, но не ходит
в сеть и не требует ключей (см. `design.md`, D1).

Модуль используется двумя способами:

- как функция :func:`run` (для прямого вызова из Python; профиль пишется
  здесь же, окружение и кэши ядра восстанавливаются в `finally`);
- как CLI (изолированный подпроцесс — безопасный режим для гейта):

  - `python -m bench.harness.replay.launch turn <prompt> --json` — окружение
    профиля уже задано адаптером (`PROKOP_HOME`, `PROKOP_PROFILE`,
    `PROKOP_WORKSPACE`, `PROKOP_BENCH_REPLAY`, `BENCH_REPLAY_SCRIPT`,
    `BENCH_REPLAY_JOURNAL`);
  - `python -m bench.harness.replay.launch --script ... --prompt-file ...` —
    legacy-режим для ручной проверки.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from . import shim
from .script import ReplayScript, load_script

#: Переменная окружения с ключом модели для replay (фиктивное значение).
API_KEY_ENV = "PROKOP_BENCH_API_KEY"
DUMMY_API_KEY = "bench-replay"

#: Переменная окружения сценария и журнала для режима `turn` (задаёт адаптер).
REPLAY_SCRIPT_ENV = "BENCH_REPLAY_SCRIPT"
REPLAY_JOURNAL_ENV = "BENCH_REPLAY_JOURNAL"

#: Провайдер по умолчанию (реестр ядра содержит `deepseek`).
DEFAULT_PROVIDER = "deepseek"

_MISSING = object()


@dataclass
class LaunchResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    result: dict[str, Any] | None = None
    replay_journal: str | None = None
    iterations: int | None = None
    tokens_in: int = 0
    tokens_out: int = 0


def repo_src() -> Path:
    """Каталог `src` репозитория (родитель пакета `prokop`)."""
    return Path(__file__).resolve().parents[3] / "src"


def build_argv(prompt: str) -> list[str]:
    """Аргументы CLI: один ход агента с машинным выводом."""
    return ["turn", prompt, "--json"]


def _write_profile(profile_dir: Path, provider: str, model: str) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "model": {
            "provider": provider,
            "model": model,
            "api_key_env": API_KEY_ENV,
        },
        # Сценарии решают задачи через `run_command` из набора `coding`.
        "toolsets": {"enabled": ["coding"]},
    }
    (profile_dir / "config.yaml").write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=True),
        encoding="utf-8",
    )


def _apply_env(overrides: dict[str, str]) -> dict[str, Any]:
    saved: dict[str, Any] = {}
    for key, value in overrides.items():
        saved[key] = os.environ.get(key, _MISSING)
        os.environ[key] = str(value)
    return saved


def _restore_env(saved: dict[str, Any]) -> None:
    for key, value in saved.items():
        if value is _MISSING:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)


def _reset_prokop_caches() -> None:
    """Сбросить кэши путей и политики после смены `PROKOP_HOME`."""
    try:
        from prokop import home as prokop_home

        prokop_home.reset_cache()
    except Exception:  # noqa: BLE001 — сброс кэша не обязателен
        pass
    for module_name, function_name in (
        ("prokop.security.policy", "reset_policy"),
        ("prokop.security.audit", "reset_audit"),
    ):
        try:
            module = __import__(module_name, fromlist=[function_name])
            getattr(module, function_name)()
        except Exception:  # noqa: BLE001 — модуль может быть не загружен
            pass


def _ensure_repo_src() -> None:
    src = str(repo_src())
    if src not in sys.path:
        sys.path.insert(0, src)


def _parse_result(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def run(
    prompt: str,
    *,
    script: ReplayScript | Path | str,
    work_dir: Path | str,
    profile_dir: Path | str,
    run_dir: Path | str,
    extra_env: Mapping[str, str] | None = None,
) -> LaunchResult:
    """Выполнить один ход настоящего CLI в изолированном профиле на replay."""
    work_dir = Path(work_dir)
    profile_dir = Path(profile_dir)
    run_dir = Path(run_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)

    replay_script = script if isinstance(script, ReplayScript) else load_script(script)
    provider = os.environ.get("PROKOP_BENCH_PROVIDER") or DEFAULT_PROVIDER
    model = replay_script.model or "bench-replay"
    _write_profile(profile_dir, provider, model)

    overrides: dict[str, str] = {
        "PROKOP_HOME": str(profile_dir.resolve().parent),
        "PROKOP_PROFILE": profile_dir.name,
        shim.ENV_FLAG: "1",
        "PROKOP_WORKSPACE": str(work_dir.resolve()),
        API_KEY_ENV: DUMMY_API_KEY,
    }
    if extra_env:
        overrides.update({str(key): str(value) for key, value in extra_env.items()})

    saved_env = _apply_env(overrides)
    saved_cwd = Path.cwd()
    _ensure_repo_src()
    _reset_prokop_caches()

    journal = run_dir / shim.JOURNAL_NAME
    if journal.exists():
        journal.unlink()

    out, err = io.StringIO(), io.StringIO()
    shim_obj = None
    try:
        os.chdir(work_dir)
        from prokop.cli.commands import make_context
        from prokop.cli.main import main as cli_main

        context = make_context(stdout=out, stderr=err)
        shim_obj = shim.install(replay_script, run_dir=run_dir)
        shim_obj.assert_factory(context.transport_factory)
        exit_code = int(cli_main(build_argv(prompt), context=context) or 0)
    finally:
        if shim_obj is not None:
            shim_obj.uninstall()
        os.chdir(saved_cwd)
        _restore_env(saved_env)
        _reset_prokop_caches()

    stdout = out.getvalue()
    stderr = err.getvalue()
    data = _parse_result(stdout)
    usage = (data or {}).get("usage") if isinstance(data, dict) else None
    iterations = usage.get("iterations") if isinstance(usage, dict) else None
    tokens_in = int((usage or {}).get("tokens_in", 0) or 0) if isinstance(usage, dict) else 0
    tokens_out = int((usage or {}).get("tokens_out", 0) or 0) if isinstance(usage, dict) else 0

    return LaunchResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        result=data,
        replay_journal=str(journal) if journal.exists() else None,
        iterations=iterations,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )


def _last_json_line(text: str) -> dict[str, Any] | None:
    """Последний JSON-объект вывода (компактный или многострочный)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    lines = text.splitlines()
    for start in range(len(lines) - 1, -1, -1):
        candidate = "\n".join(lines[start:]).strip()
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


def run_turn_from_env(prompt: str) -> int:
    """Режим `turn`: окружение профиля задаёт адаптер, здесь — только исполнение.

    Печатает в stdout последнюю JSON-строку результата хода (её разбирает
    адаптер), сообщения ядра уходят в stderr. Возвращает код возврата CLI.
    """
    script_path = os.environ.get(REPLAY_SCRIPT_ENV)
    if not script_path:
        print(
            json.dumps(
                {"error": f"не задан {REPLAY_SCRIPT_ENV}", "usage": {}},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    try:
        script = load_script(script_path)
    except Exception as exc:  # noqa: BLE001 — сценарий не прочитан
        print(
            json.dumps(
                {"error": f"{type(exc).__name__}: {exc}", "usage": {}},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    journal = os.environ.get(REPLAY_JOURNAL_ENV)
    work_dir = os.environ.get("PROKOP_WORKSPACE")
    out, err = io.StringIO(), io.StringIO()
    saved_cwd = Path.cwd()
    shim_obj = None
    try:
        if work_dir:
            os.chdir(work_dir)
        _ensure_repo_src()
        from prokop.cli.commands import make_context
        from prokop.cli.main import main as cli_main

        context = make_context(stdout=out, stderr=err)
        shim_obj = shim.install(script, journal_path=journal)
        shim_obj.assert_factory(context.transport_factory)
        exit_code = int(cli_main(build_argv(prompt), context=context) or 0)
    finally:
        if shim_obj is not None:
            shim_obj.uninstall()
        os.chdir(saved_cwd)

    text = out.getvalue()
    data = _last_json_line(text)
    print(
        json.dumps(data if data is not None else {"usage": {}}, ensure_ascii=False),
        flush=True,
    )
    stderr = err.getvalue()
    if stderr:
        print(stderr, file=sys.stderr, end="" if stderr.endswith("\n") else "\n")
    return exit_code


def _build_turn_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench.harness.replay.launch turn",
        description="Один ход prokop на replay (профиль и сценарий — из окружения).",
    )
    parser.add_argument("prompt", help="текст поручения")
    parser.add_argument("--json", action="store_true", help="машинный вывод (всегда)")
    return parser


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench.harness.replay.launch",
        description="Один ход настоящего prokop на replay-транспорте (изолированно).",
    )
    parser.add_argument("--script", required=True, help="путь к replay.json")
    parser.add_argument("--prompt-file", required=True, help="файл с текстом поручения")
    parser.add_argument("--work-dir", required=True, help="рабочая директория агента")
    parser.add_argument("--profile-dir", required=True, help="чистый профиль агента")
    parser.add_argument("--run-dir", required=True, help="каталог прогона (журнал replay)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = list(argv) if argv is not None else sys.argv[1:]
    if args and args[0] == "turn":
        turn_args = _build_turn_parser().parse_args(args[1:])
        return run_turn_from_env(turn_args.prompt)

    parsed = _build_parser().parse_args(args)
    prompt = Path(parsed.prompt_file).read_text(encoding="utf-8")
    try:
        result = run(
            prompt,
            script=parsed.script,
            work_dir=parsed.work_dir,
            profile_dir=parsed.profile_dir,
            run_dir=parsed.run_dir,
        )
    except Exception as exc:  # noqa: BLE001 — авария запуска видна вызывающему
        payload = {
            "exit_code": 2,
            "error": f"{type(exc).__name__}: {exc}",
            "replay_journal": None,
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 2

    payload = {
        "exit_code": result.exit_code,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "result": result.result,
        "replay_journal": result.replay_journal,
        "iterations": result.iterations,
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if result.exit_code == 0 else result.exit_code


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "API_KEY_ENV",
    "DUMMY_API_KEY",
    "DEFAULT_PROVIDER",
    "LaunchResult",
    "repo_src",
    "build_argv",
    "run",
    "main",
]
