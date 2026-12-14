# agent-loop (delta)

## ADDED Requirements

### Requirement: Стоимость ответа из `ModelResponse.cost`

`AgentTurn._response_cost` SHALL возвращать `response.cost`, если поле задано (не `None`), иначе прежнюю формулу `tokens_in * cost_per_1k_in / 1000 + tokens_out * cost_per_1k_out / 1000`. Поля `ModelResponse.model`, `provider`, `cost` MUST быть необязательными с дефолтом `None`, чтобы существующие транспорты и тесты работали без изменений. `Budgets.cost_budget` MUST работать как прежде.

#### Scenario: Стоимость пришла из ответа
- **WHEN** `ModelResponse.cost = 2.0`
- **THEN** ход списывает 2.0 в `Budgets`, `Budgets.cost_used == 2.0`

#### Scenario: Стоимость не задана
- **WHEN** `ModelResponse.cost is None`
- **THEN** действует прежняя формула по `cost_per_1k_in/out`, поведение 0.10.0 сохраняется

### Requirement: Отказ бюджета роутера до вызова модели

При включённом роутере и исчерпанном бюджете (`router.budget`) вызов модели MUST быть остановлен до транспорта: `BudgetExhaustedError` приводит к `failed=True` хода с явным текстом ошибки, число вызовов транспорта равно `0`, дневной ledger не растёт. Политика `downgrade` MUST либо переключить вызов на самую дешёвую допустимую модель маршрута, либо также завершить ход отказом.

#### Scenario: Отказ до вызова
- **WHEN** лимит сессии или дня достигнут и `on_exhausted: refuse`
- **THEN** транспорт не вызывается (0 вызовов), ход `failed=True`, ошибка содержит «бюджет исчерпан»

#### Scenario: Переход на дешёвую модель
- **WHEN** лимит достигнут и `on_exhausted: downgrade`, в маршруте есть более дешёвая модель с ценой
- **THEN** вызов идёт на самую дешёвую модель маршрута

### Requirement: Стабильность системного промпта при fallback

Системный промпт хода MUST NOT пересобираться при fallback или даунгрейде внутри хода: `AgentTurn.model`/`provider` фиксируются первичным решением хода, а `RoutedTransport` не меняет промпт и его состояние. Хэш и текст системного промпта до и после fallback MUST совпадать. Смена модели между ходами MUST приводить к штатной пересборке промпта один раз (`is_stale`).

#### Scenario: Fallback внутри хода
- **WHEN** первая модель ответила 429, вызов перешёл на вторую модель маршрута
- **THEN** `system_prompt_state.hash` и текст системного промпта не изменились
