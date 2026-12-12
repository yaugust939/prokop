# Tasks: prokop-bench-gate

## 1. Подэтап 1а — изолированный bench-гейт

### Волна 1 (этот change-слот)

- [x] 1а-0. OpenSpec change `prokop-bench-gate`: дельта `bench-gate` (ADDED),
      а также ADDED-дельты `bench-reporting` (схема записи гейта, отчёт с
      метриками и фильтром `run_id`) и `bench-harness` (адаптер `prokop` на
      replay). Приёмка: `openspec validate prokop-bench-gate --strict`;
      `openspec validate --all --strict`.
- [x] 1а-1. `bench/gate.yaml`, `bench/harness/gateconfig.py`,
      `bench/tests/test_gate_config.py`. Приёмка:
      `python -m pytest bench/tests/test_gate_config.py -q`;
      `load_gate()` → 9 задач.
- [x] 1а-2. Replay-транспорт `bench/harness/replay/{__init__,launch,shim,script}.py`,
      9 сценариев `bench/tasks/T1_files/replay.json … T9_gaia/replay.json`,
      `bench/tests/test_replay.py`. Приёмка: `python -m pytest bench/tests/test_replay.py -q`
      → 7 passed.

### Волна 2

- [x] 1а-3. Адаптер `prokop` в `bench/harness/adapters/` поверх `replay.launch`,
      флаг `crash` в записи; `bench/profile/config.template.yaml`;
      `bench/tests/test_prokop_adapter.py`, `bench/tests/test_runner_crash.py`.
- [x] 1а-4. Отчёт: колонки `iterations`/`tokens`/`cost`/`approvals`/
      `self-sufficiency`; `bench/prices.yaml`, `bench/tests/test_report_gate.py`.
- [x] 1а-5. Команда `python -m bench gate`: пороги → код возврата 0/1/2,
      `bench/harness/gate.py`, `bench/tests/test_gate_cmd.py`; `report --run`.
- [x] 1а-6. CI `.github/workflows/bench-gate.yml` и раздел гейта в
      `bench/README.md`.
- [x] 1а-7. Baseline: `bench/results/published/gate-<run_id>/` и
      `bench/baselines/gate-v1.json`; повтор `gate-repro` сходится.

## Архивация change

- Дельты `bench-reporting` и `bench-harness` объявлены `ADDED` с
  gate-специфичными именами требований: целевых спек в `openspec/specs` на
  момент change нет, а при архивации `MODIFIED` требует существующей спеки.
  Имена не совпадают с `prokop-bench-v2`, поэтому архивация не конфликтует.
- Порядок: сначала `prokop-bench-v2` (создаёт базовые `bench-harness` /
  `bench-reporting` / `bench-taskset`), затем `prokop-bench-gate` (создаёт
  `bench-gate` и расширяет две базовые спеки). Обратный порядок тоже валиден,
  но v2→gate — основной.
- Проверка на копии `openspec/`: `openspec archive prokop-bench-gate -y` не
  падает с «target spec does not exist»; `openspec validate --all --strict` rc0.
