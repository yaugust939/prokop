# Tasks — model-router (0.11.0)

## 1. Волна 1 — основа

- [ ] 1.1 **T01 Классификатор (M).** `src/prokop/routing/__init__.py` (docstring), `src/prokop/routing/classifier.py`, `src/tests/test_routing_classifier.py`. `TASK_KINDS`, `TaskRequest`, `estimate_tokens`, `classify`; приоритет `vision > long_context > subagent > tools > code > text`; RU/EN маркеры кода; без сети/импорта `httpx`. Проверка: `python -m pytest tests/test_routing_classifier.py -q`.
- [ ] 1.2 **T02 Конфиг `router` + прайс (M).** `src/prokop/routing/config.py`, `src/prokop/routing/pricing.py`, `src/tests/test_routing_config.py`; изменить `src/prokop/config.py` (`Config.router`, `_parse_router`, `from_dict`/`to_dict`). `RouterConfig`, `ModelSpecConfig`, `BudgetConfig`, `router_config_from_dict(data, registry=None)`, `Price`, `price_of`; строгий разбор → `ConfigError`; нет секции → disabled; цена отсутствует → `None`; `cost(1000, 500)` при 1.0/2.0 = 2.0. Проверка: `python -m pytest tests/test_routing_config.py tests/test_home_config.py tests/test_gateway_config.py tests/test_backend_config_docker.py -q`.
- [ ] 1.3 **T03 Бюджет/ledger + стоимость в `ModelResponse`/ходе (M).** `src/prokop/routing/budget.py`, `src/tests/test_routing_budget.py`; изменить `src/prokop/transport/base.py` (`ModelResponse`: `model`, `provider`, `cost` = `None`), `src/prokop/loop/turn.py` (`_response_cost` учитывает `response.cost`). `CostBudget` (`check`, `consume`, `snapshot`), `BudgetExhaustedError`, дневной ledger `<home>/usage/cost.json` под `FileLock`, `today_fn`, `refuse`/`downgrade`. Проверка: `python -m pytest tests/test_routing_budget.py tests/test_loop.py -q`.

## 2. Волна 2 — решение о модели

- [ ] 2.1 **T04 `Router.decide` + `RoutingSession` + `RoutingError` (L).** `src/prokop/routing/router.py`, `src/tests/test_routing_router.py`. Отбор кандидатов (`no_key`, `unsupported_api`, `no_vision`, `no_context_length`/`context_length`, `no_price`), fallback-цепочка, `routes[kind]`/`routes["text"]`, `build_routing_session(...) is None` при `enabled: false`, детерминированность, без сети. Проверка: `python -m pytest tests/test_routing_router.py -q`.
- [x] 2.2 **T00 OpenSpec-change `model-router` (S).** `openspec/changes/model-router/{.openspec.yaml, proposal.md, design.md, tasks.md}` + дельты `specs/routing/spec.md`, `specs/cli/spec.md`, `specs/agent-loop/spec.md`, `specs/providers/spec.md`. Проверка: `openspec validate --all --strict`.

## 3. Волна 3 — транспорт и fallback

- [ ] 3.1 **T05 `RoutedTransport` + fallback + стабильность промпта (M).** `src/prokop/routing/routed_transport.py`, `src/tests/test_routing_transport.py`, `src/tests/test_routing_prompt_stability.py`. Липкий кандидат на ход, `fallback_on`, аннотация `response.model/provider/cost`, `usage_snapshot()`, бюджет до вызова (`refuse`/`downgrade`), промпт не меняется после fallback. Проверка: `python -m pytest tests/test_routing_transport.py tests/test_routing_prompt_stability.py tests/test_loop.py -q`.

## 4. Волна 4 — субагенты

- [ ] 4.1 **T06 Роутинг субагентов (M).** Изменить `src/prokop/subagents/child.py`, `src/prokop/subagents/runtime.py`; `src/tests/test_routing_subagents.py`. `SessionRuntime(..., routing=None)`, `build_child_turn(..., routing=None)`; явный `child_model`/`verify_model` важнее; иначе `TaskRequest(is_subagent=True)`. Проверка: `python -m pytest tests/test_routing_subagents.py tests/test_subagents.py tests/test_subagents_child.py tests/test_subagents_config.py -q`.

## 5. Волна 5 — CLI

- [ ] 5.1 **T07 CLI-интеграция, `models`/`usage`/`doctor` (L).** Изменить `src/prokop/cli/commands.py`, `src/prokop/cli/main.py`; `src/tests/test_cli_routing.py`. `resolve_turn_target`, `run_turn_once(..., transport=None, route_info=None)`, `models list`, `models route`, `usage`, чек `router` в `doctor`, JSON `usage`/`route`, `_record_turn_usage` по моделям, события `model.route`/`model.fallback`. Проверка: `python -m pytest tests/test_cli_routing.py tests/test_cli.py tests/test_turn_wiring.py tests/test_cli_gates_runs.py tests/test_cli_graph.py -q`.

## 6. Волна 6 — релиз

- [ ] 6.1 **T08 Релиз 0.11.0 и документация (S).** Изменить `src/prokop/__init__.py`, `src/pyproject.toml` (`0.11.0`), `CHANGELOG.md`, `docs/PRODUCT_SPEC.md`, `docs/GUIDE.md`, `docs/EVOLUTION.md`, отметки `tasks.md`. Проверка: `python -m pytest tests/test_version.py tests/test_core_isolation.py -q; python -m pytest tests -q`.
