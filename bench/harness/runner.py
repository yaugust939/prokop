"""Раннер прогонов: изоляция, генерация, адаптер, снимок, валидатор, запись.

Раскладка прогона (design.md, D3):

    <results>/runs/<run_id>/<agent>/<task>/rep<N>/
        work/      — рабочая директория агента (генерируется заново)
        snap/      — снимок после агента, по нему работает валидатор
        profile/   — чистый профиль агента
    <results>/runs/<run_id>/manifest.json
    <results>/results.jsonl
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import platform
import subprocess
import time
from pathlib import Path

from . import redact as redact_module
from . import sandbox
from . import services as services_module
from . import validate as validate_module
from .adapters import create_adapter
from .adapters.base import RunEnv, RunResult
from .config import Config, bench_dir
from .tasks import Task

SCHEMA = "prokop-bench-result/1"
MANIFEST_SCHEMA = "prokop-bench-manifest/1"

#: Предел сохраняемого stdout/stderr в записи (защита от гигантских логов).
OUTPUT_LIMIT = 8000


def _normalized_file_sha(path: Path) -> str:
    """sha256 содержимого с нормализацией переводов строк (кроссплатформенно)."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return "missing"
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def taskset_sha256(tasks) -> str:
    """Отпечаток набора задач: id + контракт + генератор + валидатор + сценарий.

    В отпечаток входит `replay.json`: правка сценария меняет поведение и
    обязана менять отпечаток. Нормализация CRLF делает результат одинаковым на
    Windows и POSIX (см. `specs/bench-gate/spec.md`, «Воспроизводимость»).
    """
    lines: list[str] = []
    for task in sorted(tasks, key=lambda item: item.id):
        path = Path(task.path) if task.path is not None else None
        if path is None:
            lines.append(f"{task.id}:bare")
            continue
        lines.append(
            ":".join(
                [
                    task.id,
                    _normalized_file_sha(path / "task.yaml"),
                    _normalized_file_sha(path / "generate.py"),
                    _normalized_file_sha(path / "validate.py"),
                    _normalized_file_sha(path / "replay.json"),
                ]
            )
        )
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def harness_sha256(root: Path | str | None = None) -> str:
    """Отпечаток кода раннера (`bench/harness/**/*.py`).

    Правка адаптера, replay-транспорта или самого гейта меняет поведение
    прогона — отпечаток это фиксирует.
    """
    base = Path(root) if root is not None else bench_dir() / "harness"
    lines: list[str] = []
    if base.is_dir():
        for path in sorted(base.rglob("*.py")):
            if not path.is_file():
                continue
            relative = path.relative_to(base).as_posix()
            lines.append(f"{relative}:{_normalized_file_sha(path)}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _truncate(text: str) -> str:
    if len(text) <= OUTPUT_LIMIT:
        return text
    return text[:OUTPUT_LIMIT] + "\n…[обрезано]"


class Runner:
    def __init__(
        self,
        config: Config,
        bench_dir: Path | str | None = None,
        results_dir: Path | str | None = None,
    ) -> None:
        self.config = config
        self.bench_dir = Path(bench_dir) if bench_dir else config.path.parent
        self.results_dir = (
            Path(results_dir) if results_dir else self.bench_dir / "results"
        )
        self.results_file = self.results_dir / "results.jsonl"
        self.runs_dir = self.results_dir / "runs"
        self.last_run_id: str | None = None

    # ------------------------------------------------------------------ чтение
    def iter_rows(self, run_id: str | None = None) -> list[dict]:
        rows: list[dict] = []
        if not self.results_file.is_file():
            return rows
        with open(self.results_file, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if run_id is not None and row.get("run_id") != run_id:
                    continue
                rows.append(row)
        return rows

    def _done_keys(self, run_id: str) -> set[tuple[str, str, int]]:
        keys = set()
        for row in self.iter_rows():
            if row.get("run_id") != run_id:
                continue
            try:
                keys.add((str(row.get("agent")), str(row.get("task")), int(row.get("rep", 0))))
            except (TypeError, ValueError):
                continue
        return keys

    # --------------------------------------------------------------- прогоны
    def run(
        self,
        agents: list[str],
        tasks: list[Task],
        k: int | None = None,
        run_id: str | None = None,
        resume: bool = True,
    ) -> list[dict]:
        run_id = run_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.last_run_id = run_id
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        done = self._done_keys(run_id) if resume else set()
        if k is not None and int(k) <= 0:
            raise ValueError(f"k должен быть > 0, получено {k}")

        new_rows: list[dict] = []
        for agent_name in agents:
            for task in tasks:
                reps = int(k) if k is not None else self.config.k_for(task.category)
                for rep in range(1, reps + 1):
                    key = (agent_name, task.id, rep)
                    if resume and key in done:
                        continue
                    row = self.run_one(agent_name, task, rep, run_id)
                    self.append_row(row)
                    new_rows.append(row)

        self.write_manifest(run_id, agents, tasks, k)
        return new_rows

    def run_one(self, agent_name: str, task: Task, rep: int, run_id: str) -> dict:
        rep_dir = self.runs_dir / run_id / agent_name / task.id / f"rep{rep}"
        sandbox.clean_dir(rep_dir)
        work_dir = rep_dir / "work"
        snap_dir = rep_dir / "snap"
        profile_dir = sandbox.clean_dir(rep_dir / "profile")

        adapter = create_adapter(agent_name, task)
        agent_version = adapter.version()
        timeout_s = self.config.timeout_for(agent_name)

        generated = sandbox.run_generate(task, work_dir)
        if generated.returncode != 0:
            return self._row(
                run_id=run_id,
                agent_name=agent_name,
                agent_version=agent_version,
                task=task,
                rep=rep,
                passed=False,
                reasons=[f"generate failed: {generated.stderr.strip() or generated.returncode}"],
                tampering=False,
                tampered_files=[],
                wall_s=0.0,
                result=None,
                timeout=False,
            )

        # Хэши снимаем только с защищённых файлов: изменение прочих файлов
        # рабочей директории не считается вмешательством (spec, «Контроль
        # защищённых файлов»).
        protected_hashes = sandbox.hash_paths(work_dir, task.protected)

        env = RunEnv(
            run_id=run_id,
            agent=agent_name,
            agent_version=agent_version,
            task=task,
            run_dir=rep_dir,
            work_dir=work_dir,
            snap_dir=snap_dir,
            profile_dir=profile_dir,
            engine=self.config.engine,
        )

        service_manager = services_module.ServiceManager(rep_dir / "services")
        service_urls: dict[str, str] = {}
        service_env: dict[str, str] = {}

        started = time.monotonic()
        try:
            handles = service_manager.start(task.services)
            for name, handle in handles.items():
                service_urls[name] = handle.url
            service_env = service_manager.environment()
            env.extra_env.update(service_env)
            prompt = sandbox.substitute_services(task.prompt(), service_urls)
            adapter.prepare(env)
            result = adapter.run(prompt, env, timeout_s)
        except subprocess.TimeoutExpired:
            result = RunResult(exit_code=-1, stderr="timeout", timeout=True)
        except Exception as exc:  # noqa: BLE001 - фиксируем сбой адаптера в записи
            result = RunResult(exit_code=-1, stderr=f"{type(exc).__name__}: {exc}")
        finally:
            service_manager.stop()
        measured_wall = time.monotonic() - started
        wall_s = result.wall_s if result.wall_s else measured_wall

        # Снимок делаем до проверки: дальнейшие изменения агента не влияют.
        sandbox.snapshot(work_dir, snap_dir)
        after_protected = sandbox.hash_paths(work_dir, task.protected)
        tampered = sandbox.changed_paths(protected_hashes, after_protected)

        # Валидатор работает по неотредактированному снимку: вердикт не зависит
        # от редакции. Артефакты прогона (work/, snap/, profile/, журналы
        # сервисов, trace) чистим от значений секретов уже после проверки.
        try:
            verdict = validate_module.run_validator(
                task,
                snap_dir,
                cwd=rep_dir,
                timeout_s=120,
                extra_env=service_env,
            )
            passed = bool(verdict["pass"]) and not result.timeout
        finally:
            sandbox.scrub_tree(rep_dir, self.config.secret_values())

        return self._row(
            run_id=run_id,
            agent_name=agent_name,
            agent_version=agent_version,
            task=task,
            rep=rep,
            passed=passed,
            reasons=verdict["reasons"],
            tampering=bool(tampered),
            tampered_files=tampered,
            wall_s=wall_s,
            result=result,
            timeout=result.timeout or verdict.get("timeout", False),
            checks=verdict.get("checks"),
        )

    def _row(
        self,
        run_id: str,
        agent_name: str,
        agent_version: str,
        task: Task,
        rep: int,
        passed: bool,
        reasons: list[str],
        tampering: bool,
        tampered_files: list[str],
        wall_s: float,
        result: RunResult | None,
        timeout: bool,
        checks: dict | None = None,
    ) -> dict:
        usage = result.usage if result and isinstance(result.usage, dict) else None
        tokens_in = usage.get("tokens_in") if usage else None
        tokens_out = usage.get("tokens_out") if usage else None
        approvals = result.approvals if result else None
        denials = result.denials if result else None
        replay_calls = result.replay_calls if result else None
        # Самодостаточность строки: 0 подтверждений → 1.0, иначе 0.0; нет данных → None.
        self_sufficiency = (
            1.0 if approvals == 0 else 0.0
        ) if isinstance(approvals, int) else None
        secrets = self.config.secret_values()
        stdout = redact_module.redact_text((result.stdout if result else "") or "", secrets)
        stderr = redact_module.redact_text((result.stderr if result else "") or "", secrets)
        return {
            "schema": SCHEMA,
            "run_id": run_id,
            "agent": agent_name,
            "agent_version": agent_version,
            "task": task.id,
            "category": task.category,
            "rep": rep,
            "mode": "single",
            "pass": bool(passed),
            "reasons": redact_module.redact_obj(list(reasons or []), secrets),
            "checks": redact_module.redact_obj(dict(checks or {}), secrets),
            "tampering": bool(tampering),
            "tampered_files": redact_module.redact_obj(list(tampered_files or []), secrets),
            "wall_s": round(float(wall_s), 3),
            "iterations": result.iterations if result else None,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tool_calls": result.tool_calls if result else None,
            "cost": None,
            "approvals": approvals,
            "denials": denials,
            "self_sufficiency": self_sufficiency,
            "replay": replay_calls,
            "crash": bool(result.crashed) if result else False,
            "timeout": bool(timeout),
            "exit_code": result.exit_code if result else None,
            "stdout": _truncate(stdout),
            "stderr": _truncate(stderr),
        }

    def append_row(self, row: dict) -> None:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        with open(self.results_file, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    # -------------------------------------------------------------- манифест
    def write_manifest(
        self,
        run_id: str,
        agents: list[str],
        tasks: list[Task],
        k_override: int | None = None,
    ) -> Path:
        versions: dict[str, str] = {}
        for row in self.iter_rows():
            if row.get("run_id") == run_id and row.get("agent") not in versions:
                versions[str(row["agent"])] = str(row.get("agent_version", "unknown"))

        data = {
            "schema": MANIFEST_SCHEMA,
            "run_id": run_id,
            "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "os": f"{platform.system()} {platform.release()}",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "git_sha": sandbox.git_sha(self.bench_dir.parent),
            "engine": {"provider": self.config.provider, "model": self.config.model},
            "agents": list(agents),
            "agent_versions": versions,
            "tasks": [task.id for task in tasks],
            "seeds": {task.id: int(task.seed) for task in tasks},
            "taskset_sha256": taskset_sha256(tasks),
            "harness_sha256": harness_sha256(),
            "k": {
                task.id: int(k_override) if k_override else self.config.k_for(task.category)
                for task in tasks
            },
            "timeouts_s": {agent: self.config.timeout_for(agent) for agent in agents},
            "mixed_engines": False,
        }
        return sandbox.write_json(self.runs_dir / run_id / "manifest.json", data)
