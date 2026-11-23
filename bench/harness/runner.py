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
import json
import platform
import subprocess
import time
from pathlib import Path

from . import sandbox
from . import validate as validate_module
from .adapters import create_adapter
from .adapters.base import RunEnv, RunResult
from .config import Config
from .tasks import Task

SCHEMA = "prokop-bench-result/1"
MANIFEST_SCHEMA = "prokop-bench-manifest/1"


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
    def iter_rows(self) -> list[dict]:
        rows: list[dict] = []
        if not self.results_file.is_file():
            return rows
        with open(self.results_file, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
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

        new_rows: list[dict] = []
        for agent_name in agents:
            for task in tasks:
                reps = int(k) if k else self.config.k_for(task.category)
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

        input_hashes = sandbox.hash_tree(work_dir)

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
        prompt = sandbox.substitute_services(task.prompt(), {})

        started = time.monotonic()
        try:
            adapter.prepare(env)
            result = adapter.run(prompt, env, timeout_s)
        except subprocess.TimeoutExpired:
            result = RunResult(exit_code=-1, stderr="timeout", timeout=True)
        except Exception as exc:  # noqa: BLE001 - фиксируем сбой адаптера в записи
            result = RunResult(exit_code=-1, stderr=f"{type(exc).__name__}: {exc}")
        measured_wall = time.monotonic() - started
        wall_s = result.wall_s if result.wall_s else measured_wall

        # Снимок делаем до проверки: дальнейшие изменения агента не влияют.
        sandbox.snapshot(work_dir, snap_dir)
        after_hashes = sandbox.hash_tree(work_dir)
        tampered = sandbox.changed_paths(input_hashes, after_hashes)
        if task.protected:
            for rel_path in task.protected:
                if rel_path in input_hashes and rel_path not in after_hashes:
                    if rel_path not in tampered:
                        tampered.append(rel_path)

        verdict = validate_module.run_validator(task, snap_dir, cwd=rep_dir, timeout_s=120)
        passed = bool(verdict["pass"]) and not result.timeout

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
    ) -> dict:
        usage = result.usage if result and isinstance(result.usage, dict) else None
        tokens_in = usage.get("tokens_in") if usage else None
        tokens_out = usage.get("tokens_out") if usage else None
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
            "reasons": list(reasons or []),
            "tampering": bool(tampering),
            "tampered_files": list(tampered_files or []),
            "wall_s": round(float(wall_s), 3),
            "iterations": result.iterations if result else None,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tool_calls": result.tool_calls if result else None,
            "cost": None,
            "timeout": bool(timeout),
            "exit_code": result.exit_code if result else None,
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
            "k": {
                task.id: int(k_override) if k_override else self.config.k_for(task.category)
                for task in tasks
            },
            "timeouts_s": {agent: self.config.timeout_for(agent) for agent in agents},
            "mixed_engines": False,
        }
        return sandbox.write_json(self.runs_dir / run_id / "manifest.json", data)
