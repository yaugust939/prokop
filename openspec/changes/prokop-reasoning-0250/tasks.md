# Tasks — prokop-reasoning-0250 (0.25.0)

- [x] T1. **Конфиг и валидация (M).** `config.py`: `REASONING_EFFORTS`,
  `normalize_reasoning_effort`, строгая валидация `model.reasoning_effort` и
  `auxiliary.<slot>.reasoning_effort`; `routing/config.py` —
  `router.models.<name>.reasoning_effort`. Тесты валидных/невалидных
  значений, пусто/None.
- [x] T2. **Сквозная передача в ход (M).** `loop/turn.py`: `AgentTurn(...,
  reasoning_effort=None)` → `TransportConfig`; `cli/commands.py`:
  `run_turn_once` прокидывает `config.model.reasoning_effort` только если не
  None; `routing/routed_transport.py`: приоритет `spec.reasoning_effort` при
  заданном значении; `subagents/{child,runtime}.py`: опциональный
  pass-through. Тесты loop/cli/routing/subagents.
- [x] T3. **Провайдерский контракт (M).** `providers/profile.py`:
  `supports_reasoning`/`reasoning_effort_field`/`reasoning_effort_values`
  (нормализация/валидация/reserved-поля); `providers/builtin.py`: флаги
  OpenAI-совместимых и `gigachat`; `transport/base.py`: fail-safe
  `prepare_request` с warning и кастомным именем поля. Тесты провайдеров и
  маршрутизации.
- [x] T4. **Aux.vision и наблюдаемость (M).** `gateway/vision.py`:
  `OpenAIVisionDescriber(..., reasoning_effort=None)` и поле в payload только
  при непустом значении; `_build_vision_describer` передаёт
  `auxiliary.vision.reasoning_effort`; тесты `test_gateway_vision.py`,
  редакции reasoning в `test_trace_writer.py`/`test_store_journal.py`.
- [x] T5. **OpenSpec и тесты (M).** Change `prokop-reasoning-0250` (delta
  `providers`, `transport`, `agent-loop`, `cli`, `gateway`), полный прогон,
  `compileall`, `openspec validate --all --strict`.
- [x] T6. **Интегратор (M).** Версия/доки/CHANGELOG `0.25.0`, ревью G4
  (accept после исправления cli-дельты `router_config_from_dict` и добавления
  тестов pass-through суб-агентов), мерж `feat/reasoning-0250`, архив change,
  `bench gate --publish`, тег `v0.25.0`, пуш, синхронизация LXC; полный прогон
  `5053 passed, 3 skipped` (`5056` собрано).
