# Tasks: prokop-bench-gate

## 1. Подэтап 1а — изолированный bench-гейт

### Волна 1 (этот change-слот)

- [x] 1а-0. OpenSpec change `prokop-bench-gate`: дельта `bench-gate`, MODIFIED
      `bench-reporting` (колонки, фильтр по `run_id`) и `bench-harness`
      (адаптер `prokop`, флаг `crash`). Приёмка:
      `openspec validate prokop-bench-gate --strict`; `openspec validate --all --strict`.
- [x] 1а-1. `bench/gate.yaml`, `bench/harness/gateconfig.py`,
      `bench/tests/test_gate_config.py`. Приёмка:
      `python -m pytest bench/tests/test_gate_config.py -q`;
      `load_gate()` → 9 задач.
- [x] 1а-2. Replay-транспорт `bench/harness/replay/{__init__,launch,shim,script}.py`,
      9 сценариев `bench/tasks/T1_files/replay.json … T9_gaia/replay.json`,
      `bench/tests/test_replay.py`. Приёмка: `python -m pytest bench/tests/test_replay.py -q`
      → 7 passed.

### Волна 2 (следующие слоты)

- [ ] 1а-3. Адаптер `prokop` в `bench/harness/adapters/` поверх `replay.launch`,
      флаг `crash` в записи; `bench/tests/test_prokop_adapter.py`.
- [ ] 1а-4. Метрика самодостаточности: чтение `logs/security.jsonl`, подсчёт
      `handoff`/`approvals`, поле `self_sufficiency` в записи и манифесте.
- [ ] 1а-5. Команда `python -m bench gate`: пороги → код возврата 0/1/2,
      `bench/tests/test_gate_command.py`.
- [ ] 1а-6. Воспроизводимость: `seed` и `taskset_sha256` в манифесте,
      тест повторяемости.
- [ ] 1а-7. Отчёт: колонки `iterations`/`tokens`/`cost`/`approvals`/
      `self-sufficiency`, фильтр по `run_id`; обновление `RESULTS.md`.
