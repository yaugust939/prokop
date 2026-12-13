# graph Specification

## Purpose

Граф процесса — способ описать работу агента кодом и исполнить её предсказуемо:
Python-DSL (`step`, `fan_out`, `when`, `wait`, `loop`) с зависимостями `needs`,
стабильный `structure_hash`, валидатор с 15 кодами и путём узла, раннер с
топологическим порядком и fail-closed, durable-пауза `wait` поверх гейтов с
продолжением `resume`, CLI `graph validate|run|resume|show`. Поверх этого DSL
собраны рои вехи M4: `sweep-domains` (13 хостов реестра доменов) и
`legal-deadlines` (сроки картотеки `DL`) — read-only прогоны с машинным учётом
детей, глубины и стоимости, независимой проверкой отчёта и гейтом на запись.

## Requirements
### Requirement: DSL графа

Пакет `prokop.graph` SHALL предоставлять конструкторы узлов `step(name, goal,
role, context, context_from, timeout)`, `fan_out(name, branches, limit)`,
`when(name, pred, then, else_)`, `wait(name, attention, reason)`,
`loop(name, body, until, until_bash, max_iterations)`, каждый из которых SHALL
возвращать неизменяемый узел (`dataclass(frozen=True)`) и SHALL NOT иметь
побочных эффектов. `needs=None` SHALL означать зависимость от предыдущего
объявленного узла того же списка (для первого узла ветки — от контейнера,
для первого узла графа — без зависимостей); `needs=()` SHALL означать
независимый корень.

#### Scenario: Линейный граф связывается по объявлению
- **WHEN** в граф добавлены три шага без явных `needs`
- **THEN** второй шаг зависит от первого, третий — от второго, а первый не имеет зависимостей

#### Scenario: Ветки не зависят друг от друга
- **WHEN** `fan_out` объявлен с двумя ветками по нескольку шагов
- **THEN** первый шаг каждой ветки зависит от `fan_out`, а шаги внутри ветки — от предыдущего шага своей ветки

#### Scenario: Лимит параллелизма проверяется при сборке
- **WHEN** у `fan_out` указан `limit` вне диапазона 1..8
- **THEN** конструктор поднимает `ValueError`, и граф не собирается

### Requirement: Структурный хеш графа

`Graph.structure_hash()` SHALL возвращать sha256 канонического JSON
(сортированные ключи, без пробелов) от имени графа, `max_steps` и узлов с
зависимостями; таймстампы и текст описания SHALL NOT влиять на хеш. Вложенные
контейнеры SHALL входить в хеш, а предикаты-функции SHALL представляться
детерминированным отпечатком: имя, байткод, стабильно закодированные константы
и имена (`co_names`), без адресов объектов.

#### Scenario: Один граф — один хеш
- **WHEN** один и тот же граф собран дважды, в том числе в разных процессах
- **THEN** `structure_hash()` совпадает

#### Scenario: Разные предикаты — разный хеш
- **WHEN** два графа отличаются только функцией-предикатом (`check_a` и `check_b`)
- **THEN** `structure_hash()` отличается, в том числе между процессами

#### Scenario: Изменение структуры меняет хеш
- **WHEN** у шага изменена цель, зависимости, лимит ветвления или `max_steps`
- **THEN** `structure_hash()` отличается

### Requirement: Валидатор

`prokop.graph.validate.validate(graph)` SHALL возвращать список `Issue(code,
path, message)` до запуска графа и SHALL использовать ровно коды `dup_id`,
`bad_id`, `unknown_need`, `self_need`, `cycle`, `unreachable`,
`orphan_context_from`, `fan_out_limit`, `fan_out_empty_branch`,
`loop_needs_condition`, `loop_bounds`, `nested_loop`, `wait_in_fan_out`,
`wait_in_loop`, `max_steps_too_small`. Для `cycle` поле `path` SHALL содержать
путь цикла. `run` и `resume` SHALL проверять граф первым делом и SHALL NOT
исполнять ни одного шага некорректного графа.

#### Scenario: Цикл зависимостей
- **WHEN** шаг `a` зависит от `b`, а `b` — от `a`
- **THEN** замечание `cycle` с путём `a -> b -> a`, код возврата CLI `1`

#### Scenario: Чужой корень
- **WHEN** в графе есть узел с `needs=()`, объявленный после первого узла
- **THEN** замечание `unreachable` с путём до этого узла

#### Scenario: Вложенный цикл
- **WHEN** `loop` объявлен внутри тела другого `loop`
- **THEN** замечание `nested_loop`

#### Scenario: Пауза в ветке
- **WHEN** `wait` объявлен внутри ветки `fan_out`
- **THEN** замечание `wait_in_fan_out`

#### Scenario: Пауза в теле цикла
- **WHEN** `wait` объявлен внутри тела `loop` (напрямую или через контейнер)
- **THEN** замечание `wait_in_loop`, граф не проходит `validate`

### Requirement: Исполнение графа

`GraphRunner` SHALL исполнять узлы верхнего уровня в топологическом порядке
(алгоритм Кана, тай-брейк по индексу объявления), последовательно и
fail-closed: первый узел в статусе `failed` SHALL останавливать граф, а
последующие узлы SHALL NOT исполняться. Шаг SHALL исполняться через
`runtime.engine.delegate` с ожиданием сводки **своего** `subagent_id`.
`fan_out` SHALL запускать ветки параллельно под общим ограничением
`min(node.limit, config.subagents.max_children)`, SHALL использовать **один
семафор на прогон** (вложенный `fan_out` не поднимает пик детей выше потолка)
и SHALL сохранять порядок веток и результатов. `max_steps` SHALL считаться по
фактически исполненным шагам (каждая итерация цикла тратит лимит). Runtime
SHALL создаваться лениво на первом шаге; граф без шагов SHALL исполняться без
модели.

#### Scenario: Порядок шагов
- **WHEN** граф содержит цепочку шагов
- **THEN** делегирования идут в порядке зависимостей, а не в порядке файла

#### Scenario: Пик параллелизма
- **WHEN** у `fan_out` `limit=2`, а `subagents.max_children=4`
- **THEN** одновременно исполняется не более двух детей

#### Scenario: Потолок детей важнее узла
- **WHEN** у `fan_out` `limit=4`, а `subagents.max_children=1`
- **THEN** одновременно исполняется ровно один ребёнок

#### Scenario: Первый сбой останавливает граф
- **WHEN** второй шаг завершился `failed`
- **THEN** третий шаг не делегируется, статус графа `failed`, код возврата `1`

#### Scenario: Лимит шагов по факту
- **WHEN** тело цикла исчерпало `max_steps`
- **THEN** следующий шаг получает `failed` с текстом про `max_steps`, граф остановлен

#### Scenario: Бюджет дерева исчерпан
- **WHEN** движок отклоняет порождение из-за бюджета дерева
- **THEN** узел получает `failed` с сообщением «бюджет дерева исчерпан», граф остановлен

### Requirement: Условие и цикл

`when` SHALL вычислять предикат над `GraphContext` (строка или функция) и
исполнять ветку `then` или `else_`; исключение в предикате SHALL давать узел
`failed` и остановку графа. `loop` SHALL исполнять тело цепочкой до
`until(ctx) == true` или `until_bash` с кодом возврата `0`; исчерпание
`max_iterations` SHALL давать `failed` с кодом `loop.exhausted`. `until_bash`
SHALL исполняться по тем же правилам безопасности, что `run_command`: решение
политики пишется в журнал безопасности, `DENY` и `ASK` SHALL NOT исполнять
команду, а SHALL давать узел `failed` с причиной; сбой сборки команды
(``parse_argv``/``resolve_cwd``) SHALL также давать узел `failed` с внятным
текстом, а не «условие ложно».

#### Scenario: Предикат выбирает ветку
- **WHEN** предикат `when` истинен
- **THEN** исполняется ветка `then`, ветка `else_` не исполняется

#### Scenario: Условие оболочки выполнено
- **WHEN** `until_bash` возвращает код `0` после второй итерации
- **THEN** цикл завершается `done` с числом итераций `2`

#### Scenario: Итерации исчерпаны
- **WHEN** условие цикла не выполнено за `max_iterations`
- **THEN** узел `failed`, ошибка `loop.exhausted`

#### Scenario: Команда условия запрещена политикой
- **WHEN** `until_bash` содержит команду, которую политика запрещает
- **THEN** команда не исполняется, узел `failed` с причиной, решение `deny` записано в аудит

#### Scenario: Команда условия требует подтверждения
- **WHEN** `until_bash` содержит опасную команду (решение `ask`)
- **THEN** команда не исполняется, узел `failed` с текстом про подтверждение

#### Scenario: Команда условия не собирается
- **WHEN** `until_bash` содержит shell-метасимвол и не разбирается в argv
- **THEN** узел `failed` с текстом «условие не собирается», цикл не крутится до `loop.exhausted`

#### Scenario: Ошибка предиката
- **WHEN** предикат `when` поднимает исключение
- **THEN** узел `failed`, шаги после него не исполняются

### Requirement: Пауза `wait`

Узел `wait` SHALL создавать гейт `GateStore.create(turn_id=run_id,
tool_call_id="wait:<id>", tool_name="wait", trigger="attention")` и SHALL
возвращать прогон в статус `paused` с кодом возврата `3` и `gate_id`.
Повторный вход в тот же `wait` SHALL NOT создавать второй гейт. Ответ
`approved` SHALL продолжать исполнение, `denied` SHALL давать `status=denied`
и SHALL NOT исполнять шаги после паузы. Без хранилища гейтов `wait` SHALL
давать узел `failed`, а не зависать.

#### Scenario: Пауза
- **WHEN** граф дошёл до `wait`
- **THEN** статус `paused`, код возврата `3`, `gate_id` в выводе, шаги после паузы не исполнены

#### Scenario: Идемпотентность
- **WHEN** продолжение запущено повторно без ответа на гейт
- **THEN** гейт тот же, второго гейта в базе нет

#### Scenario: Отказ
- **WHEN** на гейт ответили `denied`
- **THEN** статус графа `denied`, шаги после `wait` не делегируются

### Requirement: Снимок состояния и резюме

Снимок прогона SHALL храниться в `turns.state["graph"]` через
`runs.state.save`/`load` и SHALL содержать статус, число шагов, завершённые
узлы, результаты, `gate_id`, `paused_at`, `structure_hash` и источник графа.
`resume` SHALL сверять `structure_hash` снимка с графом и SHALL отклонять
продолжение при расхождении (`ResumeRejected`), при отсутствии снимка и при
статусе, отличном от `paused`; отказ SHALL NOT менять снимок и гейт.
Продолжение SHALL NOT исполнять завершённые узлы повторно и SHALL переживать
перезапуск процесса.

#### Scenario: Продолжение после рестарта
- **WHEN** пауза создана одним процессом, гейт одобрен, продолжение запущено другим процессом
- **THEN** граф завершается `done`, шаг до паузы не делегируется повторно

#### Scenario: Изменённый граф
- **WHEN** продолжение запущено с графом, у которого другой `structure_hash`
- **THEN** отказ `ResumeRejected` с упоминанием `structure_hash`, снимок и гейт не изменены

#### Scenario: Завершённый прогон
- **WHEN** продолжение запущено для прогона в статусе `done`
- **THEN** отказ «граф не на паузе», код возврата `1`

### Requirement: CLI графа

CLI SHALL предоставлять команды `prokop graph validate <файл>`,
`prokop graph run <файл>`, `prokop graph resume <run_id> [файл]`,
`prokop graph show <run_id>` с флагом `--json`. `validate` SHALL выводить
`{ok, codes, issues}` и код `0` для корректного графа; при замечаниях — код
`1`. `run` и `resume` SHALL выводить `status`, `run_id`, `gate_id`, `steps`
и SHALL возвращать `0` при `done`, `3` при `paused`, `1` при
`failed`/`denied`. `show` SHALL печатать узлы и статусы из снимка.
`prokop turns resume` на граф-записи SHALL завершаться внятной ошибкой с
подсказкой `prokop graph resume <run_id>` и SHALL NOT падать трассировкой.

#### Scenario: Проверка файла
- **WHEN** выполнено `prokop --json graph validate bad_cycle.py`
- **THEN** JSON с `ok=false` и `codes=["cycle"]`, код возврата `1`

#### Scenario: Запуск до паузы
- **WHEN** выполнено `prokop graph run <файл с wait>`
- **THEN** код возврата `3`, в JSON `status="paused"`, `run_id`, `gate_id`

#### Scenario: Продолжение после ответа
- **WHEN** гейт одобрен и выполнено `prokop graph resume <run_id>`
- **THEN** код возврата `0`, `status="done"`

#### Scenario: Показ прогона
- **WHEN** выполнено `prokop graph show <run_id>`
- **THEN** выводятся имя графа, статус, число шагов и узлы со статусами

#### Scenario: Чужая команда
- **WHEN** для граф-прогона выполнено `prokop turns resume <run_id>`
- **THEN** ошибка с подсказкой `prokop graph resume <run_id>`, код возврата `1`

