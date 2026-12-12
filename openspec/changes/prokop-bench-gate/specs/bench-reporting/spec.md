# bench-reporting

Схема результатов, метрики (включая время и стоимость), автогенерация `RESULTS.md`, базовая линия и порог регрессии.

## MODIFIED Requirements

### Requirement: Схема записи результата

Каждый прогон SHALL записываться одной строкой в `results.jsonl` с версией схемы (`schema`) и полями: `run_id`, `agent`, `agent_version`, `task`, `category`, `rep`, `mode` (`single`, `cold-B`, `warm-A→B`), `pass`, `reasons`, `tampering`, `wall_s`, `iterations`, `tokens_in`, `tokens_out`, `tool_calls`, `cost`, `approvals`, `self_sufficiency`, `crash`, `timeout`. Недоступные метрики SHALL иметь значение `null`.

#### Scenario: Запись неполной метрики
- **WHEN** адаптер не получил число токенов
- **THEN** `tokens_in` и `tokens_out` равны `null`

#### Scenario: Версия схемы
- **WHEN** схема записи меняется несовместимо
- **THEN** поле `schema` увеличивается, а `bench report` отказывается смешивать записи разных версий без явного флага

#### Scenario: Самодостаточность в записи
- **WHEN** агент решил задачу без единого `approval_request` с решением `ask`
- **THEN** `approvals` равен 0, а `self_sufficiency` равен 1.0 (или `null`, если не измерялась)

### Requirement: Автогенерируемый RESULTS.md

`python -m bench report` SHALL формировать `RESULTS.md` с таблицей агентов × задач и отдельными разделами для hard, behavior и learn. Таблица SHALL содержать колонки `iterations`, `tokens`, `cost`, `approvals` и `self-sufficiency` там, где данные есть у агента, а отсутствующие значения SHALL показываться как `n/a`. Отчёт SHALL фильтроваться по `run_id`, чтобы не смешивать прогоны. Для каждого числа SHALL указываться k, версия агента и движок.

#### Scenario: Воспроизводимый заголовок
- **WHEN** формируется отчёт
- **THEN** заголовок содержит дату, ОС, git sha репозитория, `provider/model`, k и версии всех агентов

#### Scenario: Неполный прогон
- **WHEN** часть записей отсутствует (например, Hermes не запускался)
- **THEN** соответствующие ячейки пусты, а отчёт содержит пометку «прогон неполный»

#### Scenario: Фильтр по run_id
- **WHEN** в `results.jsonl` лежат записи двух прогонов, а указан `--run-id`
- **THEN** в отчёт попадают только строки выбранного `run_id`

#### Scenario: Стоимость без тарифов
- **WHEN** тарифы не заданы
- **THEN** колонка `cost` показывает `n/a`, а токены и итерации — как есть
