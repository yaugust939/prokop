# Change: model-router

## Why

В 0.10.0 выбор модели и провайдера — одна ручная точка (`resolve_credentials`): провайдер из аргумента/`config.model.provider`/`"deepseek"`, модель из аргумента/`config.model.model`/`profile.fallback_models[0]`. Классификации задачи нет, fallback-цепочки по моделям нет, стоимости по моделям ядро не знает (только плоский тариф обвязки доступа), постоянного бюджета (сессия/день) нет. Из-за этого:
- простая текстовая задача и задача на код уходят в одну и ту же модель;
- при 429/402 на единственной модели ход падает, хотя в профиле есть другая;
- расход по моделям не виден в `usage`, превысить дневной лимит можно молча.

Роутер (0.11.0) добавляет детерминированную эвристическую классификацию задачи, выбор модели/провайдера по маршруту, fallback по классам ошибок, учёт стоимости по `usage` и лимиты бюджета (сессия/день) без тихого превышения. По умолчанию выключен: поведение 0.10.0 и baseline гейта не меняются.

## What Changes

- **Новый пакет `src/prokop/routing/`** (не `prokop/router.py` — имя `router` занято маршрутизатором задач оркестратора):
  - `classifier.py` — эвристический классификатор без сети/LLM: `TASK_KINDS`, `TaskRequest`, `estimate_tokens`, `classify`;
  - `config.py` — строгий разбор секции `router` (`RouterConfig`, `ModelSpecConfig`, `BudgetConfig`, `router_config_from_dict`);
  - `pricing.py` — цена модели (`Price`, `price_of`), формула `tokens_in * input_per_1k / 1000 + tokens_out * output_per_1k / 1000` без валюты в ядре;
  - `budget.py` — `CostBudget` (`check`, `consume`, `snapshot`), `BudgetExhaustedError`, дневной ledger `<home>/usage/cost.json` под `FileLock`, политика `refuse`/`downgrade`;
  - `router.py` — `Router.decide`, `ModelDecision`, `RoutingError`, `RoutingSession`, `build_routing_session`;
  - `routed_transport.py` — `RoutedTransport`: липкий кандидат на ход, fallback по `ErrorKind`, аннотация ответа `model/provider/cost`, `usage_snapshot()`.
- **Конфиг:** секция `router` (opt-in, `enabled: false` по умолчанию): `long_context_tokens`, `fallback_on`, `models{...}`, `routes{...}`, `budget{session_limit, daily_limit, on_exhausted}`. Поле `Config.router: dict[str, Any]` и `_parse_router` в `prokop/config.py`; строгий разбор — в `routing/config.py`.
- **Транспорт и ход:** `ModelResponse` получает необязательные `model`, `provider`, `cost` (дефолт `None`); `AgentTurn._response_cost` использует `response.cost`, если он задан.
- **Субагенты:** `SessionRuntime(..., routing=None)`, `build_child_turn(..., routing=None)`; явный `child_model`/`verify_model` важнее роутера; иначе `TaskRequest(is_subagent=True)`.
- **CLI:** `prokop models list [--json]`, `prokop models route <промпт> [--tools] [--vision] [--subagent] [--tokens N] [--json]` (без сети и ключа), `prokop usage [--json]`, чек `router` в `doctor`; расширение `turn --json` при включённом роутере (`usage.cost`, `usage.cost_known`, `usage.models`, `usage.fallbacks`, верхний `route`); события журнала `model.route`, `model.fallback`.
- **Релиз 0.11.0:** версия, CHANGELOG, PRODUCT_SPEC/GUIDE/EVOLUTION.

## Capabilities

### New Capabilities

- `routing`: эвристическая классификация задачи (text/code/long_context/tools/vision/subagent), выбор модели и провайдера по маршруту, fallback-цепочка по классам ошибок, стоимость по `usage` без валюты в ядре, бюджет сессии/дня (refuse/downgrade) с дневным ledger.

### Modified Capabilities

- `cli`: подкоманды `models list`, `models route`, `usage`; чек `router` в `doctor`; аддитивные поля `usage`/`route` в `turn --json` при включённом роутере.
- `agent-loop`: `_response_cost` учитывает `response.cost`; лимит бюджета роутера до вызова модели даёт `BudgetExhaustedError` (ход `failed=True`, код 2); системный промпт не пересобирается при fallback внутри хода.
- `providers`: профиль/реестр провайдеров используется роутером для проверки ключей (`env_vars`), режима API (`chat_completions`) и псевдонимов; локальный провайдер без `env_vars` допускается.

## Non-Goals

- Классификатор на LLM, эмбеддингах или rerank — запрещён решением владельца: только локальные детерминированные эвристики.
- Автоматическое обновление прайса из сети, биллинг-провайдер, «умное» переключение по качеству.
- Роутинг TUI (`tui/app.py`) и явных `--model/--provider` — явный выбор пользователя важнее роутера.
- Новые зависимости; изменения `bench/baselines/gate-v1.json` и пакета доступа (ядро на него не ссылается).

## Impact

- Код: новый пакет `routing/`; правки `config.py`, `transport/base.py`, `loop/turn.py`, `subagents/{child,runtime}.py`, `cli/{commands,main}.py`.
- Конфиг: новая секция `router` (выключена по умолчанию — 0.10.0 байт-в-байт).
- Данные: дневной ledger `<home>/usage/cost.json` (создаётся только при включённом роутере).
- Зависимости: новых нет (stdlib + уже установленные `httpx`, `PyYAML`).
- Бенчмарк: `router.enabled: false` по умолчанию, JSON `usage.tokens_in/out` не меняет форму — baseline гейта не ломается.
