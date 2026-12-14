## Context

`prokop` 0.10.0: выбор провайдера/модели — одна точка `resolve_credentials` (`src/prokop/cli/commands.py`); вызов модели в ходе — `AgentTurn._call_model` → `retry_transient(factory)` (одна модель, 3 попытки); транспорт `ChatCompletionsTransport` уже парсит `usage.prompt_tokens/completion_tokens` в `tokens_in/tokens_out`; `ModelResponse` несёт токены, но не модель/провайдера/стоимость. Учёт денег — плоский тариф `cost_per_1k_in/out` обвязки, ядро денег не знает. Бюджеты хода (`Budgets`): итерации, настенные секунды, `cost_budget`; постоянного бюджета (сессия/день) нет. Секция конфига разбирается строго по образцу `gateway` (`_parse_gateway` → dict, строгий разбор в `gateway/config.py` → `ConfigError`). Ядро не ссылается на пакет доступа (`tests/test_core_isolation.py` запрещает даже упоминание в комментариях).

## Goals / Non-Goals

**Goals:**
- Детерминированная эвристическая классификация задачи (без сети, LLM, эмбеддингов, новых зависимостей).
- Выбор модели/провайдера по маршруту `task_kind → цепочка моделей` с проверкой ключей, режима API, возможностей (vision, context_length) и цены при активном бюджете.
- Fallback по классам ошибок (`ErrorKind`) внутри вызова; липкий индекс кандидата на ход; последняя ошибка при исчерпании цепочки.
- Стоимость по `usage` (число в единицах тарифа, без валюты в ядре); отсутствие цены — `None`/`cost_known: false`, не 0.
- Бюджет сессии и дня: отказ до вызова (`refuse`) или переход на самую дешёвую модель маршрута (`downgrade`); дневной ledger `<home>/usage/cost.json` под `FileLock`, атомарная запись.
- Выключен по умолчанию (`router.enabled: false`): 0.10.0 байт-в-байт, gate baseline не меняется.

**Non-Goals:**
- LLM/embeddings/rerank-классификатор (запрещён решением владельца).
- Автообновление прайса из сети, биллинг-провайдер, переключение по качеству.
- Роутинг TUI и явных `--model/--provider` (явный выбор важнее роутера).
- Новые зависимости, изменения `bench/baselines/gate-v1.json` и пакета доступа.

## Decisions

### C1. Секция `router` (opt-in, строгий разбор)
```yaml
router:
  enabled: false
  long_context_tokens: 24000
  fallback_on: [transient, billing]   # значения ErrorKind; local запрещён
  models:
    deepseek-chat:
      provider: deepseek
      context_length: 128000
      vision: false
      input_per_1k: 0.3
      output_per_1k: 1.2
      max_tokens: 4096
      temperature: null
      reasoning_effort: null
  routes:
    text: [deepseek-chat]
    code: [deepseek-reasoner, deepseek-chat]
    long_context: [deepseek-chat]
    tools: [deepseek-chat]
    vision: [deepseek-vl]
    subagent: [deepseek-chat]
  budget:
    session_limit: null
    daily_limit: null
    on_exhausted: refuse              # refuse | downgrade
```
`RouterConfig`, `ModelSpecConfig`, `BudgetConfig`, `router_config_from_dict(data, registry=None)` в `routing/config.py`.
Правила: не-dict секция, неизвестный ключ любого уровня, неизвестный `task_kind` в `routes`, модель в `routes` не из `models`, неизвестный провайдер (при переданном `registry`), неполная/отрицательная пара цен, `local` в `fallback_on`, `on_exhausted` вне `refuse|downgrade`, `long_context_tokens <= 0` → `ConfigError`.
`enabled: true` требует непустые `models` и `routes.text`. Отсутствие секции = disabled. Цена отсутствует → `None` (не 0).
`prokop/config.py`: поле `Config.router: dict[str, Any]`, `_parse_router` (как `_parse_gateway`), `from_dict`/`to_dict`; строгий разбор ленивый — в `routing/config.py`, вызывают роутер/`doctor`.

### C2. Классификатор (`routing/classifier.py`) — эвристики, без сети/LLM
- `TASK_KINDS = ("text", "code", "long_context", "tools", "vision", "subagent")`
- `TaskRequest(text: str, has_tools: bool = False, has_vision: bool = False, is_subagent: bool = False, context_chars: int | None = None)`
- `estimate_tokens(text_chars: int) -> int` = `max(1, chars // 3)` (оценка для RU/EN).
- `classify(request, *, long_context_tokens=24000) -> str`; строгий приоритет: `vision` → `long_context` (оценка ≥ порога) → `subagent` → `tools` → `code` (`CODE_MARKERS`: ```, `def `, `class `, `import `, `Traceback`, `pytest`, расширения `.py/.js/.ts/.go/.rs/.sql`, `git `, RU-маркеры кода) → `text`.
Чистая детерминированная функция stdlib; причины выбора формирует роутер (`rule:vision`, `rule:long_context`, …).
Константа `CODE_MARKERS` покрывает RU/EN маркеры.

### C3. Решение о модели (`routing/router.py`)
- `Router.decide(request, *, require_keys=True) -> ModelDecision`: `task_kind`, `model`, `provider`, `params`, `reason` (`route:<kind>#0`, `route:default-text:<kind>#0`, `budget:downgrade`, `override:cli`), `chain: tuple[ModelRef,...]`, `priced: bool`, `skipped: list[{model, reason}]`.
- Отбор: `routes[kind]`, иначе `routes["text"]`; кандидат отбрасывается с причиной: `no_key:<provider>` (нет ключа в env у провайдера с `env_vars`; локальный без `env_vars` допускается), `unsupported_api:<mode>` (не `chat_completions`), `no_vision`, `no_context_length`/`context_length`, `no_price` (активен бюджет). Нет кандидатов → `RoutingError` с причинами.
- Явный `--provider/--model` и `child_model`/`verify_model` важнее роутера.
- `RoutingSession`: `RouterConfig + реестр + env + бюджет + фабрика транспорта`; `build_routing_session(config, registry, env, home, *, api_key_env=None, transport_factory=ChatCompletionsTransport, config_tz=None) -> RoutingSession | None` (`None` при `enabled: false`).

### C4. Fallback и транспорт (`routing/routed_transport.py`)
- `ModelResponse` расширяется необязательными `model: str|None=None`, `provider: str|None=None`, `cost: float|None=None` — существующие конструкторы/тесты и bench replay совместимы.
- `RoutedTransport(ModelTransport)`: липкий индекс кандидата на ход; лениво строит `ChatCompletionsTransport` через фабрику и кеширует по провайдеру.
- Ошибка классифицируется `loop/errors.py::classify_error`; `err.kind.value in fallback_on` → следующий кандидат в том же вызове, запись `fallback {from, to, error_kind}`; иначе (в т.ч. `LOCAL`) — проброс; внешний `retry_transient` не меняется; цепочка исчерпана → последняя ошибка.
- Успех: `response.model/provider/cost` (цена = `tokens_in*input_per_1k/1000 + tokens_out*output_per_1k/1000`; нет цены → `None`); `usage_snapshot()`: `{tokens_in, tokens_out, calls, cost, cost_known, models: {...}, fallbacks: [...]}`.

### C5. Стоимость и бюджет (`routing/pricing.py`, `routing/budget.py`)
- Формула совпадает с `AgentTurn._response_cost` и `PriceTable` обвязки; валюта в ядре не зашита (число в единицах тарифа).
- `AgentTurn._response_cost`: если `response.cost is not None` — вернуть его, иначе прежняя формула по `cost_per_1k_*`. `Budgets.cost_budget` работает без изменений.
- `CostBudget`: `session_limit` (память процесса/сессии), `daily_limit` (файл `<home>/usage/cost.json`: `{"date":"YYYY-MM-DD","spent":float}`, атомарная запись temp+`os.replace`, под `prokop.lockfile.FileLock`, день по `prokop.timeutil.now(config_tz).date()`), инъекция `today_fn` для тестов. Списывается только известная цена.
- Перед каждым `call` `RoutedTransport`: превышен лимит → `refuse`: `BudgetExhaustedError` с явным текстом (вызова модели нет, ход `failed=True`, CLI код 2); `downgrade`: самая дешёвая по `(input_per_1k+output_per_1k, имя)` среди допустимых кандидатов маршрута (без цены — не кандидат), нет дешевле/уже она → `BudgetExhaustedError`.
- `turn --json` при включённом роутере: `usage.cost`, `usage.cost_known`, `usage.models`, `usage.fallbacks`, верхний `route{task_kind,model,provider,reason}`; базовые `usage.tokens_in/out` = сумма по всем моделям хода. При выключенном — JSON идентичен 0.10.0.
- `_record_turn_usage`: при `usage.models` — строка на модель (`task=task_kind`); журнал `runs` — события `model.route`, `model.fallback`.

### C6. Интеграция (`cli/commands.py`, `cli/main.py`, `subagents/*`)
- `resolve_turn_target(ctx, config, *, provider=None, model=None, request=None) -> TurnTarget` (`profile, api_key, model_name, transport|None, route_info|None, routing|None`): явные `--provider/--model` или выключенный роутер → прежний путь; включён → `Router.decide` + `RoutedTransport` + `CostBudget`.
- Через `resolve_turn_target`: `turn`/`_turn_async`, `chat`/`_chat_async`, `turns_resume`, `_gateway_run_turn`, graph runtime; `run_turn_once` получает опциональные `transport=` и `route_info=`.
- Субагенты: `SessionRuntime(..., routing=None)` и `build_child_turn(..., routing=None)`; явный `child_model`/`verify_model` важнее роутера; иначе `TaskRequest(is_subagent=True)` → маршрут `subagent`.
- Системный промпт: `AgentTurn.model/provider` = первичное решение хода; fallback/downgrade внутри хода промпт не пересобирает (байт-стабильность); смена модели между ходами → штатный `is_stale` пересбор один раз.
- CLI: `prokop models list [--json]`, `prokop models route <промпт> [--tools] [--vision] [--subagent] [--tokens N] [--json]` (без сети и ключа; `require_keys=False`), `prokop usage [--json]` (дневной ledger); `doctor` — чек `router` (выключен / включён и валиден; число моделей без цены / предупреждение при `ConfigError`).
- Граница 0.11.0: `tui/app.py` и явные `--model/--provider` идут по явному выбору (без роутера), зафиксировано в CHANGELOG.

### D1. Пакет `routing/`, а не `prokop/router.py`
Имя `router` занято маршрутизатором задач оркестратора (`orchestrator/router.py`). Отдельный пакет с чистыми модулями `classifier/config/pricing/budget/router/routed_transport` изолирует UI/CLI и тестируется без сети.

### D2. Дефолт `router.enabled: false`
Как `gateway`/`subagents`/`gates`: opt-in. Сохраняет 0.10.0 байт-в-байт (прежний `resolve_credentials`, прежний JSON, прежний gate baseline). Иначе нужен дефолтный каталог/маршруты и меняется поведение гейта.

### D3. Классификация — только локальные эвристики, без платных вызовов
Решение владельца: никаких LLM/embeddings/rerank. Классификатор — чистая функция stdlib; причины выбора формирует роутер (`rule:vision`, `rule:long_context`, `rule:subagent`, `rule:tools`, `rule:code`, `rule:text`).

### D4. Строгий разбор конфига → `ConfigError` (код CLI 1)
Опечатка (`platfroms`-класс) не должна тихо оставлять роутер выключенным или модель без провайдера. Все нарушения (неизвестный ключ любого уровня, неизвестный `task_kind`, модель не из `models`, неизвестный провайдер, половина/отрицательная пара цен, `local` в `fallback_on`, `on_exhausted`, `long_context_tokens <= 0`, `enabled: true` без `models`/`routes.text`) → `ConfigError`. Разбор ленивый в `routing/config.py`, `Config.router` хранит сырой словарь (как `gateway`).

### D5. Цена — число в единицах `input_per_1k/output_per_1k`, без валюты
Решение владельца: ядро универсальное, валюту трактует обвязка/потребитель. Нет цены → `None`/`cost_known: false`, не 0. При активном бюджете модель без цены не выбирается (`no_price`) — против тихого превышения.

### D6. Fallback — на уровне кандидатов, липкий индекс, outer retry не меняется
`retry_transient` в `loop/turn.py` остаётся прежним (3 попытки на вызов транспорта). `RoutedTransport` переключает кандидата по `ErrorKind` из `fallback_on`; `LOCAL` и прочие не в списке пробрасываются. Все кандидаты упали → возвращается последняя ошибка (внешний `TurnError` как раньше). Двойного ретрая нет.

### D7. Бюджет fail-closed: `on_exhausted` по умолчанию `refuse`
Решение владельца: жёсткий отказ до вызова модели (`BudgetExhaustedError`, код 2, 0 вызовов транспорта) по умолчанию; `downgrade` — явный выбор: самая дешёвая модель маршрута (без цены не кандидат), иначе отказ. Дневной ledger `<home>/usage/cost.json` под `FileLock`, атомарная запись temp+`os.replace`; день по `timeutil.now(config.timezone).date()`; `today_fn` инъектируется для тестов. Списывается только известная цена.

### D8. Байт-стабильность промпта и обратная совместимость `ModelResponse`
`ModelResponse.{model,provider,cost}` — необязательные поля с дефолтом `None`: существующие конструкторы и тесты совместимы. `AgentTurn._response_cost` использует `response.cost`, если он не `None`, иначе прежняя формула. `AgentTurn.model/provider` — первичное решение хода; fallback/даунгрейд внутри хода промпт не пересобирает; между ходами штатный `is_stale` пересобирает один раз.

## Risks / Trade-offs

- **Слом гейта по `tokens_in_median/tokens_out_median`** → `router.enabled: false` по умолчанию; при включённом `usage.tokens_in/out` — сумма по моделям в прежних полях, новые поля только добавляются; регресс `bench/tests` и `bench gate --compare-baseline` PASS.
- **Скрытая стоимость / тихое превышение бюджета** → цена только из `router.models`; нет цены → `cost: null`; при активном бюджете модель без цены отбрасывается (`no_price`); списание после каждого успешного вызова; отказ до вызова; дневной ledger под `FileLock`.
- **Расхождение прайса** (конфиг vs обвязка доступа vs `bench/prices.yaml`) → никаких зашитых цен в коде; ядро не читает пакет доступа; `usage.models` показывает модель и стоимость по факту; `doctor` показывает число моделей без цены; «прайс задаёт профиль».
- **Байт-стабильность системного промпта** → `AgentTurn.model/provider` фиксируется первичным решением хода, `RoutedTransport` не трогает промпт; тест `test_routing_prompt_stability.py`.
- **Регресс 2070 тестов** → аддитивные поля с дефолтами (`router: {}`), новая логика только при `router.enabled: true`, существующие тесты не переписываются.
- **Двойной ретрай (router fallback × `retry_transient`)** → fallback на уровне кандидатов с липким индексом, outer `retry_transient` не меняется; тест «все кандидаты упали» проверяет прежний `TurnError`.

## Migration Plan

1. T00 OpenSpec-change `model-router` (спеки + дизайн + задачи).
2. T01–T03: классификатор, конфиг+прайс, бюджет/ledger + `ModelResponse.{model,provider,cost}` + `_response_cost`.
3. T04–T06: `Router.decide`/`RoutingSession`, `RoutedTransport`+fallback, роутинг субагентов.
4. T07: CLI-интеграция, `models`/`usage`/`doctor`, JSON usage, журнал.
5. T08: версия 0.11.0, CHANGELOG, документация.
Откат: секция `router` выключена по умолчанию; удаление пакета `routing/` и клиентских веток возвращает 0.10.0; ledger `<home>/usage/cost.json` вне критического пути.

## Open Questions

- Нужен ли маршрут по умолчанию «из коробки» (дефолтный каталог моделей) или только явная секция `router`? — Решение: `enabled: false`, каталог задаёт профиль.
- Нужно ли поле `currency` в `router`/`usage`? — Решение: без валюты в ядре; число в единицах тарифа.
