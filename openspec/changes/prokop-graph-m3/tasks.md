# Tasks: prokop-graph-m3

Веха **M3 «Граф шагов»** → релиз `0.6.0`. Задачи T1–T6 выполнены в ветке
`feat/m3-graph`; архив change — после приёмки G4 и мержа (интегратор).

## 1. Модель и DSL (T1)

- [x] 1.1 `prokop/graph/model.py`: `STATUSES`, узлы `StepOp`/`FanOutOp`/
      `WhenOp`/`WaitOp`/`LoopOp` (`dataclass(frozen=True)`), `Graph`,
      `structure_hash()`, `walk`/`iter_steps`
- [x] 1.2 `prokop/graph/dsl.py`: `step`, `fan_out` (limit 1..8), `when`,
      `wait`, `loop`; `needs=None` — от предыдущего объявленного узла
- [x] 1.3 Разрешение `AUTO_NEEDS` при сборке графа (ветки — от контейнера,
      корень — без зависимостей)
- [x] 1.4 Фикстуры `tests/fixtures/graph/{linear,fanout,when,wait,loop,bad_cycle}.py`
- [x] 1.5 `tests/test_graph_dsl.py`: 48 тестов (defaults, frozen, хеш, чистота DSL)

## 2. Валидатор (T2)

- [x] 2.1 `prokop/graph/validate.py`: 15 кодов, `Issue(code, path, message)`,
      `validate`/`validate_codes`/`validate_or_raise`, `ValidationError`
- [x] 2.2 `cycle` с путём цикла, `unreachable` по зависимостям от первого узла
- [x] 2.3 `tests/test_graph_validate.py`: 68 тестов, по одному на код

## 3. Раннер (T3)

- [x] 3.1 `prokop/graph/runner.py`: `GraphRunner`, порядок Кана с тай-брейком,
      fail-closed, `max_steps` по фактическим шагам
- [x] 3.2 `step` → `engine.delegate` + ожидание своего `subagent_id`
      (общий насос сводок, чтобы ветки не съедали результаты)
- [x] 3.3 `fan_out` → `Semaphore(min(limit, subagents.max_children))`,
      порядок веток и результатов сохранён
- [x] 3.4 `when` → предикат над `GraphContext`; исключение роняет узел
- [x] 3.5 `loop` → тело цепочкой, `until`/`until_bash`, `loop.exhausted`
- [x] 3.6 `tree.exhausted` → узел `failed` с сообщением бюджета
- [x] 3.7 Ленивый `runtime_factory`; граф без шагов работает без модели
- [x] 3.8 `tests/test_graph_runner.py`: 37 тестов (порядок, пик, ветки,
      `until_bash` и политика, `max_iterations`, лимиты, персистенция)

## 4. Пауза и резюме (T4)

- [x] 4.1 `prokop/graph/state.py`: снимок в `turns.state["graph"]`,
      `structure_hash`, `ResumeRejected`, `require_match`/`require_resumable`
- [x] 4.2 `WaitOp` → `GateStore.create(trigger="attention")`, код `3`
- [x] 4.3 Идемпотентность повторного входа в `wait` (ключ дедупликации)
- [x] 4.4 `approved` → дальше, `denied` → `status=denied`, шаги после не идут
- [x] 4.5 `resume` сверяет `structure_hash` и доигрывает план
- [x] 4.6 `tests/fakes/graph_child.py` — пауза переживает процесс
- [x] 4.7 `tests/test_graph_wait.py`: 12 тестов (exit 3, approved/denied,
      рестарт, чужой граф)

## 5. CLI (T5)

- [x] 5.1 `prokop graph validate <файл>` → `{ok, codes, issues}`, код 1 при замечаниях
- [x] 5.2 `prokop graph run <файл>` → `status`/`run_id`/`gate_id`, код 3 на паузе
- [x] 5.3 `prokop graph resume <run_id> [файл]` → продолжение, отказ по `structure_hash`
- [x] 5.4 `prokop graph show <run_id>` → узлы и статусы из `turns.state`
- [x] 5.5 `turns resume` на граф-записи → внятная ошибка с подсказкой
- [x] 5.6 `tests/test_cli_graph.py`: 21 тест

## 6. Релиз 0.6.0 (T6)

- [x] 6.1 Change `openspec/changes/prokop-graph-m3` (proposal, design, tasks, дельта `graph`)
- [x] 6.2 Версия `0.6.0` в `src/pyproject.toml` и `src/prokop/__init__.py`
- [x] 6.3 `CHANGELOG.md`: раздел `[0.6.0] - 2026-12-13`
- [x] 6.4 Документы: `PRODUCT_SPEC` (версия, цифра тестов), `ROADMAP` (M3 = 0.6.0,
      M4 → 0.7.0), `EVOLUTION` (§4), `GUIDE` (DSL + CLI), `README`/`FAQ`/`PARITY`
- [ ] 6.5 Архив change — после приёмки G4 и мержа (интегратор)

## 7. Фикс по вердикту G4

- [x] 7.1 **Пауза в теле цикла.** Новый код `wait_in_loop`: `wait` внутри
      `loop` не проходит валидацию (резюме повторило бы шаги и могло исчерпать
      `max_steps`); спека обновлена честно, добавлен тест
- [x] 7.2 **`until_bash` и политика.** Команда условия проходит
      `get_policy().check_command` и `get_audit().record` (как
      `tools/dispatcher.py`): `DENY`/`ASK` не исполняются, решение в аудите;
      тест: запрещённая команда не создаёт файл и попадает в журнал
- [x] 7.3 **Вложенный `fan_out`.** Один семафор прогона
      (`min(limit, max_children)`) + нарезка веток на партии по `limit`:
      вложенный `fan_out` не поднимает пик; тест: пик ≤ 2 при `max_children=2`
- [x] 7.4 **`structure_hash`.** В отпечаток функции добавлены `co_names`,
      константы кодируются структурно (без `repr`/адресов); тест
      кросс-процессный: одинаковый граф — одинаковый хеш, `check_a`/`check_b` —
      разный
- [x] 7.5 **Сбой сборки `until_bash`.** `parse_argv`/`resolve_cwd` и ошибка
      бэкенда → узел `failed` с внятной причиной, а не `loop.exhausted`
- [x] 7.6 **Повторы узлов в выводе.** `graph run`/`graph show` печатают
      вложенные узлы один раз (внутри ветки), плоский дубль убран
- [x] 7.7 **Цифра тестов в документах** — факт: `1558 passed`, 1 skipped,
      собрано 1559
