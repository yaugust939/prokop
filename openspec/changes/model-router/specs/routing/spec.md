# routing (delta)

Новая capability: эвристическая классификация задачи, выбор модели/провайдера, fallback, стоимость по `usage` и бюджет сессии/дня. По умолчанию выключена (`router.enabled: false`) — поведение 0.10.0 не меняется.

## ADDED Requirements

### Requirement: Секция конфигурации `router`

Система SHALL поддерживать секцию `router` профиля: `enabled` (по умолчанию `false`), `long_context_tokens` (целое > 0, по умолчанию 24000), `fallback_on` (список значений `ErrorKind`, `local` запрещён), `models` (каталог: имя → `provider`, `context_length`, `vision`, `input_per_1k`, `output_per_1k`, `max_tokens`, `temperature`, `reasoning_effort`), `routes` (`task_kind` → упорядоченная цепочка моделей), `budget` (`session_limit`, `daily_limit`, `on_exhausted` ∈ `refuse|downgrade`, по умолчанию `refuse`). Разбор MUST быть строгим: неизвестный ключ любого уровня, неизвестный `task_kind` в `routes`, модель в `routes` не из `models`, неизвестный провайдер (при переданном реестре), неполная или отрицательная пара цен, `local` в `fallback_on`, `on_exhausted` вне пары, `long_context_tokens <= 0` MUST завершаться `ConfigError`. `enabled: true` MUST требовать непустые `models` и `routes.text`. Отсутствие секции MUST давать выключенный роутер.

#### Scenario: Секция отсутствует
- **WHEN** в профиле нет секции `router`
- **THEN** роутер выключен, поведение 0.10.0 сохраняется байт-в-байт

#### Scenario: Опечатка или неверная форма
- **WHEN** секция `router` задана скаляром, содержит неизвестный ключ, неизвестный `task_kind` или модель `ghost`, отсутствующую в `models`
- **THEN** возвращается `ConfigError` (код CLI 1) с именем проблемного поля

#### Scenario: Неполная цена или недопустимая политика
- **WHEN** задана только одна цена из пары, отрицательная цена, `local` в `fallback_on`, `on_exhausted: allow` или `long_context_tokens: 0`
- **THEN** возвращается `ConfigError`

#### Scenario: Модель без цены
- **WHEN** у модели в `models` не задана пара `input_per_1k`/`output_per_1k`
- **THEN** цена модели — `None` (неизвестна), а не `0`

#### Scenario: Включённый роутер без маршрута текста
- **WHEN** `enabled: true`, но `models` пуст или `routes.text` отсутствует
- **THEN** возвращается `ConfigError`

### Requirement: Эвристическая классификация задачи

Система SHALL классифицировать задачу в один из `TASK_KINDS = ("text", "code", "long_context", "tools", "vision", "subagent")` детерминированной функцией без сети, LLM, эмбеддингов или rerank. Оценка объёма — `estimate_tokens(text_chars) = max(1, chars // 3)`. Строгий приоритет: `vision` → `long_context` (оценка ≥ `long_context_tokens`) → `subagent` → `tools` → `code` (маркеры кода RU/EN: ```, `def `, `class `, `import `, `Traceback`, `pytest`, расширения `.py/.js/.ts/.go/.rs/.sql`, `git `, RU-маркеры) → `text`. Пустой ввод MUST классифицироваться как `text`.

#### Scenario: Приоритет видов
- **WHEN** запрос одновременно подходит под несколько правил (например, vision и tools, или long_context и code)
- **THEN** выбирается вид с наивысшим приоритетом: vision > long_context > subagent > tools > code > text

#### Scenario: Код на русском и английском
- **WHEN** текст содержит «напиши функцию на python» или `Traceback ... .py`
- **THEN** задача классифицируется как `code`

#### Scenario: Пустой ввод
- **WHEN** текст пустой
- **THEN** задача классифицируется как `text`

#### Scenario: Граница порога контекста
- **WHEN** `estimate_tokens(context_chars) == long_context_tokens`
- **THEN** задача классифицируется как `long_context`

### Requirement: Выбор модели и провайдера по маршруту

Система SHALL выбирать модель и провайдера по `routes[task_kind]`, иначе по `routes["text"]` (причина `route:default-text:<kind>`). Кандидат SHALL отбрасываться с причиной: `no_key:<provider>` (нет ключа в окружении у провайдера с `env_vars`; локальный провайдер без `env_vars` допускается), `unsupported_api:<mode>` (режим API не `chat_completions`), `no_vision` (vision-задача без `vision: true`), `no_context_length`/`context_length` (long_context), `no_price` (активен бюджет). При отсутствии допустимых кандидатов MUST возникать `RoutingError` с перечнем причин. Решение MUST быть детерминированным и не обращаться к сети. Явный `--provider/--model` пользователя и `child_model`/`verify_model` MUST иметь приоритет над роутером.

#### Scenario: Задача на код
- **WHEN** задача классифицирована как `code` и первая модель `routes.code` допустима
- **THEN** выбор — первая модель цепочки с причиной `route:code#0`

#### Scenario: Нет маршрута вида
- **WHEN** для `task_kind` нет записи в `routes`, но есть `routes.text`
- **THEN** используется цепочка `routes.text` с причиной `route:default-text:<kind>`

#### Scenario: Нет допустимых кандидатов
- **WHEN** все кандидаты отброшены (нет ключа, неподдерживаемый API, нет vision/контекста/цены)
- **THEN** возникает `RoutingError` с перечнем причин, тихого отката нет

#### Scenario: Роутер выключен
- **WHEN** `router.enabled: false`
- **THEN** `build_routing_session(...)` возвращает `None`, используется прежний `resolve_credentials`

### Requirement: Fallback по классам ошибок

Система SHALL выполнять fallback-переключение между кандидатами маршрута внутри вызова: ошибка классифицируется `classify_error`, и при `err.kind.value` из `fallback_on` вызов повторяется на следующем кандидате цепочки с записью `fallback {from, to, error_kind}`. Отказавший кандидат MUST оставаться исключённым до конца хода (липкий индекс). Ошибки, вид которых не входит в `fallback_on` (включая `local`), MUST пробрасываться без переключения. При исчерпании цепочки MUST возвращаться последняя ошибка. Внешний `retry_transient` MUST NOT меняться. Успешный ответ MUST аннотироваться `model`, `provider`, `cost` (цена = `tokens_in*input_per_1k/1000 + tokens_out*output_per_1k/1000`; нет цены → `None`).

#### Scenario: 429 на первой модели
- **WHEN** первый кандидат отвечает ошибкой `transient` (429), а `transient` есть в `fallback_on`
- **THEN** в том же вызове используется следующий кандидат, в `fallbacks` появляется запись с `error_kind: transient`, `usage.models` содержит обе модели

#### Scenario: 402/billing
- **WHEN** первый кандидат отвечает ошибкой `billing` и `billing` есть в `fallback_on`
- **THEN** вызов переходит к следующему кандидату

#### Scenario: Невалидный запрос не переключает
- **WHEN** ошибка `invalid_request` и её вида нет в `fallback_on`
- **THEN** ошибка пробрасывается как раньше, переключения нет

#### Scenario: Все кандидаты упали
- **WHEN** каждый кандидат цепочки завершился ошибкой из `fallback_on`
- **THEN** возвращается последняя ошибка в прежнем формате `TurnError`

### Requirement: Стоимость по usage без валюты в ядре

Система SHALL считать стоимость вызова по формуле `tokens_in * input_per_1k / 1000 + tokens_out * output_per_1k / 1000` в единицах тарифа профиля; валюта в ядре MUST NOT зашиваться. Цена задаётся только в `router.models`; при отсутствии пары цен стоимость MUST быть `None` / `cost_known: false`, а не `0`. `AgentTurn._response_cost` MUST возвращать `response.cost`, если он не `None`, иначе прежнюю формулу по `cost_per_1k_in/out`. `ModelResponse.model`, `provider`, `cost` MUST иметь значение по умолчанию `None` для обратной совместимости.

#### Scenario: Известная цена
- **WHEN** вызов использовал 1000 `tokens_in` и 500 `tokens_out` при ценах 1.0 и 2.0 за 1000
- **THEN** `cost == 2.0`, `cost_known is True`, дневной ledger `spent` вырос на 2.0

#### Scenario: Цена неизвестна
- **WHEN** у модели не задана пара цен
- **THEN** `response.cost is None`, `cost_known is False`, ledger не меняется

#### Scenario: Стоимость из ответа в ходе
- **WHEN** `ModelResponse.cost = 2.0` и ход списывает стоимость
- **THEN** `Budgets.cost_used == 2.0`; при `cost=None` действует прежняя формула по `cost_per_1k_*`

### Requirement: Бюджет сессии и дня

Система SHALL ограничивать расход `router.budget.session_limit` (память сессии/процесса) и `daily_limit` (дневной ledger `<home>/usage/cost.json`, формат `{"date": "YYYY-MM-DD", "spent": float}`, при использованном даунгрейде дополнительно `"downgrade_used": true`; атомарная запись temp + `os.replace`, под `prokop.lockfile.FileLock`, день по `prokop.timeutil.now(config.timezone).date()`). Списываться MUST только известная цена. Перед вызовом модели при исчерпанном лимите: политика `refuse` MUST выбрасывать `BudgetExhaustedError` без вызова транспорта (ход `failed=True`, код CLI 2); политика `downgrade` MUST переключать на самую дешёвую по `(input_per_1k+output_per_1k, имя)` допустимую модель маршрута (модель без цены не кандидат), разрешать **один** вызов на ней (включая случай, когда решение роутера уже даунгрейднуто между ходами CLI/чата) и отказывать при повторном/следующем вызове при том же исчерпании; дороже cheapest под даунгрейдом не вызывается; если дешевле текущей нет — `BudgetExhaustedError`. После отказа ledger MUST NOT расти. Переход дня MUST сбрасывать суточный счётчик и отметку даунгрейда.

#### Scenario: Отказ при исчерпании
- **WHEN** расход достиг лимита сессии или дня и `on_exhausted: refuse`
- **THEN** возникает `BudgetExhaustedError` с явным текстом, транспорт не вызывается (0 вызовов), `usage/cost.json` не растёт

#### Scenario: Даунгрейд на дешёвую модель
- **WHEN** лимит исчерпан и `on_exhausted: downgrade`
- **THEN** выбирается самая дешёвая допустимая модель маршрута и выполняется один разрешённый вызов на ней (ход CLI/чата между ходами не вырождается в отказ); повторный вызов при том же исчерпании — `BudgetExhaustedError`; если дешевле текущей нет — `BudgetExhaustedError`

#### Scenario: Переход дня
- **WHEN** наступила новая дата по часовому поясу профиля
- **THEN** дневной счётчик начинается с нуля, прежний `spent` не учитывается

#### Scenario: Атомарность ledger
- **WHEN** запись `usage/cost.json` выполнена
- **THEN** файл записан через временный файл и `os.replace` под `FileLock`, параллельная запись не теряет списаний
