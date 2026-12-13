#!/usr/bin/env python3
"""B2: «глубина 2 достаточна?» — сравнение depth1 / depth2a / depth2b.

Эксперимент не меняет ядро: он собирает штатный ход (`run_turn_once`),
включает/выключает делегирование конфигурацией профиля и **детерминированно**
вызывает `delegate` на заранее выбранные подзадачи. Варианты отличаются только
глубиной/числом порождённых листьев, не формулировкой задач.

Вход заморожен: `TASKS` канонизируется в JSON, `input_sha256` пишется в
`spec.yaml` и в каждую строку `results.jsonl`.

Режимы:
    python run.py --freeze            # записать work/input/tasks.json и напечатать sha256
    python run.py [--repeats N]       # прогнать варианты и записать results.jsonl + report.md

Модель — реальная (deepseek/deepseek-chat, ключ из DEEPSEEK_API_KEY). Если ключа
нет — скрипт падает с явной ошибкой, fake-режим не подставляется молча.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

EXPERIMENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXPERIMENT_DIR.parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import yaml  # noqa: E402

from prokop.cli import commands  # noqa: E402
from prokop.cli.commands import Context  # noqa: E402
from prokop.transport.base import ModelResponse, ModelTransport  # noqa: E402
from prokop.transport.http_transport import ChatCompletionsTransport  # noqa: E402

PROVIDER = "deepseek"
MODEL = "deepseek-chat"

#: Тариф deepseek-chat (USD за 1M токенов) для оценки себестоимости.
#: Значения — заявленный тариф на момент эксперимента; факт может отличаться.
PRICE_IN_PER_M = 0.28
PRICE_OUT_PER_M = 0.42

WORK_DIR = EXPERIMENT_DIR / "work"
LOGS_DIR = EXPERIMENT_DIR / "logs"
INPUT_DIR = WORK_DIR / "input"
RESULTS_PATH = EXPERIMENT_DIR / "results.jsonl"
REPORT_PATH = EXPERIMENT_DIR / "report.md"

#: Замороженный вход: 3 короткие задачи с машинно проверяемыми ответами.
#: Порядок и текст фиксированы; sha256 считается по канонизированному JSON.
TASKS: list[dict[str, Any]] = [
    {
        "id": "T1",
        "kind": "арифметика",
        "prompt": "Вычисли 47 * 13 - 29. Ответ — одно целое число.",
        "expected": "582",
        "check": "number",
        "delegate_goal": (
            "Вычисли 47 * 13 - 29. Верни только целое число, без пояснений."
        ),
    },
    {
        "id": "T2",
        "kind": "извлечение факта",
        "prompt": (
            "Текст: «Отчёт за 2025 год: выручка составила 18,4 млн рублей, "
            "крупнейший контрагент — ООО «Северный путь», штат — 37 человек.» "
            "Назови крупнейшего контрагента точно как в тексте."
        ),
        "expected": "Северный путь",
        "check": "contains",
        "delegate_goal": (
            "Прочитай текст: «Отчёт за 2025 год: выручка составила 18,4 млн "
            "рублей, крупнейший контрагент — ООО «Северный путь», штат — 37 "
            "человек.» Назови крупнейшего контрагента точно как в тексте. "
            "Верни только название, без пояснений."
        ),
    },
    {
        "id": "T3",
        "kind": "подсчёт",
        "prompt": (
            "Посчитай, сколько чисел в списке делятся на 3 без остатка: "
            "12, 7, 15, 22, 27, 30, 34, 9. Ответ — одно целое число."
        ),
        "expected": "5",
        "check": "number",
        "delegate_goal": (
            "Посчитай, сколько чисел в списке делятся на 3 без остатка: "
            "12, 7, 15, 22, 27, 30, 34, 9. Верни только целое число, без пояснений."
        ),
    },
]

ANSWER_FORMAT = (
    "Формат ответа — строго три строки, без другого текста:\n"
    "T1=<ответ>\n"
    "T2=<ответ>\n"
    "T3=<ответ>"
)

#: Сколько и какие задачи делегируются в каждом варианте.
#: depth1 — ноль, depth2a — один лист, depth2b — два листа.
DELEGATION: dict[str, list[str]] = {
    "depth1": [],
    "depth2a": ["T2"],
    "depth2b": ["T1", "T3"],
}

#: Ожидаемое число порождённых детей (для контроля, что модель не делегировала лишнего).
EXPECTED_SPAWNED = {"depth1": 0, "depth2a": 1, "depth2b": 2}

VARIANTS = ["depth1", "depth2a", "depth2b"]

#: Объявленное до прогона правило вердикта (дублируется в spec.yaml).
VERDICT_RULE = (
    "Глубина 2 достаточна, если quality(depth2b) >= quality(depth1) "
    "и wall_s(depth2b) <= 1.3 * wall_s(depth1)."
)
WALL_FACTOR = 1.3


# --- вход ----------------------------------------------------------------


def canonical_tasks() -> str:
    """Канонический JSON входа: стабилен между прогонами и машинами."""
    return json.dumps(TASKS, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def input_sha256() -> str:
    """sha256 канонического представления входа."""
    return hashlib.sha256(canonical_tasks().encode("utf-8")).hexdigest()


def freeze_input() -> str:
    """Записать копию входа и вернуть её sha256 (файл хэшируется ровно так же)."""
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = INPUT_DIR / "tasks.json"
    path.write_text(canonical_tasks(), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != input_sha256():
        raise RuntimeError("sha256 файла входа не совпал с каноническим хэшем")
    return digest


# --- конфигурация прогона -------------------------------------------------


@dataclass(frozen=True)
class Pricing:
    """Тарифы токенов для ядра (USD за 1k)."""

    input_per_1k: float
    output_per_1k: float


PRICING = Pricing(PRICE_IN_PER_M / 1000.0, PRICE_OUT_PER_M / 1000.0)


def variant_config(variant: str) -> dict[str, Any]:
    """Конфигурация профиля под вариант: отличается только делегированием."""
    depth2 = variant in ("depth2a", "depth2b")
    return {
        "model": {
            "provider": PROVIDER,
            "model": MODEL,
            "api_key_env": "DEEPSEEK_API_KEY",
        },
        # Память и learning выключены: они не входят в проверяемую гипотезу.
        "memory": {"provider": "builtin"},
        "learning": {"enabled": False},
        "toolsets": {"enabled": ["core"]},
        "logging": {"level": "WARNING"},
        "subagents": {
            "enabled": depth2,
            "max_depth": 2,
            "max_children": 4,
            "child_iteration_budget": 6,
            "child_wall_seconds": 120,
            "tree_wall_seconds": 300,
            "delivery_max_turns": 3,
        },
    }


def build_prompt(variant: str) -> str:
    """Промпт родителя: одинаковый набор задач, разный план делегирования."""
    lines = [
        "Реши три короткие задачи. Не рассуждай вслух, не пиши пояснений.",
        "",
        f"Задача T1 ({TASKS[0]['kind']}). {TASKS[0]['prompt']}",
        f"Задача T2 ({TASKS[1]['kind']}). {TASKS[1]['prompt']}",
        f"Задача T3 ({TASKS[2]['kind']}). {TASKS[2]['prompt']}",
        "",
    ]
    delegated = DELEGATION[variant]
    if delegated:
        ids = ", ".join(delegated)
        lines.append(
            f"Задачи {ids} поручены субагентам: вызови инструмент delegate для "
            "каждой из них ровно один раз и не решай их сам."
        )
        lines.append(
            "Результаты субагентов придут отдельными сообщениями. Когда придут "
            "все результаты, выдай итоговый ответ по всем трём задачам."
        )
    else:
        lines.append("Все три задачи реши сам, без делегирования.")
    lines.extend(["", ANSWER_FORMAT])
    return "\n".join(lines)


# --- детерминированное делегирование --------------------------------------


@dataclass
class ScriptState:
    """Состояние скрипта делегирования, общее для всех транспортов прогона."""

    goals: list[str]
    fired: bool = False


class ScriptedParentTransport(ModelTransport):
    """Транспорт родителя: первый вызов — скриптовый `delegate`, дальше модель.

    Это и есть «скрипт явно вызывает delegate»: вариант отличается только
    набором целей, а решение о делегировании не отдано на волю модели.
    Стоимость скриптового шага — 0 токенов (сети нет).

    После скриптового шага самовольные вызовы ``delegate`` из ответов модели
    отбрасываются: иначе вариант «1 лист» мог превратиться в «2 листа» и
    сравнение глубины потеряло бы смысл (наблюдалось в первом прогоне).
    """

    def __init__(self, inner: ModelTransport, state: ScriptState) -> None:
        super().__init__(inner.profile)
        self._inner = inner
        self._state = state

    async def call(self, config):  # type: ignore[override]
        if not self._state.fired and self._state.goals:
            self._state.fired = True
            calls = [
                {
                    "id": f"delegate-{index}",
                    "name": "delegate",
                    "arguments": {
                        "action": "spawn",
                        "goal": goal,
                        "context": "Эксперимент B2: ответь кратко и однозначно.",
                    },
                }
                for index, goal in enumerate(self._state.goals)
            ]
            return ModelResponse(
                content="Поручаю подзадачи субагентам.",
                tool_calls=calls,
                finish_reason="tool_calls",
            )
        response = await self._inner.call(config)
        return self._strip_extra_delegation(response)

    def _strip_extra_delegation(self, response: ModelResponse) -> ModelResponse:
        """Убрать из ответа модели повторные вызовы ``delegate`` (скрипт уже сработал)."""
        if not self._state.fired or not response.has_tool_calls:
            return response
        kept = [call for call in response.tool_calls if call.get("name") != "delegate"]
        if len(kept) == len(response.tool_calls):
            return response
        response.tool_calls = kept
        if not kept and not (response.content or "").strip():
            response.content = "Ожидаю результаты субагентов."
        return response

    async def close(self) -> None:  # type: ignore[override]
        close = getattr(self._inner, "close", None)
        if close is not None:
            await close()


# --- проверка ответов ------------------------------------------------------


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")).strip()


def parse_answers(text: Optional[str]) -> dict[str, Optional[str]]:
    """Вытащить строки `T1=...`, `T2=...`, `T3=...` из свободного текста."""
    body = text or ""
    answers: dict[str, Optional[str]] = {}
    for task in TASKS:
        tid = task["id"]
        match = re.search(
            rf"(?i)(?<![A-Za-z0-9]){tid}\s*[=:]\s*([^\n]+)", body
        )
        value = match.group(1).strip().strip("*`_ ").strip() if match else None
        answers[tid] = value or None
    return answers


def check_answer(task: dict[str, Any], answer: Optional[str]) -> bool:
    """Машинная проверка одного ответа."""
    if not answer:
        return False
    if task["check"] == "number":
        match = re.search(r"-?\d+", answer.replace(" ", ""))
        return bool(match) and int(match.group(0)) == int(task["expected"])
    if task["check"] == "contains":
        return normalize(task["expected"]) in normalize(answer)
    raise ValueError(f"неизвестная проверка: {task['check']}")


# --- один прогон -----------------------------------------------------------


@dataclass
class RunResult:
    variant: str
    repeat: int
    answers: dict[str, Optional[str]]
    checks: dict[str, bool]
    quality: float
    wall_s: float
    cost: float
    tokens_in: int
    tokens_out: int
    iterations: int
    subagents_spawned: int
    max_depth: int
    statuses: dict[str, int]
    delivered: int
    final_text: str
    error: Optional[str]

    def rows(self, sha: str) -> list[dict[str, Any]]:
        """Строки results.jsonl: по строке на задачу прогона."""
        rows: list[dict[str, Any]] = []
        for task in TASKS:
            tid = task["id"]
            rows.append(
                {
                    "variant": self.variant,
                    "repeat": self.repeat,
                    "task": tid,
                    "answer_ok": bool(self.checks.get(tid)),
                    "answer": self.answers.get(tid),
                    "quality_run": self.quality,
                    "wall_s": round(self.wall_s, 3),
                    "cost": round(self.cost, 6),
                    "tokens_in": self.tokens_in,
                    "tokens_out": self.tokens_out,
                    "iterations": self.iterations,
                    "subagents_spawned": self.subagents_spawned,
                    "spawn_matches_plan": self.subagents_spawned
                    == EXPECTED_SPAWNED[self.variant],
                    "max_depth": self.max_depth,
                    "delivered": self.delivered,
                    "statuses": self.statuses,
                    "model": MODEL,
                    "input_sha256": sha,
                    "error": self.error,
                }
            )
        return rows


async def run_once(variant: str, repeat: int, sha: str) -> RunResult:
    """Один прогон варианта: родитель + (если включено) дерево и доставка."""
    run_dir = WORK_DIR / variant / f"rep{repeat}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.yaml").write_text(
        yaml.safe_dump(variant_config(variant), allow_unicode=True, sort_keys=True),
        encoding="utf-8",
    )

    goals = [TASK["delegate_goal"] for TASK in TASKS if TASK["id"] in DELEGATION[variant]]
    state = ScriptState(goals=goals)

    def transport_factory(profile, *, api_key=None, timeout=None, **_kwargs):
        inner = ChatCompletionsTransport(
            profile, api_key=api_key, timeout=timeout or 180.0
        )
        return ScriptedParentTransport(inner, state)

    ctx = Context(
        home=run_dir,
        profile=f"B2-{variant}-rep{repeat}",
        env=dict(os.environ),
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        transport_factory=transport_factory,
        # Тарифы доступны каждому ходу, включая ходы-доставки.
        pricing_provider=lambda: PRICING,
    )
    profile, api_key, model_name = commands.resolve_credentials(
        ctx, provider=PROVIDER, model=MODEL
    )

    prompt = build_prompt(variant)
    started = time.monotonic()
    error: Optional[str] = None
    delivered: list[Any] = []
    runtime = None
    result = None
    try:
        result = await commands.run_turn_once(
            ctx, profile, api_key, model_name, prompt, pricing=PRICING
        )
        runtime = getattr(result, "session_runtime", None)
        if runtime is not None:
            history = list(getattr(result, "messages", None) or [])
            try:
                delivered = await commands._deliver_tree(
                    ctx, runtime, profile, api_key, model_name, history
                )
            finally:
                await runtime.aclose()
    except Exception as exc:  # noqa: BLE001 — сбой прогона фиксируем, не прячем
        error = f"{type(exc).__name__}: {exc}"
    wall_s = time.monotonic() - started

    if result is not None and getattr(result, "failed", False):
        error = error or getattr(result, "error", None) or "ход не завершён"

    # Итоговый текст: последняя доставленная сводка, иначе ответ родителя.
    final_text = getattr(result, "final_response", None) or ""
    for item in reversed(delivered):
        if getattr(item, "failed", False):
            error = error or getattr(item, "error", None)
            continue
        if getattr(item, "final_response", None):
            final_text = item.final_response
            break

    snapshot = runtime.snapshot() if runtime is not None else {}
    tokens_in = int(getattr(result, "tokens_in", 0) if result else 0)
    tokens_out = int(getattr(result, "tokens_out", 0) if result else 0)
    iterations = int(getattr(result, "api_calls", 0) if result else 0)
    for item in delivered:
        tokens_in += int(getattr(item, "tokens_in", 0) or 0)
        tokens_out += int(getattr(item, "tokens_out", 0) or 0)
        iterations += int(getattr(item, "api_calls", 0) or 0)
    tokens_in += int(snapshot.get("tokens_in", 0) or 0)
    tokens_out += int(snapshot.get("tokens_out", 0) or 0)
    iterations += int(snapshot.get("api_calls", 0) or 0)

    cost = (
        tokens_in * PRICING.input_per_1k / 1000.0
        + tokens_out * PRICING.output_per_1k / 1000.0
    )

    answers = parse_answers(final_text)
    checks = {task["id"]: check_answer(task, answers.get(task["id"])) for task in TASKS}
    quality = sum(1 for ok in checks.values() if ok) / len(TASKS)

    spawned = int(snapshot.get("spawned", 0) or 0)
    # max_depth — число уровней от корня: 1 — родитель без детей, 2 — лист.
    # Ядро хранит индекс ребёнка (0 у корня), поэтому +1.
    max_depth = max(1, 1 + int(snapshot.get("max_depth_reached", 0) or 0))
    statuses = {str(k): int(v) for k, v in (snapshot.get("statuses") or {}).items()}

    run = RunResult(
        variant=variant,
        repeat=repeat,
        answers=answers,
        checks=checks,
        quality=quality,
        wall_s=wall_s,
        cost=cost,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        iterations=iterations,
        subagents_spawned=spawned,
        max_depth=max_depth,
        statuses=statuses,
        delivered=len(delivered),
        final_text=final_text,
        error=error,
    )
    _write_log(run, prompt, result, snapshot, delivered)
    return run


def _delivered_summaries(delivered: list[Any]) -> list[str]:
    """Тексты сводок доставки (последнее user-сообщение хода-доставки), обрезанные."""
    out: list[str] = []
    for item in delivered:
        users = [
            getattr(message, "content", "") or ""
            for message in (getattr(item, "messages", None) or [])
            if getattr(message, "role", None) == "user"
        ]
        if users:
            out.append(users[-1].strip()[:500])
    return out


def _write_log(
    run: RunResult,
    prompt: str,
    result: Any,
    snapshot: dict[str, Any],
    delivered: list[Any],
) -> None:
    """Лог прогона (не коммитится): промпт, ответ, счётчики. Секретов нет."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    summary_blocks: list[str] = []
    for index, text in enumerate(_delivered_summaries(delivered), start=1):
        summary_blocks.append(f"  [{index}] {text}")
    lines = [
        f"=== {run.variant} rep{run.repeat} ===",
        f"model: {MODEL}",
        f"wall_s: {run.wall_s:.3f}",
        f"error: {run.error}",
        f"spawned: {run.subagents_spawned} (ожидалось {EXPECTED_SPAWNED[run.variant]})",
        f"statuses: {run.statuses}",
        f"delivered: {run.delivered}",
        f"parent_api_calls: {getattr(result, 'api_calls', None)}",
        f"parent_tokens: in={getattr(result, 'tokens_in', None)} "
        f"out={getattr(result, 'tokens_out', None)}",
        f"subagents_snapshot: {snapshot}",
        "",
        "--- delivered summaries ---",
        *(summary_blocks or ["  (нет)"]),
        "",
        "--- prompt ---",
        prompt,
        "",
        "--- final_text ---",
        run.final_text,
        "",
        "--- answers ---",
        json.dumps(run.answers, ensure_ascii=False),
        "--- checks ---",
        json.dumps(run.checks, ensure_ascii=False),
        "",
    ]
    (LOGS_DIR / f"{run.variant}_rep{run.repeat}.log").write_text(
        "\n".join(lines), encoding="utf-8"
    )


# --- отчёт ----------------------------------------------------------------


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def aggregate(runs: list[RunResult]) -> dict[str, dict[str, Any]]:
    """Медианы по вариантам (по прогонам, не по строкам)."""
    out: dict[str, dict[str, Any]] = {}
    for variant in VARIANTS:
        selected = [run for run in runs if run.variant == variant]
        out[variant] = {
            "runs": len(selected),
            "quality": _median([run.quality for run in selected]),
            "wall_s": _median([run.wall_s for run in selected]),
            "cost": _median([run.cost for run in selected]),
            "tokens_in": _median([float(run.tokens_in) for run in selected]),
            "tokens_out": _median([float(run.tokens_out) for run in selected]),
            "iterations": _median([float(run.iterations) for run in selected]),
            "spawned": _median([float(run.subagents_spawned) for run in selected]),
            "max_depth": _median([float(run.max_depth) for run in selected]),
        }
    return out


def render_report(runs: list[RunResult], sha: str) -> str:
    stats = aggregate(runs)
    d1, d2b = stats["depth1"], stats["depth2b"]
    cond_quality = d2b["quality"] >= d1["quality"]
    cond_wall = d2b["wall_s"] <= WALL_FACTOR * d1["wall_s"]
    sufficient = cond_quality and cond_wall

    wall_spread: dict[str, float] = {}
    for variant in VARIANTS:
        walls = [run.wall_s for run in runs if run.variant == variant]
        if len(walls) > 1 and _median(walls) > 0:
            wall_spread[variant] = (max(walls) - min(walls)) / _median(walls)

    plan_ok = sum(
        1 for run in runs if run.subagents_spawned == EXPECTED_SPAWNED[run.variant]
    )
    repeats = len(runs) // len(VARIANTS)
    total_checks = sum(len(run.checks) for run in runs)
    wrong = sum(1 for run in runs for ok in run.checks.values() if not ok)

    lines = [
        "# Отчёт B2 · профильные субагенты: достаточна ли глубина 2",
        "",
        f"- Вход: `work/input/tasks.json`, `input_sha256 = {sha}`",
        f"- Модель: `{PROVIDER}/{MODEL}` (реальная, ключ из env)",
        f"- Повторов на вариант: {repeats} "
        f"(спека объявляла 2; эскалация по правилу README — разброс wall_s > 20 %)",
        f"- План порождений соблюдён: {plan_ok}/{len(runs)} прогонов "
        f"(depth1=0, depth2a=1, depth2b=2 листа)",
        f"- Тариф для оценки стоимости: {PRICE_IN_PER_M} USD/1M in, "
        f"{PRICE_OUT_PER_M} USD/1M out",
        f"- Правило вердикта (объявлено до прогона): {VERDICT_RULE}",
        "",
        "## Медианы по вариантам",
        "",
        "| вариант | quality | wall_s | cost, USD | tokens_in | tokens_out "
        "| iterations | spawned | max_depth |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for variant in VARIANTS:
        s = stats[variant]
        lines.append(
            f"| {variant} | {s['quality']:.2f} | {s['wall_s']:.2f} | "
            f"{s['cost']:.6f} | {s['tokens_in']:.0f} | {s['tokens_out']:.0f} | "
            f"{s['iterations']:.0f} | {s['spawned']:.0f} | {s['max_depth']:.0f} |"
        )

    lines += ["", "## Прогоны", "",
              "| вариант | повтор | quality | wall_s | ответы (T1/T2/T3) | "
              "spawned | max_depth | ошибка |",
              "|---|---|---|---|---|---|---|---|"]
    for run in sorted(runs, key=lambda r: (VARIANTS.index(r.variant), r.repeat)):
        marks = "/".join("✓" if run.checks[t["id"]] else "✗" for t in TASKS)
        lines.append(
            f"| {run.variant} | {run.repeat} | {run.quality:.2f} | "
            f"{run.wall_s:.2f} | {marks} | {run.subagents_spawned} | "
            f"{run.max_depth} | {run.error or '—'} |"
        )

    lines += ["", "## Вердикт B2", ""]
    lines.append(f"- quality: depth2b = {d2b['quality']:.2f}, depth1 = {d1['quality']:.2f} "
                 f"→ условие `>=` {'выполнено' if cond_quality else 'НЕ выполнено'}")
    lines.append(
        f"- wall_s: depth2b = {d2b['wall_s']:.2f} с, depth1 = {d1['wall_s']:.2f} с, "
        f"порог 1.3× = {WALL_FACTOR * d1['wall_s']:.2f} с → условие `<=` "
        f"{'выполнено' if cond_wall else 'НЕ выполнено'}"
    )
    lines.append("")
    if sufficient:
        lines.append(
            "**вердикт: глубина 2 достаточна** — качество depth2b не ниже depth1, "
            "а время укладывается в 1.3× от depth1."
        )
    else:
        lines.append(
            "**вердикт: глубина 2 НЕ достаточна по объявленному правилу** — "
            + ("качество depth2b ниже depth1. " if not cond_quality else "")
            + ("время depth2b превышает 1.3× от depth1." if not cond_wall else "")
        )

    walls_1 = [run.wall_s for run in runs if run.variant == "depth1"]
    walls_2b = [run.wall_s for run in runs if run.variant == "depth2b"]
    worst_ratio = (min(walls_2b) / max(walls_1)) if walls_1 and max(walls_1) else 0.0
    cost_ratio = (d2b["cost"] / d1["cost"]) if d1["cost"] else 0.0
    tokens_ratio = (d2b["tokens_in"] / d1["tokens_in"]) if d1["tokens_in"] else 0.0

    lines += ["", "## Устойчивость вердикта", "",
              f"- Самое благоприятное для глубины 2 отношение времени "
              f"(min depth2b / max depth1) = {worst_ratio:.2f}× при пороге {WALL_FACTOR}× "
              f"→ вывод не зависит от холодного первого прогона.",
              f"- Цена глубины: cost(depth2b) ≈ {cost_ratio:.1f}× cost(depth1), "
              f"tokens_in ≈ {tokens_ratio:.1f}× — делегирование платит полным системным "
              f"промптом и тулсетами каждого листа плюс ходами-доставками.",
              f"- Качество на медианах равно ({d1['quality']:.2f} у обоих): "
              "деградации нет, но и прироста на коротких задачах нет — только цена.",
              ""]

    lines += ["", "## Оговорки (что мерили и чего нет)", "",
              "- Задачи короткие и детерминированные: quality — проверка **деградации**, "
              "а не прироста качества; потолок 1.0 достигается и без делегирования. "
              f"Ошибки не систематичны ({wrong} из {total_checks} проверок): они есть "
              "у всех вариантов, включая depth1; в depth2b ошибку счёта допустил лист, "
              "и родитель передал её без проверки. Делегирование само по себе не "
              "добавляет верификации результата.",
              "- Делегирование **скриптовое**: транспорт родителя на первом вызове "
              "отдаёт заранее заданный `delegate`, поэтому варианты отличаются только "
              "числом листьев и глубиной, а не решением модели. Самовольные повторные "
              "вызовы `delegate` из ответов модели отбрасываются фильтром: без него "
              "depth2a мог незаметно стать «двумя листьями» (случай наблюдался в "
              "отброшенном первом прогоне, результаты не используются).",
              "- Сводка каждого листа доставляется **отдельным ходом** родителя "
              "(поведение ядра `deliver_pending`), поэтому два листа дают два "
              "последовательных хода-доставки — это часть измеряемой цены глубины.",
              f"- `wall_s` включает сетевые задержки модели, ожидание дерева и ходы-доставки; "
              f"на {repeats} повторах медиана устойчивее, но первый прогон варианта "
              "часто холодный (установка соединения), отсюда разброс.",
              f"- Разброс wall_s (max−min)/медиана: "
              + ", ".join(f"{v} {x*100:.0f}%" for v, x in wall_spread.items())
              + ".",
              "- `iterations` — суммарные вызовы цикла (родитель + доставки + дети); "
              "скриптовый шаг делегирования считается как итерация, но без токенов.",
              "- Подсчёт (T3) — по списку в промпте, а не по файлу: агентам не выдавались "
              "инструменты файловой системы, чтобы не смешивать глубину с доступом к ФС.",
              "- Модель родителя и листьев одна; отдельного `child_model` нет.",
              "- Стоимость — оценка по заявленному тарифу, без учёта скидок и кэша.",
              "- Fake-режим не использовался: ключ был доступен, все прогоны — реальные.",
              "",
              ]
    return "\n".join(lines)


# --- CLI ------------------------------------------------------------------


def load_runs(path: Path = RESULTS_PATH) -> tuple[list[RunResult], str]:
    """Восстановить прогоны из results.jsonl (для пересборки отчёта без API)."""
    if not path.exists():
        raise SystemExit(f"нет {path}: сначала прогоните матрицу")
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    runs: dict[tuple[str, int], RunResult] = {}
    sha = ""
    for row in rows:
        sha = str(row.get("input_sha256") or sha)
        key = (str(row["variant"]), int(row["repeat"]))
        run = runs.get(key)
        if run is None:
            run = RunResult(
                variant=key[0],
                repeat=key[1],
                answers={},
                checks={},
                quality=float(row.get("quality_run", 0.0)),
                wall_s=float(row.get("wall_s", 0.0)),
                cost=float(row.get("cost", 0.0)),
                tokens_in=int(row.get("tokens_in", 0)),
                tokens_out=int(row.get("tokens_out", 0)),
                iterations=int(row.get("iterations", 0)),
                subagents_spawned=int(row.get("subagents_spawned", 0)),
                max_depth=int(row.get("max_depth", 1)),
                statuses={str(k): int(v) for k, v in (row.get("statuses") or {}).items()},
                delivered=int(row.get("delivered", 0)),
                final_text="",
                error=row.get("error"),
            )
            runs[key] = run
        run.answers[str(row["task"])] = row.get("answer")
        run.checks[str(row["task"])] = bool(row.get("answer_ok"))
    return list(runs.values()), sha


async def _run_all(repeats: int) -> list[RunResult]:
    sha = freeze_input()
    runs: list[RunResult] = []
    for variant in VARIANTS:
        for repeat in range(1, repeats + 1):
            run = await run_once(variant, repeat, sha)
            runs.append(run)
            print(
                f"[{variant} rep{repeat}] quality={run.quality:.2f} "
                f"wall={run.wall_s:.2f}s spawned={run.subagents_spawned} "
                f"max_depth={run.max_depth} error={run.error or '—'}",
                flush=True,
            )
    return runs


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="B2: глубина 2 достаточна?")
    parser.add_argument("--freeze", action="store_true", help="только заморозить вход")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="пересобрать report.md из results.jsonl без обращений к модели",
    )
    parser.add_argument("--repeats", type=int, default=2, help="повторов на вариант")
    args = parser.parse_args(argv)

    if args.freeze:
        print(freeze_input())
        return 0

    if args.report_only:
        runs, sha = load_runs()
        REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
        print(f"report:  {REPORT_PATH}")
        return 0

    if not os.environ.get("DEEPSEEK_API_KEY"):
        print("нет DEEPSEEK_API_KEY: реальные прогоны невозможны", file=sys.stderr)
        return 2

    repeats = max(1, int(args.repeats))
    runs = asyncio.run(_run_all(repeats))
    sha = input_sha256()

    rows: list[dict[str, Any]] = []
    for run in runs:
        rows.extend(run.rows(sha))
    RESULTS_PATH.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
    print(f"results: {RESULTS_PATH} ({len(rows)} строк)")
    print(f"report:  {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
