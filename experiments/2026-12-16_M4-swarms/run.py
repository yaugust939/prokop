#!/usr/bin/env python3
"""M4, волна 3 · T7 — харнесс прогона двух графов-роёв на живом runtime.

Что делает один прогон (``--graph sweep-domains`` или ``--graph legal-deadlines``):

1. **отпечаток «до»** — sha256 файлов чужих контуров (``SERV_URIST\\01_Картотека\\DL``,
   ``SERV_WEB\\00_Реестры``) через ``scripts/fingerprint.py``;
2. **данные** — ``probe.json`` / ``deadlines.json``: если файла нет или задан
   ``--rebuild``, запускаются скрипты волны 1 (проба хостов, сбор сроков);
3. **профиль** — ``work/<граф>/config.yaml`` с жёсткими рамками (инструменты ``core``,
   команды запрещены, делегирование включено, бюджеты детей и дерева);
4. **граф** — ``GraphRunner`` вызывается напрямую (не через ``commands.graph_run``):
   только так виден ``runtime.snapshot()`` — токены, стоимость, ``spawned``, глубина.
   Рядом крутится сэмплер ``runtime.engine.list()`` каждые 0.25 с — он даёт
   ``peak_children``: пик одновременно живых детей;
5. **отпечаток «после»** — сравнение с «до»; ``fingerprint_changed`` = 0 значит,
   что чужой контур не тронут;
6. **артефакты** — строка в ``results.jsonl``, ``report.md`` (корень эксперимента и
   копия в ``work/<граф>/``), ``evidence.json`` и маркер ``evidence.ok``;
7. **exit code** — как у графа: 0 ``done``, 3 ``paused`` (гейт ждёт человека), 1 сбой.

Режимы:

* ``--validate-only`` — собрать и проверить граф, не запуская модель (exit 0/1).
* ``--write`` (только ``legal-deadlines``) — вариант с гейтом записи: прогон
  доходит до ``approve_write`` и возвращает 3, ``gate_id`` попадает в ``results.jsonl``.
* ``--resume RUN_ID`` — продолжить приостановленный прогон. Гейт должен быть
  подтверждён человеком (``prokop gates answer <gate_id>`` либо ``--approve-gate``
  в приёмке — это подпись «да» от человека, а не запись в картотеку).

Честные границы: граф ничего не пишет в ``SERV_*``; шаг ``write_request`` только
формирует payload, а запись в картотеку — отдельный change. Харнесс ничего не
правит в ``src/prokop``: он оборачивает runtime адаптером (см. ``IdRoutingRuntime``).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

EXPERIMENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXPERIMENT_DIR.parents[1]
SRC_DIR = REPO_ROOT / "src"
GRAPHS_DIR = EXPERIMENT_DIR / "graphs"
DATA_DIR = EXPERIMENT_DIR / "data"
WORK_DIR = EXPERIMENT_DIR / "work"
LOGS_DIR = EXPERIMENT_DIR / "logs"
SCRIPTS_DIR = EXPERIMENT_DIR / "scripts"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

GRAPH_FILES = {
    "sweep-domains": GRAPHS_DIR / "sweep-domains.py",
    "legal-deadlines": GRAPHS_DIR / "legal-deadlines.py",
}

#: Модель и тарифы (USD за 1M токенов, deepseek-chat, без кэша) — как в B2/B3.
PROVIDER = "deepseek"
MODEL = "deepseek-chat"
PRICE_IN_PER_M = 0.28
PRICE_OUT_PER_M = 0.42

#: Период сэмплера живых детей.
SAMPLE_EVERY = 0.25
#: Живой источник сроков (только чтение).
LIVE_DEADLINES = Path(r"D:\YandexDisk\SERV_URIST\01_Картотека\DL")
#: Сколько ближайших сроков попадает в отчёт и дайджест.
NEAR_LIMIT = 30

#: Профиль прогона: рамки, за которыми эксперимент не выходит.
PROFILE_TEXT = """\
# M4, волна 3: профиль прогона графа-роя (написан run.py, руками не правится)
model:
  provider: deepseek
  model: deepseek-chat

# Детям хватает ядра: файлы и команды им не нужны — они отвечают по досье.
toolsets:
  enabled: [core]

subagents:
  enabled: true
  max_depth: 2
  max_children: 3
  child_iteration_budget: 3
  child_wall_seconds: 60
  tree_wall_seconds: 600
  tree_cost_budget: 0.05
  delivery_max_turns: 4

# Ни одна команда не исполняется: прогон судебный, а не «почини заодно».
security:
  commands:
    deny: ["*"]

learning:
  enabled: false

memory:
  provider: builtin
"""


# ---------------------------------------------------------------- вывод и утилиты


def log(message: str) -> None:
    """Строка прогона в stdout (без буферизации: харнесс смотрят вживую)."""
    print(message, flush=True)


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def run_script(args: list[str]) -> None:
    """Запустить скрипт волны 1 отдельным процессом (чистая изоляция)."""
    cmd = [sys.executable, str(SCRIPTS_DIR / args[0]), *args[1:]]
    log("  $ " + " ".join(cmd[1:]))
    completed = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", check=False
    )
    if completed.returncode != 0:
        raise SystemExit(
            f"скрипт {args[0]} упал ({completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    for line in (completed.stdout or "").strip().splitlines():
        log("  | " + line)


def write_profile(home: Path) -> Path:
    """Профиль прогона в домашнем каталоге графа."""
    return write_text(home / "config.yaml", PROFILE_TEXT)


def ensure_data(graph: str, *, rebuild: bool, as_of: str) -> dict[str, Path]:
    """Подготовить вход графа: probe.json или deadlines.json (пересобрать при --rebuild)."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    if graph == "sweep-domains":
        target = WORK_DIR / "probe.json"
        if rebuild or not target.exists():
            log("[data] проба хостов (read-only сеть)")
            run_script(
                [
                    "probe_domains.py",
                    "--data",
                    str(DATA_DIR / "domains.yaml"),
                    "--out",
                    str(target),
                ]
            )
        else:
            log(f"[data] probe.json на месте: {target.name}")
        return {"probe": target}

    target = WORK_DIR / "deadlines.json"
    if rebuild or not target.exists():
        source = (
            LIVE_DEADLINES if LIVE_DEADLINES.is_dir() else DATA_DIR / "fixtures" / "dl"
        )
        log(f"[data] сбор сроков из {source}")
        run_script(
            [
                "collect_deadlines.py",
                "--source",
                str(source),
                "--as-of",
                as_of,
                "--out",
                str(target),
            ]
        )
    else:
        log(f"[data] deadlines.json на месте: {target.name}")
    return {"deadlines": target}


def fingerprint_snapshot(globs: tuple[str, ...], path: Path) -> dict[str, Any]:
    """Снять отпечаток чужих контуров через скрипт волны 1."""
    module = _load_module("m4_fingerprint", SCRIPTS_DIR / "fingerprint.py")
    snapshot = module.take_snapshot(globs)
    write_text(path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    return snapshot


def fingerprint_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    module = _load_module("m4_fingerprint", SCRIPTS_DIR / "fingerprint.py")
    return module.compare(before, after)


def _load_module(name: str, path: Path):
    """Импортировать файл по пути (скрипты и графы живут вне пакета)."""
    module = sys.modules.get(name)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - файл на месте
        raise ImportError(f"не загружается модуль: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_graph(graph: str, *, write: bool):
    """Собрать граф из файла; для сроков режим записи задаётся явно и через M4_WRITE."""
    path = GRAPH_FILES[graph]
    os.environ["M4_WRITE"] = "1" if write else "0"
    os.environ["M4_DOMAINS"] = str(DATA_DIR / "domains.yaml")
    os.environ["M4_PROBE"] = str(WORK_DIR / "probe.json")
    os.environ["M4_DEADLINES"] = str(WORK_DIR / "deadlines.json")
    module = _load_module(f"m4_graph_{graph.replace('-', '_')}", path)
    if graph == "legal-deadlines":
        return module.build(write)
    return module.build()


def branch_step_count(graph) -> int:
    """Сколько шагов живёт внутри ``fan_out`` — это и есть «рой» (13 хостов у доменов)."""
    from prokop.graph.model import FanOutOp

    total = 0
    for op in graph.nodes:
        if isinstance(op, FanOutOp):
            total += sum(len(branch) for branch in op.branches)
    return total


def slice_fingerprint(graph: str, data_path: Path) -> dict[str, str]:
    """Отпечаток среза данных: дата среза, отпечаток источника и sha256 файла.

    ``structure_hash`` графа зависит от контекста, а контекст несёт досье/дайджест,
    то есть — от среза данных. Без этих трёх полей строка журнала не объясняет,
    какой именно срез дал такой хеш.
    """
    payload = data_path.read_bytes()
    data = json.loads(payload.decode("utf-8"))
    source = ""
    if graph == "sweep-domains":
        source = str(data.get("probe_sha256") or "")
    else:
        source = str(data.get("source_fingerprint") or "")
    return {
        "as_of": str(data.get("as_of") or ""),
        "source_fingerprint": source,
        "data_sha256": hashlib.sha256(payload).hexdigest(),
    }


def validate_graph(graph) -> list[str]:
    from prokop.graph import validate

    return [issue.code for issue in validate(graph)]


# ---------------------------------------------------------------- runtime


class _EngineProxy:
    """Движок делегирования глазами харнесса: помнит выданные ``subagent_id``."""

    def __init__(self, inner: Any, pending: list[tuple[str, str, str]]) -> None:
        self._inner = inner
        self._pending = pending

    async def delegate(
        self, *, goal: str, context: str = "", role: str = "leaf"
    ) -> dict[str, Any]:
        receipt = await self._inner.delegate(goal=goal, context=context, role=role)
        ids = (receipt or {}).get("subagent_ids") or []
        if (receipt or {}).get("ok") and ids:
            self._pending.append((str(ids[0]), goal, context))
        return receipt

    def list(self) -> list[dict[str, Any]]:
        return self._inner.list()


class IdRoutingRuntime:
    """Страховка харнесса: адресует сводку, если движок не поставил ``subagent_id``.

    Историческая справка: в 0.6.0 успешный ребёнок приходил с ``subagent_id=None``
    (``SessionRuntime._spawn`` → ``run_child`` → ``SubagentResult``), а ``GraphRunner``
    адресует сводки именно по идентификатору — шаг ждал «свою» сводку вечно.
    Дефект починен в движке: ``DelegationEngine._run_child`` теперь всегда ставит
    ``result.subagent_id = record.id``, поэтому адаптер **больше не обязателен**
    (строка ``completion_ids_synthesized`` в ``evidence.json`` должна быть 0).

    Оставлен как страховка для сторонних/старых runtime: если id всё же нет,
    сводка сопоставляется с ожидающим поручением по паре (цель, контекст), FIFO.
    Когда движок даёт id, адаптер ничего не меняет и только считает счётчики.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.synthesized = 0
        self._pending: list[tuple[str, str, str]] = []
        self.engine = _EngineProxy(inner.engine, self._pending)

    @property
    def tree(self) -> Any:
        return self.inner.tree

    @property
    def config(self) -> Any:
        return self.inner.config

    def snapshot(self) -> dict[str, Any]:
        data = dict(self.inner.snapshot())
        data["completion_ids_synthesized"] = self.synthesized
        return data

    async def wait_completion(self, timeout: float | None = None) -> Any:
        result = await self.inner.wait_completion(timeout)
        if result is not None and not getattr(result, "subagent_id", None):
            subagent_id = self._match(result)
            if subagent_id:
                result.subagent_id = subagent_id
                self.synthesized += 1
        elif result is not None:
            self._forget(str(result.subagent_id))
        return result

    def _match(self, result: Any) -> str:
        goal = str(getattr(result, "goal", "") or "")
        context = str(getattr(result, "context", "") or "")
        for index, (subagent_id, pending_goal, pending_context) in enumerate(
            self._pending
        ):
            if pending_goal == goal and pending_context == context:
                self._pending.pop(index)
                return subagent_id
        if self._pending:
            return self._pending.pop(0)[0]
        return ""

    def _forget(self, subagent_id: str) -> None:
        for index, (pending_id, _goal, _context) in enumerate(self._pending):
            if pending_id == subagent_id:
                self._pending.pop(index)
                return

    async def aclose(self) -> None:
        await self.inner.aclose()


def build_context(home: Path):
    """Контекст CLI-ядра: домашний каталог графа, реальные переменные окружения."""
    from prokop.cli import commands

    return commands.Context(
        home=home,
        profile=f"M4-{home.parent.name}",
        env=dict(os.environ),
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )


def build_runtime(home: Path) -> tuple[Any, Any, Any, Any]:
    """runtime (в адаптере), конфиг, профиль и контекст для прогона."""
    from prokop.cli import commands

    ctx = build_context(home)
    profile, api_key, model_name = commands.resolve_credentials(ctx)
    config = ctx.config_loader(ctx.home)
    inner = commands.build_session_runtime(
        ctx,
        config,
        profile,
        api_key,
        model_name,
        cost_per_1k_in=PRICE_IN_PER_M / 1000.0,
        cost_per_1k_out=PRICE_OUT_PER_M / 1000.0,
    )
    if inner is None:
        raise SystemExit("делегирование выключено в профиле: прогон невозможен")
    return IdRoutingRuntime(inner), config, ctx, (profile, api_key, model_name)


async def run_graph(
    runner, graph, *, resume: bool, run_id: str | None, runtime: Any
) -> tuple[Any, int]:
    """Прогнать граф и посчитать пик живых детей сэмплером."""
    peak = {"value": 0}
    stop = asyncio.Event()

    async def sampler() -> None:
        while not stop.is_set():
            try:
                alive = len(runtime.engine.list())
            except Exception:  # noqa: BLE001 — сэмплер не должен ронять прогон
                alive = 0
            peak["value"] = max(peak["value"], alive)
            try:
                await asyncio.wait_for(stop.wait(), SAMPLE_EVERY)
            except TimeoutError:
                continue

    task = asyncio.create_task(sampler())
    try:
        if resume:
            result = await runner.resume(graph, run_id)
        else:
            result = await runner.run(graph)
    finally:
        stop.set()
        await task
        # Тот же цикл событий: закрывать runtime в отдельном asyncio.run нельзя.
        await runtime.aclose()
    return result, peak["value"]


# ---------------------------------------------------------------- правила отчёта


def host_verdict(record: dict[str, Any]) -> tuple[str, str]:
    """Вердикт и приоритет хоста по записи пробы: (VERDICT, P0|P1|—)."""
    if not record.get("dns_ok") or record.get("tls_error"):
        return "FAIL", "P0"
    status = record.get("http_status")
    if (status is not None and int(status) >= 400) or record.get("http_error"):
        return "WARN", "P1"
    return "OK", "—"


def host_action(record: dict[str, Any]) -> str:
    """Короткое действие для вебмастера (без имён и адресов)."""
    if not record.get("dns_ok"):
        return "нет DNS: восстановить зону или архив домена"
    error = record.get("tls_error")
    if error == "expired":
        return "выпустить сертификат: истёк"
    if error == "mismatch":
        return "выпустить сертификат на это имя: сейчас чужой"
    if error:
        return f"разобрать TLS: {error}"
    status = record.get("http_status")
    if status is not None and int(status) >= 400:
        return f"сайт отдаёт {status}: поднять содержимое"
    if record.get("http_error"):
        return "HTTP не ответил: проверить хост и порт"
    return "—"


def report_sweep(probe: dict[str, Any]) -> str:
    """Отчёт по 13 хостам: таблица со значениями из probe.json и задачи P0/P1."""
    records = [dict(item) for item in probe.get("hosts") or []]
    verdicts = {str(item["host"]): host_verdict(item) for item in records}
    p0 = [item for item in records if verdicts[str(item["host"])][1] == "P0"]
    p1 = [item for item in records if verdicts[str(item["host"])][1] == "P1"]
    red = [item for item in records if verdicts[str(item["host"])][0] != "OK"]

    lines = [
        "<!-- m4:graph=sweep-domains -->",
        f"# Проба доменов: {len(records)} хостов, срез {probe.get('as_of') or 'n/a'}",
        "",
        f"- Проверено: {len(records)}",
        f"- Красных: {len(red)}",
        f"- P0: {len(p0)}",
        f"- P1: {len(p1)}",
        "",
        "| # | Хост | DNS | TLS | HTTP | Срок | Вердикт | Приоритет | Действие |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for index, record in enumerate(records, start=1):
        host = str(record.get("host") or "")
        verdict, priority = verdicts[host]
        dns = "dns:ok" if record.get("dns_ok") else "dns:fail"
        tls = f"tls:{record.get('tls_error') or 'ok'}"
        status = record.get("http_status")
        http = "http:нет" if status is None else f"http:{int(status)}"
        not_after = str(record.get("not_after") or "")
        deadline = not_after[:10] if not_after else "—"
        lines.append(
            f"| {index} | {host} | {dns} | {tls} | {http} | {deadline} | "
            f"{verdict} | {priority} | {host_action(record)} |"
        )

    lines += ["", "## Задачи", ""]
    if p0:
        names = ", ".join(str(item["host"]) for item in p0)
        lines.append(f"- P0 (сейчас): {names} — сертификат или DNS, сайт недоступен.")
    else:
        lines.append("- P0: нет.")
    if p1:
        names = ", ".join(str(item["host"]) for item in p1)
        lines.append(f"- P1 (на неделе): {names} — сайт отвечает ошибкой.")
    else:
        lines.append("- P1: нет.")
    ok = [
        str(item["host"]) for item in records if verdicts[str(item["host"])][0] == "OK"
    ]
    lines.append(f"- В порядке ({len(ok)}): {', '.join(ok) if ok else 'нет'}.")
    tail = (
        f"_Проба: probe_sha256={probe.get('probe_sha256') or 'n/a'}, "
        "прогон собрал run.py, контур только читался._"
    )
    lines += ["", tail, ""]
    return "\n".join(lines)


def _near(items: list[dict[str, Any]], limit: int = NEAR_LIMIT) -> list[dict[str, Any]]:
    ordered = sorted(
        items,
        key=lambda item: (int(item.get("days_left") or 0), str(item.get("id") or "")),
    )
    return ordered[:limit]


def report_legal(deadlines: dict[str, Any]) -> str:
    """Отчёт по срокам: счёт из deadlines.json и ближайшие карточки."""
    items = [
        dict(item) for item in deadlines.get("items") or [] if isinstance(item, dict)
    ]
    near = _near(items)
    overdue = [item for item in items if int(item.get("days_left") or 0) < 0]
    horizon = int(deadlines.get("horizon_days") or 30)
    in_horizon = [
        item for item in items if 0 <= int(item.get("days_left") or 0) <= horizon
    ]

    lines = [
        "<!-- m4:graph=legal-deadlines -->",
        f"# Сроки картотеки DL, срез {deadlines.get('as_of') or 'n/a'}",
        "",
        f"- В области: {len(items)}",
        f"- Просрочек: {len(overdue)}",
        f"- В пределах {horizon} дней: {len(in_horizon)}",
        "",
        "| id | Дата | Days left | Владелец | Дело |",
        "|---|---|---|---|---|",
    ]
    for item in near:
        lines.append(
            f"| {item.get('id') or '—'} | {item.get('date') or '—'} | "
            f"{int(item.get('days_left') or 0):+d} | {item.get('owner') or '—'} | "
            f"{item.get('case') or '—'} |"
        )

    lines += ["", "## Что делать", ""]
    if overdue:
        lines.append(
            f"- Просрочек {len(overdue)}: разобрать в порядке давности, начиная с "
            f"{overdue[0].get('id')} ({int(overdue[0].get('days_left') or 0):+d} дн.)."
        )
    else:
        lines.append("- Просрочек нет: сроки держатся.")
    if in_horizon:
        horizon_note = (
            f"- Ближайшие {horizon} дней: {len(in_horizon)} сроков — подтвердить владельцев "
            "и напоминания."
        )
        lines.append(horizon_note)
    write_note = (
        "- Запись в картотеку графом не выполняется: шаг записи только формирует payload "
        "и ждёт человека."
    )
    source_note = (
        f"_Срез: source_fingerprint={deadlines.get('source_fingerprint') or 'n/a'}, "
        "картотека только читалась._"
    )
    lines += [write_note, "", source_note, ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- артефакты прогона


def append_result(row: dict[str, Any]) -> Path:
    """Строка результата в results.jsonl (журнал прогонов эксперимента)."""
    path = EXPERIMENT_DIR / "results.jsonl"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def write_evidence(graph: str, payload: dict[str, Any]) -> tuple[Path, Path | None]:
    """evidence.json всегда, маркер evidence.ok — только когда всё сошлось."""
    home = WORK_DIR / graph
    evidence = write_text(
        home / "evidence.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )
    marker = home / "evidence.ok"
    if payload.get("ok"):
        write_text(
            marker,
            "ok=true\n"
            f"graph={graph}\n"
            f"run_id={payload.get('run_id')}\n"
            f"structure_hash={payload.get('structure_hash')}\n"
            f"report={payload.get('report')}\n",
        )
        return evidence, marker
    if marker.exists():
        marker.unlink()
    return evidence, None


def verify_report(graph: str, report_path: Path) -> list[str]:
    """Проверка отчёта машинным чекером (тот же, что в приёмке)."""
    checker = _load_module("m4_check_report", SCRIPTS_DIR / "check_report.py")
    return checker.verify_report(graph, report_path, experiment_dir=EXPERIMENT_DIR)


# ---------------------------------------------------------------- прогон


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="прогон графа-роя M4 на живом runtime")
    parser.add_argument(
        "--graph", required=True, choices=sorted(GRAPH_FILES), help="какой рой гоняем"
    )
    parser.add_argument(
        "--write", action="store_true", help="режим записи (только legal-deadlines)"
    )
    parser.add_argument(
        "--rebuild", action="store_true", help="пересобрать probe.json/deadlines.json"
    )
    parser.add_argument(
        "--validate-only", action="store_true", help="только собрать и проверить граф"
    )
    parser.add_argument(
        "--resume",
        metavar="RUN_ID",
        default="",
        help="продолжить приостановленный прогон",
    )
    parser.add_argument(
        "--approve-gate",
        action="store_true",
        help="подтвердить гейт от имени человека приёмки и продолжить (иначе resume ждёт ответа)",
    )
    parser.add_argument(
        "--as-of", default=date.today().isoformat(), help="дата среза сроков"
    )
    args = parser.parse_args(argv)

    if args.write and args.graph != "legal-deadlines":
        log("[harness] FAIL: --write есть только у legal-deadlines")
        return 2

    graph_name = args.graph
    # Домашний каталог профиля: ровно то, что отдаёт `home_dir()` ядра при
    # PROKOP_HOME=work/<граф> и PROKOP_PROFILE=profile — тогда CLI (`gates answer`,
    # `graph resume`) видит то же хранилище, что и харнесс.
    graph_root = WORK_DIR / graph_name
    home = graph_root / "profile"
    home.mkdir(parents=True, exist_ok=True)

    # 1. профиль и данные
    profile_path = write_profile(home)
    artifacts = ensure_data(graph_name, rebuild=args.rebuild, as_of=args.as_of)
    log(f"[harness] профиль: {profile_path.relative_to(EXPERIMENT_DIR)}")
    log(f"[harness] данные: {', '.join(str(p.name) for p in artifacts.values())}")

    # 2. граф и его проверка
    try:
        graph = load_graph(graph_name, write=args.write)
    except Exception as exc:  # noqa: BLE001 — сборка графа видна человеку
        log(f"[harness] FAIL: граф не собрался: {exc}")
        return 2
    codes = validate_graph(graph)
    log(
        f"[harness] граф {graph.name}: узлов {len(graph.nodes)}, шагов {graph.step_count()}, "
        f"max_steps {graph.max_steps}, hash {graph.structure_hash()[:16]}"
    )
    if codes:
        log(f"[harness] FAIL: валидация: {codes}")
        return 2
    if args.validate_only:
        log("[harness] validate-only: ok, модель не запускалась")
        return 0

    if args.resume and args.graph == "sweep-domains":
        log("[harness] FAIL: resume нужен только для графа с гейтом")
        return 2

    # 3. отпечаток «до»
    fingerprint_globs = (
        r"D:\YandexDisk\SERV_URIST\01_Картотека\DL\*.md",
        r"D:\YandexDisk\SERV_WEB\00_Реестры\*.md",
    )
    before = fingerprint_snapshot(fingerprint_globs, graph_root / "fp_before.json")
    log(
        f"[harness] отпечаток до: файлов {before['count']}, digest {before['digest'][:16]}"
    )

    # 4. runtime, хранилище, раннер
    runtime, config, ctx, _creds = build_runtime(home)
    store = ctx.session_store_factory(home)
    gate_store = ctx.gate_store_factory(store)
    run_id = args.resume or time.strftime("m4-%Y%m%d-%H%M%S")

    store_session = None
    try:
        if args.resume:
            from prokop.graph.state import load as load_snapshot

            snapshot = load_snapshot(store, run_id)
            if snapshot is None:
                log(f"[harness] FAIL: нет состояния прогона {run_id}")
                return 2
            gate_id = str(snapshot.gate_id or "")
            store_session = snapshot.session_id
            if gate_id:
                gate = gate_store.get(gate_id) or {}
                status = str(gate.get("status") or "")
                log(f"[harness] гейт {gate_id}: {status or 'нет'}")
                if status == "pending" and args.approve_gate:
                    from prokop.cli import commands as cli_commands

                    cli_commands.gates_answer(
                        ctx,
                        gate_id,
                        approved=True,
                        note="подтверждено в приёмке M4: запись не исполняется, только payload",
                        by="человек: приёмка M4",
                    )
                    log(f"[harness] гейт {gate_id} подтверждён человеком приёмки")
                elif status == "pending":
                    log(
                        "[harness] гейт ещё не подтверждён: "
                        f"PROKOP_HOME={graph_root} PROKOP_PROFILE=profile prokop gates answer {gate_id}"
                    )
        else:
            store_session = store.create_session(source="graph")

        from prokop.graph.runner import GraphRunner

        runner = GraphRunner(
            lambda: runtime,
            store=store,
            run_id=run_id,
            session_id=store_session,
            gate_store=gate_store,
            config=config,
            source=str(GRAPH_FILES[graph_name].resolve()),
        )
        started = time.monotonic()
        try:
            result, peak = asyncio.run(
                run_graph(
                    runner,
                    graph,
                    resume=bool(args.resume),
                    run_id=run_id,
                    runtime=runtime,
                )
            )
        except Exception as exc:  # noqa: BLE001 — сбой прогона виден целиком
            log(f"[harness] FAIL: прогон упал: {type(exc).__name__}: {exc}")
            return 1
        wall = time.monotonic() - started
    finally:
        store.close()

    # 5. отпечаток «после»
    after = fingerprint_snapshot(fingerprint_globs, graph_root / "fp_after.json")
    diff = fingerprint_diff(before, after)
    changed = int(diff["changed_n"]) + int(diff["added_n"]) + int(diff["removed_n"])
    log(
        f"[harness] отпечаток после: changed={changed} (источники не тронуты)"
        if changed == 0
        else f"[harness] ВНИМАНИЕ: источник изменился: {diff['changed']}"
    )

    # 6. артефакты
    snapshot = runtime.snapshot()
    spawned_total = int(snapshot.get("spawned") or 0)
    # spawned — фактический счёт порождений движка: если шаг породил двух детей,
    # это видно, и в строке журнала, и в проверках evidence. Отдельно пишем
    # структурный размер роя (branches) и сколько порождений пришлось на ветки
    # (spawned_branches = spawned_total минус порождения не-веточных шагов).
    branches = branch_step_count(graph)
    nonbranch_steps = max(0, int(result.steps) - branches) if branches else 0
    spawned_branches = max(0, spawned_total - nonbranch_steps)
    slice_info = slice_fingerprint(graph_name, next(iter(artifacts.values())))
    row = {
        "graph": graph_name,
        "run_id": result.run_id,
        "status": result.status,
        "exit_code": result.exit_code,
        "write": bool(args.write),
        "steps": result.steps,
        "spawned": spawned_total,
        "spawned_total": spawned_total,
        "branches": branches,
        "spawned_branches": spawned_branches,
        "peak_children": int(peak),
        "max_depth_reached": int(snapshot.get("max_depth_reached") or 0),
        "wall_s": round(wall, 2),
        "cost": round(float(snapshot.get("cost") or 0.0), 6),
        "tokens_in": int(snapshot.get("tokens_in") or 0),
        "tokens_out": int(snapshot.get("tokens_out") or 0),
        "fingerprint_changed": changed,
        "as_of": slice_info["as_of"],
        "source_fingerprint": slice_info["source_fingerprint"],
        "data_sha256": slice_info["data_sha256"],
        "gate_id": result.gate_id or "",
        "structure_hash": graph.structure_hash(),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    if graph_name == "sweep-domains":
        report_text = report_sweep(read_json(artifacts["probe"]))
    else:
        report_text = report_legal(read_json(artifacts["deadlines"]))
    report_path = write_text(EXPERIMENT_DIR / "report.md", report_text)
    write_text(graph_root / "report.md", report_text)
    results_path = append_result(row)
    log(
        f"[harness] отчёт: {report_path.relative_to(EXPERIMENT_DIR)}, результаты: {results_path.name}"
    )

    # 7. машинная приёмка отчёта и evidence
    issues = verify_report(graph_name, report_path)
    checks = {
        "graph_valid": True,
        "report_ok": not issues,
        "fingerprint_changed": changed,
    }
    if graph_name == "sweep-domains":
        checks.update(
            {
                "branches_is_13": row["branches"] == 13,
                "spawned_matches_steps": row["spawned_total"] == row["steps"],
                "peak_children_le_3": row["peak_children"] <= 3,
                "max_depth_is_1": row["max_depth_reached"] == 1,
                "status_done": row["status"] == "done",
            }
        )
        ok = (
            not issues
            and changed == 0
            and row["branches"] == 13
            and row["spawned_total"] == row["steps"]
            and row["peak_children"] <= 3
            and row["max_depth_reached"] == 1
            and row["status"] == "done"
        )
    else:
        expected_status = "paused" if args.write and not args.resume else "done"
        checks.update(
            {
                "status_expected": row["status"] == expected_status,
                "spawned_le_steps": row["spawned_total"] <= row["steps"],
                "gate_present": (
                    bool(row["gate_id"]) if args.write and not args.resume else True
                ),
            }
        )
        ok = (
            not issues
            and changed == 0
            and row["status"] == expected_status
            and checks["gate_present"]
            and checks["spawned_le_steps"]
        )

    evidence, marker = write_evidence(
        graph_name,
        {
            "ok": bool(ok),
            "graph": graph_name,
            "run_id": row["run_id"],
            "structure_hash": row["structure_hash"],
            "status": row["status"],
            "steps": row["steps"],
            "spawned": row["spawned"],
            "spawned_total": spawned_total,
            "branches": row["branches"],
            "spawned_branches": row["spawned_branches"],
            "peak_children": row["peak_children"],
            "max_depth_reached": row["max_depth_reached"],
            "fingerprint_changed": changed,
            "as_of": row["as_of"],
            "source_fingerprint": row["source_fingerprint"],
            "data_sha256": row["data_sha256"],
            "report": str(report_path.relative_to(EXPERIMENT_DIR)),
            "report_issues": issues,
            "checks": checks,
            "snapshot": snapshot,
            "result_nodes": [
                {
                    "id": node.id,
                    "status": node.status,
                    "summary": (node.summary or "")[:400],
                }
                for node in result.nodes
            ],
        },
    )
    log(
        f"[harness] evidence: {evidence.relative_to(EXPERIMENT_DIR)}"
        + (f", маркер {marker.name}" if marker else ", маркер не выставлен")
    )

    log(
        f"[harness] итог: status={row['status']} exit={result.exit_code} steps={row['steps']} "
        f"spawned={row['spawned_total']} (веток {row['branches']}, "
        f"детей веток {row['spawned_branches']}) peak={row['peak_children']} "
        f"depth={row['max_depth_reached']} cost=${row['cost']:.4f} "
        f"tokens={row['tokens_in']}/{row['tokens_out']} wall={row['wall_s']}s "
        f"срез={row['as_of'] or 'n/a'}"
    )
    for issue in issues:
        log(f"[harness] отчёт: {issue}")
    if result.gate_id:
        log(f"[harness] гейт: {result.gate_id} (ждать человека)")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
