# Change: prokop-graph-m3

## Why

Агент умеет делегировать один шаг (`delegate`), но не умеет описать **работу
целиком**: «сначала план, потом две ветки параллельно, потом проверка, при
неудаче — правка до зелёного, и на спорном месте — пауза до человека». Сейчас
такая последовательность живёт в голове оператора и в промпте, а не в коде:
её нельзя проверить до запуска, нельзя приостановить на подтверждении и нельзя
продолжить после рестарта. M2 дал durable-паузу для **инструмента** (`gates`) и
журнал прогона (`runs`), но не для **плана** из шагов.

M3 добавляет граф шагов: декларативный Python-DSL, статический валидатор,
раннер с топологическим порядком и fail-closed, паузу `wait` поверх
`gates`/`turns.state` с резюме по `structure_hash` и CLI `prokop graph`.

## What Changes

- **DSL графа** (`prokop/graph/dsl.py`, `model.py`): `step`, `fan_out(branches,
  limit)`, `when(pred, then, else_)`, `wait(attention)`, `loop(body, until,
  until_bash, max_iterations)`; зависимости `needs` (по умолчанию — от
  предыдущего объявленного узла); узлы — `dataclass(frozen=True)`; структурный
  хеш `Graph.structure_hash()` = sha256 канонического JSON без таймстампов.
- **Валидатор** (`prokop/graph/validate.py`): 15 кодов ошибок
  (`dup_id`, `bad_id`, `unknown_need`, `self_need`, `cycle`, `unreachable`,
  `orphan_context_from`, `fan_out_limit`, `fan_out_empty_branch`,
  `loop_needs_condition`, `loop_bounds`, `nested_loop`, `wait_in_fan_out`,
  `wait_in_loop`, `max_steps_too_small`), путь узла и путь цикла; проверка до
  запуска.
- **Раннер** (`prokop/graph/runner.py`): порядок Кана с тай-брейком по индексу,
  последовательное исполнение, fail-closed (первый `failed` останавливает),
  `max_steps` по фактическим шагам, ленивый `runtime_factory`,
  `step` через `delegate` + ожидание конкретного `subagent_id`, `fan_out` под
  общим на прогон `Semaphore(min(limit, subagents.max_children))` с сохранением
  порядка веток, `when` с предикатом над `GraphContext`, `loop` с
  `until`/`until_bash` и `loop.exhausted`, `tree.exhausted` → узел `failed`;
  `until_bash` проходит политику и аудит, как `run_command`.
- **Пауза и резюме** (`prokop/graph/state.py`): узел `wait` создаёт гейт
  `wait:<id>` (`trigger="attention"`), процесс выходит с кодом `3`; снимок
  прогона — в `turns.state["graph"]` через `runs.state.save/load`
  (статус, шаги, завершённые узлы, результаты, гейт, `structure_hash`,
  источник графа); `resume` сверяет `structure_hash` и доигрывает план без
  повторного исполнения завершённых узлов; `approved` продолжает, `denied`
  даёт `status=denied` и останавливает граф.
- **CLI** (`prokop graph`): `validate <файл>`, `run <файл>`,
  `resume <прогон> [файл]`, `show <прогон>`; `--json`, код `3` на паузе;
  `turns resume` на граф-записи объясняет правильную команду вместо падения.
- **Тесты**: `tests/test_graph_{dsl,validate,runner,wait}.py`,
  `tests/test_cli_graph.py`, фикстуры `tests/fixtures/graph/*.py`,
  фейковый процесс `tests/fakes/graph_child.py`.

## Capabilities

### New Capabilities

- `graph`: декларация плана из шагов (DSL), статическая проверка, исполнение
  с лимитами и fail-closed, пауза человека (`wait`) и продолжение после
  рестарта (`resume`) по `structure_hash`, CLI графа.

### Modified Capabilities

Нет. `gates`, `runs`, `store`, `subagents` используются как есть (публичное
API): новых требований к ним M3 не вводит, CLI графа — часть новой
capability `graph`.

## Impact

- **Код:** новый пакет `src/prokop/graph/` (`model`, `dsl`, `validate`,
  `runner`, `state`); точечно `cli/commands.py` (команды `graph_*`, шов
  `Context.graph_runtime_factory`, защита `turns resume`) и `cli/main.py`
  (парсер и диспетчеризация `graph`). Запрещённые контуры (`loop`,
  `subagents`, `gates`, `tools`, `orchestrator`, `runs`, `config`, `store`,
  `bench`) не менялись.
- **Данные:** снимок графа живёт в `turns.state["graph"]` той же `state.db`;
  отдельной схемы M3 не заводит (схема остаётся v2 из 0.5.0).
- **Поведение:** граф исполняется только по явной команде `prokop graph run`;
  фоновых процессов, автостарта и изменения дефолтов M3 не добавляет.
- **Стоимость:** шаг графа — это `delegate`, то есть полноценный ход ребёнка.
  Расход ограничен `max_steps`, `fan_out.limit` и бюджетом дерева
  (`subagents.tree_*`), исчерпание дерева останавливает граф.
- **Документы:** `CHANGELOG.md` (0.6.0), `docs/PRODUCT_SPEC.md`,
  `docs/ROADMAP.md`, `docs/EVOLUTION.md`, `docs/GUIDE.md`, `README.md`,
  `docs/FAQ.md`, `docs/PARITY.md`.

## Non-Goals

- Не заменяем `delegate` и цикл хода: граф — надстройка, а не новый агент.
- Не вводим цикл в цикле: вложенный `loop` запрещён валидатором (`nested_loop`).
- Не разрешаем `wait` внутри ветки: `wait_in_fan_out` — ошибка, иначе пауза
  ветки блокирует весь `fan_out` без внятного владельца.
- Не разрешаем `wait` в теле цикла: `wait_in_loop` — ошибка. Тело цикла не
  помечается завершённым (итерации повторяются), поэтому резюме внутри `loop`
  исполнило бы шаги заново и могло исчерпать `max_steps`; пауза ставится между
  шагами графа, а цикл при необходимости дробится на явные шаги.
- Не строим UI/визуализатор графа: `graph show` печатает узлы и статусы.
- Не переносим графы в YAML/JSON: DSL — это Python, проверяемый тем же
  `pytest`, что и код.
- Не архивируем change до приёмки G4/интеграции: архив — за `интегратором`.
