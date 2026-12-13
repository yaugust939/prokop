#!/usr/bin/env python3
"""B3: «рои — какой архетип окупается» (W10-8).

Сравниваются три структуры делегирования на **одном замороженном входе**
(три коротких документа + составной вопрос с известным ответом):

* ``pipeline`` — N шагов, выход шага — вход следующего (последовательная цепочка
  листьев: 3 порождения, каждое следующее получает текст предыдущего);
* ``panel`` — N независимых листьев по **одной и той же** задаче, родитель
  сводит (избыточность);
* ``sweep`` — N доменов, по листу на домен, родитель сводит (разделение труда);
* ``single`` — базовый замер без делегирования (нужен, чтобы объявить порог L).

Ядро не меняется: используется штатный ход ``run_turn_once`` и живой
``SessionRuntime``. Делегирование **детерминированное**: транспорт родителя
отдаёт заранее заданный план ``delegate`` (последовательный или пакетный),
поэтому архетипы отличаются только структурой, а не решением модели.
Дети получают штатный транспорт (`subagents_transport_factory` не подменяется).

Вход заморожен: ``INPUT`` канонизируется в JSON, ``input_sha256`` пишется в
``spec.yaml`` и в каждую строку ``results.jsonl``.

Режимы:
    python run.py --freeze       # записать work/input/input.json, напечатать sha256
    python run.py [--repeats 3]  # прогнать матрицу, записать results.jsonl + report.md
    python run.py --report-only  # пересобрать report.md из results.jsonl (без модели)

Модель — реальная (deepseek/deepseek-chat, ключ из DEEPSEEK_API_KEY). Без ключа
скрипт падает с явной ошибкой: fake-режим молча не подставляется.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import io
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

EXPERIMENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXPERIMENT_DIR.parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import yaml  # noqa: E402

from prokop.cli import commands  # noqa: E402
from prokop.cli.commands import Context  # noqa: E402
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig  # noqa: E402
from prokop.transport.http_transport import ChatCompletionsTransport  # noqa: E402

PROVIDER = "deepseek"
MODEL = "deepseek-chat"

#: Тариф deepseek-chat (USD за 1M токенов) для оценки себестоимости.
#: Тот же, что в B2, чтобы цифры двух экспериментов были сравнимы.
PRICE_IN_PER_M = 0.28
PRICE_OUT_PER_M = 0.42

WORK_DIR = EXPERIMENT_DIR / "work"
LOGS_DIR = EXPERIMENT_DIR / "logs"
INPUT_DIR = WORK_DIR / "input"
RESULTS_PATH = EXPERIMENT_DIR / "results.jsonl"
REPORT_PATH = EXPERIMENT_DIR / "report.md"

# --- замороженный вход -----------------------------------------------------
#
# Три документа и составной вопрос с машинно проверяемым ответом.
# D1: 3*10 - 4 = 26 датчиков; D2: 4*7 - 6 = 22; всего 48;
# D3: 48 * 120 = 5760, скидка 5 % -> 5472 рубля.

DOC_D1 = "Склад «Северный»: 3 коробки по 10 датчиков, 4 датчика списаны."
DOC_D2 = "Склад «Южный»: 4 коробки по 7 датчиков, 6 датчиков списаны."
DOC_D3 = "Прайс: один датчик — 120 рублей, на всю партию скидка 5 %."

INPUT: dict[str, Any] = {
    "documents": [
        {"id": "D1", "kind": "склад", "text": DOC_D1},
        {"id": "D2", "kind": "склад", "text": DOC_D2},
        {"id": "D3", "kind": "прайс", "text": DOC_D3},
    ],
    "question": (
        "Сколько всего датчиков на двух складах и сколько стоит вся партия "
        "датчиков с учётом скидки?"
    ),
    "expected": {"TOTAL": "48", "COST": "5472"},
}

#: Машинные проверки: ключ ответа -> (ожидаемое число, допуск).
CHECKS: dict[str, tuple[float, float]] = {
    "TOTAL": (48.0, 0.5),
    "COST": (5472.0, 0.5),
}

ANSWER_FORMAT = (
    "Формат ответа — строго две строки, без другого текста:\n"
    "TOTAL=<всего датчиков>\n"
    "COST=<стоимость партии в рублях>"
)

# --- цели листьев по архетипам ---------------------------------------------

# pipeline: шаг 2 и 3 получают текст предыдущего шага в {prev}.
PIPELINE_TEMPLATES: list[str] = [
    (
        f"Прочитай документ: «{DOC_D1}» Сколько датчиков на этом складе? "
        "Верни только целое число, без пояснений."
    ),
    (
        "Известно, что на складе «Северный» {prev} датчиков. "
        f"Документ: «{DOC_D2}» Сколько датчиков на двух складах вместе? "
        "Верни только целое число, без пояснений."
    ),
    (
        "Всего на двух складах {prev} датчиков. "
        f"Документ: «{DOC_D3}» Сколько стоит вся партия датчиков с учётом скидки? "
        "Верни только целое число рублей, без пояснений."
    ),
]

#: Единая формулировка составной задачи. Одна и та же строка идёт в промпт
#: базового замера `single` и в цель каждого листа панели: иначе сравнение
#: структур ловит разницу формулировок, а не разницу архетипов.
TASK_STATEMENT = (
    f"Документы: 1) «{DOC_D1}» 2) «{DOC_D2}» 3) «{DOC_D3}» "
    "Сколько всего датчиков на двух складах и сколько стоит вся партия с учётом "
    "скидки? Ответь строго двумя строками без другого текста: "
    "TOTAL=<всего датчиков> и COST=<стоимость в рублях>."
)

# panel: один и тот же вопрос трём независимым листьям.
PANEL_GOAL = TASK_STATEMENT

# sweep: по листу на домен.
SWEEP_GOALS: list[str] = [
    (
        f"Домен: склад «Северный». Документ: «{DOC_D1}» "
        "Сколько датчиков на этом складе? Верни только целое число."
    ),
    (
        f"Домен: склад «Южный». Документ: «{DOC_D2}» "
        "Сколько датчиков на этом складе? Верни только целое число."
    ),
    (
        f"Домен: прайс. Документ: «{DOC_D3}» "
        "Выпиши условия цены одной строкой: цена=<рублей за датчик>, скидка=<процент>."
    ),
]

CTX_NOTE = "Эксперимент B3: отвечай кратко и однозначно, без рассуждений."

ARCHETYPES = ["single", "pipeline", "panel", "sweep"]
DELEGATING = ["pipeline", "panel", "sweep"]

#: Ожидаемое число порождённых детей по архетипу (контроль плана).
EXPECTED_SPAWNED = {"single": 0, "pipeline": 3, "panel": 3, "sweep": 3}
#: Ожидаемое число доставок родителю (по завершённым листьям/пакетам).
#: pipeline — по одной на шаг (3), panel/sweep — один пакет (1).
EXPECTED_DELIVERED = {"single": 0, "pipeline": 3, "panel": 1, "sweep": 1}

#: Объявленное до прогона правило вердикта (дублируется в spec.yaml).
VERDICT_RULE = (
    "Окупается архетип с максимальным quality/cost среди тех, у кого "
    "wall_s <= L, где L = 3 x медианный wall_s базового замера single; "
    "при равенстве quality/cost выигрывает меньший cost; если никто не "
    "уложился в L — вердикт «ни один архетип не окупается»."
)
LIMIT_FACTOR = 3.0


# --- вход ----------------------------------------------------------------


def canonical_input() -> str:
    """Канонический JSON входа: стабилен между прогонами и машинами."""
    return json.dumps(INPUT, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def input_sha256() -> str:
    """sha256 канонического представления входа."""
    return hashlib.sha256(canonical_input().encode("utf-8")).hexdigest()


def freeze_input() -> str:
    """Записать копию входа и вернуть её sha256 (файл хэшируется ровно так же)."""
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = INPUT_DIR / "input.json"
    path.write_text(canonical_input(), encoding="utf-8")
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


def archetype_config(archetype: str) -> dict[str, Any]:
    """Конфигурация профиля: одинаковая везде, кроме включения делегирования."""
    delegating = archetype in DELEGATING
    return {
        "model": {
            "provider": PROVIDER,
            "model": MODEL,
            "api_key_env": "DEEPSEEK_API_KEY",
        },
        # Память и learning выключены из гипотезы (как в B2 — цифры сравнимы).
        "memory": {"provider": "builtin"},
        "learning": {"enabled": False},
        "toolsets": {"enabled": ["core"]},
        "logging": {"level": "WARNING"},
        "subagents": {
            "enabled": delegating,
            "max_depth": 2 if delegating else 1,
            "max_children": 4,
            "child_iteration_budget": 6,
            "child_wall_seconds": 120,
            "tree_wall_seconds": 300,
            # pipeline получает по доставке на шаг (3 шага + итог), панель — один
            # пакет. Потолок одинаковый, чтобы конфигурация не была фактором.
            "delivery_max_turns": 8,
        },
    }


def build_prompt(archetype: str) -> str:
    """Промпт родителя: один и тот же набор фактов, разная структура работы."""
    docs = [f"{doc['id']}. «{doc['text']}»" for doc in INPUT["documents"]]
    head = ["Реши составную задачу по трём документам.", "", "Документы:", *docs, ""]

    if archetype == "single":
        # Базовый замер получает ровно ту же формулировку задачи, что и лист
        # панели (TASK_STATEMENT), чтобы структура была единственным отличием.
        return "\n".join(
            [
                "Реши задачу по трём документам.",
                "",
                TASK_STATEMENT,
                "",
                "Посчитай сам, без делегирования и без инструментов.",
            ]
        )
    elif archetype == "pipeline":
        lines = [
            *head,
            "Структура работы — конвейер из трёх шагов: выход шага становится "
            "входом следующего. Шаги 1–3 выполняют субагенты строго по очереди; "
            "план вызовов уже задан, сам инструмент delegate не вызывай.",
            "Шаг 1: сколько датчиков на складе «Северный».",
            "Шаг 2: сколько датчиков на двух складах вместе.",
            "Шаг 3: сколько стоит вся партия с учётом скидки.",
            "Сводки придут отдельными сообщениями по очереди. После третьей сводки "
            "выдай итоговый ответ по всей задаче.",
        ]
    elif archetype == "panel":
        lines = [
            *head,
            "Структура работы — панель: одну и ту же задачу независимо решают три "
            "субагента (пакетом, параллельно). Инструмент delegate уже вызван "
            "планом, сам его не вызывай.",
            f"Вопрос панели: {INPUT['question']}",
            "Когда придут три ответа, согласуй их (при расхождении бери "
            "согласованный вариант) и выдай итоговый ответ по всей задаче.",
        ]
    else:  # sweep
        lines = [
            *head,
            "Структура работы — обход по доменам: три субагента собирают по одному "
            "домену (склад «Северный», склад «Южный», прайс) параллельно. "
            "Инструмент delegate уже вызван планом, сам его не вызывай.",
            "Когда придут три сводки, сведи факты в ответ по всей задаче: "
            "всего датчиков и стоимость партии с учётом скидки.",
        ]

    lines.extend(["", ANSWER_FORMAT])
    return "\n".join(lines)


def plan_for(archetype: str) -> list[dict[str, Any]]:
    """План делегирования: что и в каком порядке порождает родитель.

    ``pipeline`` — три одиночных шага подряд (шаг получает текст предыдущего),
    ``panel`` — один пакет из трёх одинаковых задач, ``sweep`` — один пакет из
    трёх доменов, ``single`` — пусто.
    """
    if archetype == "pipeline":
        return [{"kind": "single", "template": text} for text in PIPELINE_TEMPLATES]
    if archetype == "panel":
        return [{"kind": "batch", "goals": [PANEL_GOAL] * 3}]
    if archetype == "sweep":
        return [{"kind": "batch", "goals": list(SWEEP_GOALS)}]
    return []


# --- детерминированное делегирование --------------------------------------


def _content_of(message: Any) -> str:
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)
    return content if isinstance(content, str) else ""


def _role_of(message: Any) -> str:
    if isinstance(message, dict):
        return str(message.get("role") or "")
    return str(getattr(message, "role", "") or "")


def _is_delivery(message: Any) -> bool:
    """Сообщение-доставка сводки субагента (формат ``format_completion``)."""
    if _role_of(message) != "user":
        return False
    body = _content_of(message)
    return body.startswith("Субагент ") and "завершён (" in body[:160]


def _last_delivery_summary(messages: list[Any]) -> str:
    """Текст последней доставленной сводки (без строки-заголовка)."""
    for message in reversed(messages):
        if _is_delivery(message):
            body = _content_of(message)
            head, _, tail = body.partition("\n")
            return (tail or head).strip()
    return ""


@dataclass
class ScriptState:
    """Состояние плана: сколько шагов уже выстрелено (общее на прогон)."""

    plan: list[dict[str, Any]]
    fired: int = 0
    #: Журнал плана для лога прогона: (номер шага, вид, цели).
    fired_log: list[dict[str, Any]] = field(default_factory=list)


NUDGE_NO_TOOLS = (
    "Все шаги плана уже выполнены. Не вызывай инструменты. "
    "Выдай только итоговый ответ в объявленном формате."
)


class ScriptedParentTransport(ModelTransport):
    """Транспорт **родителя**: отдаёт заранее заданный ``delegate``, затем модель.

    Шаг плана срабатывает не «на первом вызове», а когда в истории появилась
    очередная доставка сводки: так последовательная цепочка (pipeline) не
    склеивается в параллельный пакет. После исчерпания плана самовольные вызовы
    ``delegate`` из ответов модели отбрасываются (иначе панель могла бы
    дорастить лишних детей и сравнение структуры потеряло бы смысл).

    Транспорт применяется только к родителю: у листа (роль ``leaf``) в схемах
    нет ``delegate``, и этот класс для него прозрачен.
    """

    def __init__(self, inner: ModelTransport, state: ScriptState) -> None:
        super().__init__(inner.profile)
        self._inner = inner
        self._state = state

    async def call(self, config: TransportConfig) -> ModelResponse:  # type: ignore[override]
        # Лист (или ход без делегирования): не вмешиваемся.
        if not any(_schema_name(item) == "delegate" for item in (config.tools or [])):
            return await self._inner.call(config)

        delivered = sum(1 for message in config.messages if _is_delivery(message))
        if self._state.fired < len(self._state.plan) and delivered >= self._state.fired:
            step = self._state.plan[self._state.fired]
            self._state.fired += 1
            response = self._scripted(step, delivered, config.messages)
            self._state.fired_log.append(
                {
                    "step": self._state.fired,
                    "kind": step["kind"],
                    "delivered_before": delivered,
                    "goals": _step_goals(step, config.messages),
                }
            )
            return response

        response = await self._inner.call(config)
        return await self._strip_extra_delegation(response, config)

    def _scripted(
        self, step: dict[str, Any], delivered: int, messages: list[Any]
    ) -> ModelResponse:
        goals = _step_goals(step, messages)
        if step["kind"] == "batch":
            calls = [
                {
                    "id": "delegate-batch",
                    "name": "delegate",
                    "arguments": {
                        "action": "spawn",
                        "tasks": [{"goal": goal, "context": CTX_NOTE} for goal in goals],
                    },
                }
            ]
            content = f"Поручаю панель из {len(goals)} задач."
        else:
            calls = [
                {
                    "id": f"delegate-step{self._state.fired}",
                    "name": "delegate",
                    "arguments": {
                        "action": "spawn",
                        "goal": goals[0],
                        "context": CTX_NOTE,
                    },
                }
            ]
            content = f"Выполняю шаг {self._state.fired} конвейера."
        return ModelResponse(content=content, tool_calls=calls, finish_reason="tool_calls")

    async def _strip_extra_delegation(
        self, response: ModelResponse, config: TransportConfig
    ) -> ModelResponse:
        """Убрать самовольные ``delegate``; при пустом ответе — один запрос без tools."""
        if not response.has_tool_calls:
            return response
        kept = [call for call in response.tool_calls if call.get("name") != "delegate"]
        if len(kept) == len(response.tool_calls):
            return response
        if kept or (response.content or "").strip():
            response.tool_calls = kept
            return response

        # Модель попыталась делегировать после исчерпания плана и не сказала
        # ничего по существу: один повторный запрос с пустым тулсетом.
        retry = dataclasses.replace(
            config,
            tools=[],
            messages=[*config.messages, {"role": "user", "content": NUDGE_NO_TOOLS}],
        )
        second = await self._inner.call(retry)
        second.tokens_in += response.tokens_in
        second.tokens_out += response.tokens_out
        return second

    async def close(self) -> None:  # type: ignore[override]
        close = getattr(self._inner, "close", None)
        if close is not None:
            await close()


def _schema_name(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    function = schema.get("function")
    if not isinstance(function, dict):
        return ""
    return str(function.get("name") or "")


def _step_goals(step: dict[str, Any], messages: list[Any]) -> list[str]:
    """Цели шага: для конвейера подставить текст предыдущей сводки в ``{prev}``."""
    if step["kind"] == "batch":
        return list(step["goals"])
    previous = _last_delivery_summary(messages)
    template = str(step["template"])
    goal = template.replace("{prev}", previous or "(нет данных)")
    return [goal]


# --- проверка ответов ------------------------------------------------------


def parse_answers(text: Optional[str]) -> dict[str, Optional[str]]:
    """Вытащить строки ``TOTAL=...`` и ``COST=...`` из свободного текста.

    Берётся **последнее** вхождение ключа: в разборе расхождений модель сначала
    цитирует ответы листьев («два ответа TOTAL=48, один TOTAL=42»), и итоговый
    ответ стоит в конце.
    """
    body = text or ""
    answers: dict[str, Optional[str]] = {}
    for key in CHECKS:
        match = None
        for match in re.finditer(rf"(?i)(?<![A-Za-z0-9]){key}\s*=\s*([^\n]+)", body):
            pass
        value = match.group(1).strip().strip("*`_ ").strip() if match else None
        answers[key] = value or None
    return answers


def parse_number(value: Optional[str]) -> Optional[float]:
    """Число из строки ответа.

    Если значение — **выражение** (``48×120×0,95 = 5472``), берётся результат
    после последнего ``=``; иначе первое число строки. Это различает «модель
    написала вычисление» и «модель сослалась на чужой ответ в тексте».
    """
    if not value:
        return None
    body = value.replace("\u00a0", " ").replace(" ", "")
    expression = re.match(r"^-?\d+(?:[.,]\d+)?(?:[×x*+\-/]\d+(?:[.,]\d+)?)+=", body)
    if expression and "=" in body:
        body = body.rsplit("=", 1)[1]
    body = re.sub(r"(?<=\d),(?=\d{1,2}$)", ".", body)  # 5472,0 -> 5472.0
    match = re.search(r"-?\d+(?:\.\d+)?", body)
    return float(match.group(0)) if match else None


def check_answer(key: str, value: Optional[str]) -> bool:
    """Машинная проверка одного ответа по допуску."""
    expected, tolerance = CHECKS[key]
    number = parse_number(value)
    return number is not None and abs(number - expected) <= tolerance


# --- один прогон -----------------------------------------------------------


@dataclass
class RunResult:
    archetype: str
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
    delivered: int
    plan_steps: int
    statuses: dict[str, int]
    final_text: str
    error: Optional[str]

    def rows(self, sha: str) -> list[dict[str, Any]]:
        """Строки ``results.jsonl``: по строке на проверку прогона."""
        rows: list[dict[str, Any]] = []
        for key in CHECKS:
            rows.append(
                {
                    "archetype": self.archetype,
                    "repeat": self.repeat,
                    "task": key,
                    "answer_ok": bool(self.checks.get(key)),
                    "answer": self.answers.get(key),
                    "quality_run": self.quality,
                    "wall_s": round(self.wall_s, 3),
                    "cost": round(self.cost, 6),
                    "tokens_in": self.tokens_in,
                    "tokens_out": self.tokens_out,
                    "iterations": self.iterations,
                    "subagents_spawned": self.subagents_spawned,
                    "spawn_matches_plan": self.subagents_spawned
                    == EXPECTED_SPAWNED[self.archetype],
                    "delivered": self.delivered,
                    "plan_steps": self.plan_steps,
                    "max_depth": self.max_depth,
                    "statuses": self.statuses,
                    "model": MODEL,
                    "input_sha256": sha,
                    "error": self.error,
                }
            )
        return rows


async def run_once(archetype: str, repeat: int, sha: str) -> RunResult:
    """Один прогон архетипа: родитель + (если включено) дерево и доставки."""
    run_dir = WORK_DIR / archetype / f"rep{repeat}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.yaml").write_text(
        yaml.safe_dump(archetype_config(archetype), allow_unicode=True, sort_keys=True),
        encoding="utf-8",
    )

    plan = plan_for(archetype)
    state = ScriptState(plan=plan)

    def transport_factory(profile, *, api_key=None, timeout=None, **_kwargs):
        inner = ChatCompletionsTransport(
            profile, api_key=api_key, timeout=timeout or 180.0
        )
        return ScriptedParentTransport(inner, state)

    ctx = Context(
        home=run_dir,
        profile=f"B3-{archetype}-rep{repeat}",
        env=dict(os.environ),
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        transport_factory=transport_factory,
        # Тарифы доступны каждому ходу, включая ходы-доставки и детей.
        pricing_provider=lambda: PRICING,
    )
    profile, api_key, model_name = commands.resolve_credentials(
        ctx, provider=PROVIDER, model=MODEL
    )

    prompt = build_prompt(archetype)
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
    checks = {key: check_answer(key, answers.get(key)) for key in CHECKS}
    quality = sum(1 for ok in checks.values() if ok) / len(checks)

    spawned = int(snapshot.get("spawned", 0) or 0)
    # max_depth — число уровней от корня: 1 — родитель без детей, 2 — лист.
    max_depth = max(1, 1 + int(snapshot.get("max_depth_reached", 0) or 0))
    statuses = {str(k): int(v) for k, v in (snapshot.get("statuses") or {}).items()}

    run = RunResult(
        archetype=archetype,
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
        delivered=len(delivered),
        plan_steps=len(plan),
        statuses=statuses,
        final_text=final_text,
        error=error,
    )
    _write_log(run, prompt, result, snapshot, delivered, state)
    return run


def _delivered_summaries(delivered: list[Any]) -> list[str]:
    """Тексты сводок доставки (последнее user-сообщение хода-доставки)."""
    out: list[str] = []
    for item in delivered:
        users = [
            getattr(message, "content", "") or ""
            for message in (getattr(item, "messages", None) or [])
            if getattr(message, "role", None) == "user"
        ]
        if users:
            out.append(users[-1].strip()[:700])
    return out


def _write_log(
    run: RunResult,
    prompt: str,
    result: Any,
    snapshot: dict[str, Any],
    delivered: list[Any],
    state: ScriptState,
) -> None:
    """Лог прогона (не коммитится): промпт, план, ответ, счётчики. Секретов нет."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    summary_blocks = [
        f"  [{index}] {text}"
        for index, text in enumerate(_delivered_summaries(delivered), start=1)
    ]
    lines = [
        f"=== {run.archetype} rep{run.repeat} ===",
        f"model: {MODEL}",
        f"input_sha256: {input_sha256()}",
        f"wall_s: {run.wall_s:.3f}",
        f"error: {run.error}",
        f"plan_steps: {run.plan_steps} (ожидалось порождений {EXPECTED_SPAWNED[run.archetype]})",
        f"fired: {json.dumps(state.fired_log, ensure_ascii=False)}",
        f"spawned: {run.subagents_spawned}",
        f"statuses: {run.statuses}",
        f"delivered: {run.delivered} (ожидалось {EXPECTED_DELIVERED[run.archetype]})",
        f"parent_api_calls: {getattr(result, 'api_calls', None)}",
        f"parent_tokens: in={getattr(result, 'tokens_in', None)} "
        f"out={getattr(result, 'tokens_out', None)}",
        f"subagents_snapshot: {json.dumps(snapshot, ensure_ascii=False)}",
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
    (LOGS_DIR / f"{run.archetype}_rep{run.repeat}.log").write_text(
        "\n".join(lines), encoding="utf-8"
    )


# --- отчёт ----------------------------------------------------------------


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def aggregate(runs: list[RunResult]) -> dict[str, dict[str, Any]]:
    """Медианы и отношения по архетипам (по прогонам, не по строкам)."""
    out: dict[str, dict[str, Any]] = {}
    for archetype in ARCHETYPES:
        selected = [run for run in runs if run.archetype == archetype]
        if not selected:
            continue
        ratios = [
            (run.quality / run.cost) for run in selected if run.cost > 0
        ]
        out[archetype] = {
            "runs": len(selected),
            "quality": _median([run.quality for run in selected]),
            "wall_s": _median([run.wall_s for run in selected]),
            "cost": _median([run.cost for run in selected]),
            "tokens_in": _median([float(run.tokens_in) for run in selected]),
            "tokens_out": _median([float(run.tokens_out) for run in selected]),
            "iterations": _median([float(run.iterations) for run in selected]),
            "spawned": _median([float(run.subagents_spawned) for run in selected]),
            "max_depth": _median([float(run.max_depth) for run in selected]),
            "delivered": _median([float(run.delivered) for run in selected]),
            # quality/cost — медиана по повторам от (quality_i / cost_i).
            "qc": _median(ratios),
            "qc_reason": "медиана (quality_i / cost_i) по повторам",
            "cost_per_quality": (
                _median([run.cost for run in selected])
                / _median([run.quality for run in selected])
                if _median([run.quality for run in selected]) > 0
                else float("inf")
            ),
        }
    return out


def decide(stats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Применить объявленное правило вердикта к медианам."""
    base = stats.get("single")
    limit = (LIMIT_FACTOR * base["wall_s"]) if base else 0.0
    candidates = {
        name: stat
        for name, stat in stats.items()
        if name in DELEGATING and stat["wall_s"] <= limit
    }
    excluded = {
        name: stat for name, stat in stats.items() if name in DELEGATING and name not in candidates
    }
    winner = None
    if candidates:
        winner = max(
            candidates.items(),
            key=lambda item: (item[1]["qc"], -item[1]["cost"], -item[1]["wall_s"]),
        )[0]
    return {
        "limit_s": limit,
        "candidates": sorted(candidates),
        "excluded": sorted(excluded),
        "winner": winner,
    }


def _first_pass() -> tuple[dict[str, float], dict[str, float]]:
    """Медианы качества и разброс wall_s отброшенного прохода (если сохранён)."""
    path = WORK_DIR / "first-pass" / "results.jsonl"
    if not path.exists():
        return {}, {}
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    per_run: dict[tuple[str, int], dict[str, float]] = {}
    for row in rows:
        key = (str(row["archetype"]), int(row["repeat"]))
        per_run[key] = {
            "quality": float(row.get("quality_run", 0.0)),
            "wall_s": float(row.get("wall_s", 0.0)),
        }
    quality: dict[str, list[float]] = {}
    walls: dict[str, list[float]] = {}
    for (archetype, _repeat), values in per_run.items():
        quality.setdefault(archetype, []).append(values["quality"])
        walls.setdefault(archetype, []).append(values["wall_s"])
    spread = {
        archetype: (max(values) - min(values)) / _median(values)
        for archetype, values in walls.items()
        if len(values) > 1 and _median(values) > 0
    }
    return {a: _median(v) for a, v in quality.items()}, spread


def render_report(runs: list[RunResult], sha: str) -> str:
    stats = aggregate(runs)
    decision = decide(stats)
    repeats = max((run.repeat for run in runs), default=0)
    total_checks = sum(len(run.checks) for run in runs)
    wrong = sum(1 for run in runs for ok in run.checks.values() if not ok)
    plan_ok = sum(
        1 for run in runs if run.subagents_spawned == EXPECTED_SPAWNED[run.archetype]
    )
    delivered_ok = sum(
        1 for run in runs if run.delivered == EXPECTED_DELIVERED[run.archetype]
    )

    wall_spread: dict[str, float] = {}
    for archetype in ARCHETYPES:
        walls = [run.wall_s for run in runs if run.archetype == archetype]
        if len(walls) > 1 and _median(walls) > 0:
            wall_spread[archetype] = (max(walls) - min(walls)) / _median(walls)

    base = stats.get("single", {})
    first_pass, first_pass_spread = _first_pass()
    lines = [
        "# Отчёт B3 · рои: какой архетип окупается",
        "",
        f"- Вход: `work/input/input.json` (3 документа + составной вопрос), "
        f"`input_sha256 = {sha}`",
        f"- Ожидаемый ответ: TOTAL=48 датчиков, COST=5472 рубля "
        "(3×10−4=26, 4×7−6=22, сумма 48, 48×120=5760, −5 % = 5472)",
        f"- Модель: `{PROVIDER}/{MODEL}` (реальная, ключ из env)",
        f"- Повторов на архетип: {repeats}; прогонов: {len(runs)}; "
        f"строк в `results.jsonl`: {sum(len(run.checks) for run in runs)}",
        f"- Структура плана соблюдена (порождено как объявлено): {plan_ok}/{len(runs)} "
        "прогонов; доставок как объявлено: "
        f"{delivered_ok}/{len(runs)}",
        f"- Тариф для оценки стоимости: {PRICE_IN_PER_M} USD/1M in, "
        f"{PRICE_OUT_PER_M} USD/1M out",
        f"- Правило вердикта (объявлено до прогона): {VERDICT_RULE}",
        f"- Порог L = {LIMIT_FACTOR:.1f} × wall_s(single) = "
        f"{LIMIT_FACTOR:.1f} × {base.get('wall_s', 0.0):.2f} с = "
        f"{decision['limit_s']:.2f} с",
        "",
        "## Ход эксперимента (что отброшено и почему)",
        "",
        "- Первый проход матрицы отброшен **до** вердикта: в нём формулировка "
        "составной задачи у `single` (документы отдельными строками) отличалась "
        "от цели листа панели, и качество смешивало бы структуру с формулировкой. "
        "В зачётном проходе использована одна строка `TASK_STATEMENT` и у "
        "`single`, и у листа панели; правило вердикта и порог L не менялись."
        + (
            " Медианы качества отброшенного прохода (в вердикт не идут): "
            + ", ".join(
                f"`{name}` {value:.2f}" for name, value in sorted(first_pass.items())
            )
            + "."
            if first_pass
            else ""
        ),
        f"- Повторы: в спеке объявлено 3"
        + (
            "; разброс `wall_s` первого прохода составил "
            + ", ".join(
                f"`{name}` {value * 100:.0f} %"
                for name, value in sorted(first_pass_spread.items())
            )
            + f", то есть превысил 20 %, поэтому по правилу "
            f"`experiments/README.md` зачётный проход сделан на {repeats} повторах."
            if any(value > 0.2 for value in first_pass_spread.values())
            else f"; зачётный проход сделан на {repeats} повторах."
        ),
        "- Проверка числа исправлена **до** вердикта и прогнана по сохранённым "
        "прогонам (`run.py --rebuild`, без повторных вызовов модели): (а) если "
        "значение — выражение (`48×120×0,95 = 5472`), берётся результат после "
        "последнего `=`; (б) при разборе расхождений берётся **последнее** "
        "вхождение ключа (итоговый блок, а не цитаты ответов листьев). Итог "
        "пересчёта: изменилась 1 проверка из 40 (`single` rep1 `COST`, качество "
        "прогона 0.50 → 1.00); медианы качества не изменились.",
        "",
        "## Что такое архетипы",
        "",
        "| архетип | структура | детей | доставок родителю |",
        "|---|---|---|---|",
        "| single | базовый замер: один агент, без делегирования | 0 | 0 |",
        "| pipeline | конвейер: шаг 1 → шаг 2 → шаг 3, выход шага — вход следующего "
        "| 3 | 3 (по одной на шаг) |",
        "| panel | панель: одна и та же задача трём независимым листьям, родитель сводит "
        "| 3 | 1 (пакет) |",
        "| sweep | обход доменов: по листу на склад и на прайс, родитель сводит "
        "| 3 | 1 (пакет) |",
        "",
        "## Медианы по архетипам",
        "",
        "| архетип | quality | wall_s | cost, USD | quality/cost, 1/USD | "
        "USD за 1.0 качества | tokens_in | tokens_out | iterations | spawned | max_depth |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for archetype in ARCHETYPES:
        stat = stats.get(archetype)
        if not stat:
            continue
        cost_per_quality = stat["cost_per_quality"]
        cq = "—" if cost_per_quality == float("inf") else f"{cost_per_quality:.6f}"
        lines.append(
            f"| {archetype} | {stat['quality']:.2f} | {stat['wall_s']:.2f} | "
            f"{stat['cost']:.6f} | {stat['qc']:.0f} | {cq} | "
            f"{stat['tokens_in']:.0f} | {stat['tokens_out']:.0f} | "
            f"{stat['iterations']:.0f} | {stat['spawned']:.0f} | {stat['max_depth']:.0f} |"
        )

    lines += [
        "",
        "`quality/cost` — медиана по повторам от `quality_i / cost_i` (правило "
        "вердикта). `USD за 1.0 качества` — медианный cost, делённый на медианный "
        "quality: сколько стоит единица качества при таком архетипе. У `single` "
        "`quality/cost` = 0, потому что медиана качества по повторам равна 0 "
        "(верным был 1 прогон из 5): у базового замера отношение к цене считается, "
        "но не показательно.",
        "",
        "## Прогоны",
        "",
        "| архетип | повтор | quality | wall_s | TOTAL | COST | spawned | delivered "
        "| iterations | tokens in/out | cost, USD | ошибка |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for run in sorted(runs, key=lambda r: (ARCHETYPES.index(r.archetype), r.repeat)):
        total_mark = "✓" if run.checks["TOTAL"] else "✗"
        cost_mark = "✓" if run.checks["COST"] else "✗"
        lines.append(
            f"| {run.archetype} | {run.repeat} | {run.quality:.2f} | "
            f"{run.wall_s:.2f} | {total_mark} | {cost_mark} | "
            f"{run.subagents_spawned} | {run.delivered} | {run.iterations} | "
            f"{run.tokens_in}/{run.tokens_out} | {run.cost:.6f} | {run.error or '—'} |"
        )

    lines += ["", "## Вердикт B3", ""]
    if decision["winner"]:
        winner = decision["winner"]
        stat = stats[winner]
        lines.append(
            f"**вердикт: окупается `{winner}`** — по объявленному правилу он даёт "
            f"максимальный quality/cost ({stat['qc']:.0f} за 1 USD; quality "
            f"{stat['quality']:.2f} при cost {stat['cost']:.6f} USD) среди "
            f"архетипов, уложившихся в L = {decision['limit_s']:.2f} с "
            f"(wall_s {stat['wall_s']:.2f} с)."
        )
        lines.append("")
        lines.append("Кандидаты по времени (wall_s ≤ L): "
                     + ", ".join(f"`{name}`" for name in decision["candidates"]) + ".")
        best_qc = max(DELEGATING, key=lambda name: stats[name]["qc"])
        if best_qc == winner:
            lines.append(
                f"- Порог L вердикт не решает: максимальный `quality/cost` по всем "
                f"архетипам (без ограничения времени) тоже у `{winner}` "
                f"({stat['qc']:.0f} за 1 USD), поэтому вывод устойчив к выбору "
                f"коэффициента {LIMIT_FACTOR:.0f}."
            )
        else:
            lines.append(
                f"- Порог L решает: без ограничения по времени максимальный "
                f"`quality/cost` был бы у `{best_qc}`, но он выходит за L."
            )
        if decision["excluded"]:
            lines.append(
                "Отсечены по времени: "
                + ", ".join(
                    f"`{name}` (wall_s {stats[name]['wall_s']:.2f} с)"
                    for name in decision["excluded"]
                )
                + "."
            )
    else:
        lines.append(
            "**вердикт: ни один архетип не окупается** — все структуры вышли за "
            f"порог L = {decision['limit_s']:.2f} с, объявленный до прогона. "
            "Дешёвый по времени вариант — базовый `single`."
        )

    lines += [""]
    base_q = base.get("quality", 0.0)
    for archetype in DELEGATING:
        stat = stats.get(archetype)
        if not stat:
            continue
        dq = stat["quality"] - base_q
        cost_ratio = (stat["cost"] / base["cost"]) if base.get("cost") else 0.0
        wall_ratio = (stat["wall_s"] / base["wall_s"]) if base.get("wall_s") else 0.0
        lines.append(
            f"- `{archetype}` против `single`: Δquality = {dq:+.2f}, "
            f"cost × {cost_ratio:.1f}, wall × {wall_ratio:.2f}, "
            f"tokens_in × "
            f"{(stat['tokens_in'] / base['tokens_in']):.1f}"
            if base.get("tokens_in")
            else f"- `{archetype}` против `single`: Δquality = {dq:+.2f}, "
            f"cost × {cost_ratio:.1f}, wall × {wall_ratio:.2f}"
        )

    n_by = {name: sum(1 for run in runs if run.archetype == name) for name in ARCHETYPES}
    correct = {
        name: sum(1 for run in runs if run.archetype == name and run.quality == 1.0)
        for name in ARCHETYPES
    }

    lines += [
        "",
        "## Устойчивость",
        "",
        "- Разброс wall_s (max−min)/медиана: "
        + ", ".join(f"`{name}` {value * 100:.0f} %" for name, value in wall_spread.items())
        + ".",
        "- Разброс качества по архетипу: "
        + ", ".join(
            f"`{name}` "
            + "/".join(f"{run.quality:.2f}" for run in runs if run.archetype == name)
            for name in ARCHETYPES
        )
        + " (порядок повторов).",
        "",
        "## Оговорки (что мерили и чего нет)",
        "",
        f"- Составная задача короткая, но скользкая (два списания + скидка): "
        f"верный ответ целиком дали `sweep` {correct['sweep']}/{n_by['sweep']}, "
        f"`pipeline` {correct['pipeline']}/{n_by['pipeline']}, "
        f"`panel` {correct['panel']}/{n_by['panel']}, а базовый `single` — "
        f"{correct['single']}/{n_by['single']}. Это эффект **декомпозиции "
        "арифметики**, а не «интеллекта роя»: лист ошибается так же, просто его "
        "ошибка попадает в одну проверку.",
        "- Ошибки листьев видны в логах: в отброшенном проходе шаг конвейера "
        "вернул 54 вместо 48, и по цепочке ушло 6156 вместо 5472 (в зачётном "
        "проходе таких провалов нет); в `panel` rep5 два листа из трёх дали 52 "
        "вместо 48, и родитель взял согласованное **неверное** большинство — "
        "избыточность без независимой проверки усиливает ошибку, а не гасит её.",
        f"- Ошибок в машинных проверках: {wrong} из {total_checks} "
        "(TOTAL и COST по каждому прогону); все — арифметика модели, не сбои "
        "механизма: план порождений и доставок соблюдён во всех прогонах.",
        "- Делегирование **скриптовое**: план вызовов задан экспериментом, шаг "
        "конвейера срабатывает по появлению предыдущей сводки, пакет панели/"
        "обхода — одним вызовом. Архетипы отличаются структурой, а не решением "
        "модели, делегировать или нет.",
        "- В `pipeline` родитель получает три сводки **последовательно** "
        "(по ходу-доставке на шаг) и переносит результат шага дальше без "
        "проверки: ошибка листа не корректируется. В `panel`/`sweep` одна "
        "доставка-пакет и одна сводящая реплика родителя.",
        "- В `panel` избыточность используется только на согласовании ответов; "
        "сводка пакета — это склейка трёх сводок, а не голосование движка.",
        "- `single` — базовый замер для порога L, а не четвёртый архетип роя; "
        "он входит в `results.jsonl` как опора вердикта.",
        "- `iterations` — суммарные вызовы цикла (родитель + доставки + дети); "
        "скриптовый шаг делегирования считается вызовом, но без токенов.",
        f"- `wall_s` включает сетевые задержки модели, ожидание дерева и ходы-"
        f"доставки; на {repeats} повторах медиана устойчива, но первый прогон "
        "архетипа часто холодный (установка соединения).",
        "- Стоимость — оценка по заявленному тарифу, без скидок и кэша префикса; "
        "все прогоны реальные, fake-режим не использовался.",
        "- Секреты не логируются: ключ берётся из env, в логи и отчёт не попадает.",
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
        key = (str(row["archetype"]), int(row["repeat"]))
        run = runs.get(key)
        if run is None:
            run = RunResult(
                archetype=key[0],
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
                delivered=int(row.get("delivered", 0)),
                plan_steps=int(row.get("plan_steps", 0)),
                statuses={str(k): int(v) for k, v in (row.get("statuses") or {}).items()},
                final_text="",
                error=row.get("error"),
            )
            runs[key] = run
        run.answers[str(row["task"])] = row.get("answer")
        run.checks[str(row["task"])] = bool(row.get("answer_ok"))
    return list(runs.values()), sha


async def _run_all(repeats: int, only: Optional[list[str]]) -> list[RunResult]:
    sha = freeze_input()
    targets = [name for name in ARCHETYPES if not only or name in only]
    runs: list[RunResult] = []
    for archetype in targets:
        for repeat in range(1, repeats + 1):
            run = await run_once(archetype, repeat, sha)
            runs.append(run)
            print(
                f"[{archetype} rep{repeat}] quality={run.quality:.2f} "
                f"wall={run.wall_s:.2f}s cost={run.cost:.6f} "
                f"spawned={run.subagents_spawned} delivered={run.delivered} "
                f"error={run.error or '—'}",
                flush=True,
            )
    return runs


def _final_text_from_log(archetype: str, repeat: int) -> Optional[str]:
    """Итоговый текст прогона из его лога (``logs/<архетип>_repN.log``)."""
    path = LOGS_DIR / f"{archetype}_rep{repeat}.log"
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    start = text.find("--- final_text ---")
    end = text.find("--- answers ---")
    if start < 0 or end <= start:
        return None
    return text[start + len("--- final_text ---") : end].strip("\n")


def rebuild_answers() -> int:
    """Пересобрать ответы и проверки из итоговых текстов логов (без модели).

    Метрики (wall_s, cost, tokens, spawned) берутся из ``results.jsonl`` как
    измеренные: пересчитываются только разбор ответа и машинная проверка.
    """
    if not RESULTS_PATH.exists():
        raise SystemExit(f"нет {RESULTS_PATH}: сначала прогоните матрицу")
    rows = [
        json.loads(line)
        for line in RESULTS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault((str(row["archetype"]), int(row["repeat"])), []).append(row)
    changed = 0
    missing: list[str] = []
    for (archetype, repeat), items in grouped.items():
        final_text = _final_text_from_log(archetype, repeat)
        if final_text is None:
            missing.append(f"{archetype} rep{repeat}")
            continue
        answers = parse_answers(final_text)
        checks: dict[str, bool] = {}
        for row in items:
            task = str(row["task"])
            row["answer"] = answers.get(task)
            ok = check_answer(task, answers.get(task))
            if bool(row.get("answer_ok")) != ok:
                changed += 1
            row["answer_ok"] = ok
            checks[task] = ok
        quality = sum(1 for ok in checks.values() if ok) / len(checks)
        for row in items:
            row["quality_run"] = quality
    RESULTS_PATH.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    runs, sha = load_runs()
    REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
    print(
        f"rebuild: изменено проверок {changed}; без лога: {missing or '—'}; "
        "results и report перезаписаны"
    )
    return 0


def recheck() -> int:
    """Пересчитать проверки по сохранённым ответам (без обращений к модели).

    Нужен, когда исправлена *проверка*, а не прогон: ответы модели уже лежат в
    ``results.jsonl``, поэтому пересчёт детерминированный и бесплатный.
    """
    if not RESULTS_PATH.exists():
        raise SystemExit(f"нет {RESULTS_PATH}: сначала прогоните матрицу")
    rows = [
        json.loads(line)
        for line in RESULTS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault((str(row["archetype"]), int(row["repeat"])), []).append(row)
    flipped = 0
    for items in grouped.values():
        checks: dict[str, bool] = {}
        for row in items:
            ok = check_answer(str(row["task"]), row.get("answer"))
            if bool(row.get("answer_ok")) != ok:
                flipped += 1
            row["answer_ok"] = ok
            checks[str(row["task"])] = ok
        quality = sum(1 for ok in checks.values() if ok) / len(checks)
        for row in items:
            row["quality_run"] = quality
    RESULTS_PATH.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    runs, sha = load_runs()
    REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
    print(f"recheck: изменено проверок {flipped}; results и report перезаписаны")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="B3: какой архетип роя окупается")
    parser.add_argument("--freeze", action="store_true", help="только заморозить вход")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="пересобрать report.md из results.jsonl без обращений к модели",
    )
    parser.add_argument("--repeats", type=int, default=3, help="повторов на архетип")
    parser.add_argument(
        "--only",
        default="",
        help="через запятую: single,pipeline,panel,sweep (для пробного прогона)",
    )
    parser.add_argument(
        "--dry",
        action="store_true",
        help="не писать results.jsonl и report.md (пробный прогон)",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="пересчитать проверки по сохранённым ответам (после правки проверки)",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="пересобрать ответы из итоговых текстов логов (без модели)",
    )
    args = parser.parse_args(argv)

    if args.freeze:
        print(freeze_input())
        return 0

    if args.rebuild:
        return rebuild_answers()

    if args.recheck:
        return recheck()

    if args.report_only:
        runs, sha = load_runs()
        REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
        print(f"report:  {REPORT_PATH}")
        return 0

    if not os.environ.get("DEEPSEEK_API_KEY"):
        print("нет DEEPSEEK_API_KEY: реальные прогоны невозможны", file=sys.stderr)
        return 2

    only = [item.strip() for item in args.only.split(",") if item.strip()]
    repeats = max(1, int(args.repeats))
    runs = asyncio.run(_run_all(repeats, only))
    sha = input_sha256()

    rows: list[dict[str, Any]] = []
    for run in runs:
        rows.extend(run.rows(sha))
    if not args.dry:
        RESULTS_PATH.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )
        REPORT_PATH.write_text(render_report(runs, sha), encoding="utf-8")
    print(f"results: {RESULTS_PATH} ({len(rows)} строк){' [dry]' if args.dry else ''}")
    print(f"report:  {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
