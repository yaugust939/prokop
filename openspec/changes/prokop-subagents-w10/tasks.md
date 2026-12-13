# Tasks: prokop-subagents-w10

Волна 1 (W10-0, W10-1) закрыла фундамент; волна 2 (W10-2..W10-5) — дерево,
дочерний ход, инструмент `delegate`, runtime и доставку. Задачи волны 3+ открыты.

## 1. OpenSpec change (W10-0)

- [x] 1.1 `.openspec.yaml`, `proposal.md`, `design.md`, `tasks.md` change `prokop-subagents-w10`
- [x] 1.2 Дельта `specs/subagents/spec.md`: подключение инструмента, секция конфигурации, глубина 1..5 с двойной проверкой, бюджеты ребёнка/дерева, асинхронная доставка в одном цикле, изоляция памяти ребёнка, профили ролей
- [x] 1.3 `openspec/specs/**` не тронут; `openspec validate --all --strict` → rc 0

## 2. Конфигурация (W10-1)

- [x] 2.1 `subagents/config.py`: `SubagentsConfig` с `enabled`, `max_depth`, `orchestration_enabled`, `max_children`, `child_model`, `child_memory`, бюджетами ребёнка и дерева, `tree_max_children`, `delivery_max_turns`
- [x] 2.2 Приведение глубины к 1..5 (`clamp_max_depth`), нормализация `child_memory`, отсечение неположительных бюджетов
- [x] 2.3 `SubagentsConfig.from_dict`/`to_dict`: толерантный разбор, неизвестные ключи игнорируются
- [x] 2.4 `src/prokop/config.py`: секция `subagents` в `Config`, `from_dict`/`to_dict`, дефолты = текущее поведение

## 3. Модели и профили (W10-1)

- [x] 3.1 `subagents/model.py`: `ChildSpec(goal, context, role, depth, config, tree, model)` с приведением глубины и `effective_model()`
- [x] 3.2 `subagents/model.py`: `TreeBudget` — общий бюджет дерева с потокобезопасными счётчиками и `from_config`
- [x] 3.3 `subagents/config.py`: `RoleProfile`, `ROLE_PROFILES` (`leaf`/`orchestrator`), `role_profile()`, `ChildBudget` и срез бюджета

## 4. Тесты и проверка

- [x] 4.1 `src/tests/test_subagents_config.py`: дефолты, границы глубины, нормализация памяти и бюджетов, разбор секции, legacy-конфиг, YAML round-trip
- [x] 4.2 Профили ролей, срез бюджета, `ChildSpec` (дефолты, глубина, модель), `TreeBudget` (лимиты, счётчики, многопоточность)
- [x] 4.3 `python -m pytest tests/test_subagents_config.py tests/test_home_config.py tests/test_cli.py -q` — зелёный
- [x] 4.4 `python -c ...` → `2 8`; `'subagents' in Config().to_dict()` → `True`
- [x] 4.5 `python -m pytest tests -q` — не меньше 1047 passed, 0 failed

## 5. Волна 2 (W10-2..W10-5)

- [x] 5.1 W10-2: дерево-бюджет `DelegationTree`, `TreeBoundBudget`, резервирование детей, глубина в `ChildSpec`; отказ `ok:false` при исчерпании
- [x] 5.2 W10-3: `child.py` — `build_child_turn`/`run_child`, изоляция (история, память, тулсеты), prompt, статусы `DONE/TRUNCATED/FAILED/STOPPED`
- [x] 5.3 W10-4: инструмент `delegate` через `ContextVar`, runtime со счётчиками, `usage.subagents`, флаг авторитетен, бюджеты дерева/ребёнка в исполнении
- [x] 5.4 W10-5: сессионный насос доставки (`pump.py`), один `asyncio.run` на сессию в `chat`/TUI, ожидание/отмена детей в одноразовом `turn`, `delivery_max_turns`, `delivered`/`lost`
- [ ] 5.5 W10-6..W10-8: эксперименты B2 (профильные субагенты) и B3 (рои) — **не выполнены**:
  требуют прогонов на моделях (стоимость), отдельный шаг после релиза 0.4.0
- [x] 5.6 W10-9: версия 0.4.0, релизные документы, CHANGELOG, GUIDE, PRODUCT_SPEC, ROADMAP,
  EVOLUTION, BACKLOG; change `prokop-subagents-w10` **не архивирован** (B2/B3 открыты)

## 6. Фикс по вердикту G4 (changes)

- [x] 6.1 Блокер: `reserve_child()` привязан к ходу ребёнка (`ChildSpec.iteration_budget` → `TreeBudgets`), тарифы `cost_per_1k_*` доходят до `AgentTurn`, `_record` списывает стоимость и при исчерпании дерева помечает ребёнка `TRUNCATED`
- [x] 6.2 Major: флаг `subagents.enabled` авторитетен — при снятом флаге набор принудительно вычитается даже из явного `toolsets.enabled`/`all`
- [x] 6.3 Major: изоляция памяти — блокировка по префиксу `memory_`, схемы без обработчика ребёнку не отдаются
- [x] 6.4 Minor: `child_memory: inherit` — read-only (prefetch/search читают, `save`/`sync_turn` — no-op); `delivered`/`lost` в `usage.subagents`; артефакты change синхронизированы
- [x] 6.5 Риски зафиксированы: `tree_wall_seconds=None`, `child_model` формата `provider/model`, перезапись ответа родителя доставкой в `--json`
