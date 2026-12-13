# Tasks: prokop-gates-runs

Соответствие волнам M2 (0.5.0). Все пункты, кроме последнего, закрыты в ветке
`feat/m2-gates-runs`; change остаётся открытым до G4/интеграции.

## 1. Секреты в один модуль (T0)

- [x] 1.1 `security/redact.py`: `mask_text` (флаги, `KEY=`, `Bearer`, `sk-`,
  `ghp_`), `mask_payload` (рекурсивно; ключи `token/key/secret/password/
  authorization/api_key` скрываются целиком), `is_secret_key`
- [x] 1.2 Диспетчер использует общий модуль; `mask_command` оставлен
  реэкспортом
- [x] 1.3 Тесты: текст, вложенные структуры, аудит паузы без значений секретов

## 2. Схема `state.db` v2 (T1)

- [x] 2.1 Таблицы `turns`, `gates`, `runs`, индексы `idx_turns_status`,
  `idx_gates_status`, `SCHEMA_VERSION = 2`
- [x] 2.2 `SessionStore.connection()` и `transaction()` (`BEGIN IMMEDIATE` /
  `COMMIT` / `ROLLBACK`)
- [x] 2.3 Тест миграции v1-файла: данные целы, таблицы и версия поднялись

## 3. Конфиг `gates` / `runs` (T6)

- [x] 3.1 `gates: {enabled: false, tools: [], pause_on: ["ask"]}`,
  `runs: {enabled: true, keep: 200, export_events: 200}` с
  `from_dict`/`to_dict` и дефолтами текущего поведения
- [x] 3.2 Тесты разбора, нормализации и round-trip через YAML

## 4. Гейты: store и решение (T2)

- [x] 4.1 `gates/store.py`: идемпотентный `create` (`sha256(session|turn|
  call_id)`, `UNIQUE`), `get/list/pending_for_turn`, `answer/cancel` только из
  `pending`, маскировка полей
- [x] 4.2 `gates/decide.py`: `request` (`DENY` → нет, `ASK`+`pause_on` →
  `policy`, `gates.tools` → `config`), `GateRuntime` с хуком паузы, аудитом и
  событиями
- [x] 4.3 Аудит: ровно один `ask`/`gate.pause` на паузу; ответ — одно действие
- [x] 4.4 Тесты: идемпотентность, переходы, маскировка, дедупликация, аудит

## 5. Прогоны: журнал, состояние, экспорт (T3)

- [x] 5.1 `paths.py`: `runs/`, `journal/`, `handoff/` и резолверы
- [x] 5.2 `runs/store.py`: `start/append` (`seq`+`ts`, маскировка на записи),
  `read_since` (байтовый offset, неполный хвост не съедается), `set_cursor`,
  `get/list/finish`
- [x] 5.3 `runs/state.py`: `TurnState`, `save/load/claim` (условный `UPDATE`),
  сериализация сообщений, `list_turns`
- [x] 5.4 `runs/export.py`: `to_journal` (детерминированно, атомарно),
  `to_handoff` (`json`+`md`, гейт, срез событий, команда), редакция на экспорте
- [x] 5.5 Тесты: курсор, частичный хвост, одинаковый sha256, отсутствие
  секретов в journal/handoff

## 6. Хуки в цикле хода (T4)

- [x] 6.1 `AgentTurn(gate=, journal=, turn_id=, session_id=)`,
  `TurnResult.paused/gate_id/turn_id`, `_loop()` с прежним порядком итераций
- [x] 6.2 Хук гейта до исполнения инструмента со снимком истории; пауза →
  финализация без исполнения
- [x] 6.3 `resume(approved, note)` без пролога: незавершённые `tool_call`
  (одобрено — исполнение с предодобрением, отклонено — JSON «отклонено
  человеком»), затем цикл
- [x] 6.4 Исключения хуков не роняют ход; системный промпт не меняется
- [x] 6.5 Тесты: пауза без исполнения, approved ровно один вызов, denied
  доходит до ответа, повторная пауза, снимок истории, журнал

## 7. CLI (T5)

- [x] 7.1 `EXIT_PAUSED = 3`, `Result.code`, фабрики `gate_store_factory` /
  `run_store_factory`
- [x] 7.2 `turn --gate/--no-gate`: прогон, хуки, персист `TurnState`, JSON
  `{status: paused, turn_id, gate_id, question, command}`
- [x] 7.3 `turns resume`: ответ на гейты через `GateRuntime`, `claim
  paused→resuming`, продолжение, персист, закрытие прогона
- [x] 7.4 Команды `gates list|show|answer`, `turns list|show|resume`,
  `runs list|show|export --to journal|handoff`, `--json`, парсеры `main.py`
- [x] 7.5 Тесты CLI: код 3, пауза, ответ, повторный ответ, resume, экспорт

## 8. Устойчивость и фиксы (T8)

- [x] 8.1 Durability через границу процесса: пауза и журнал читаются новым
  процессом
- [x] 8.2 `resume` восстанавливает системный промпт (не теряет его)
- [x] 8.3 Один `ask` на policy-гейт: предодобрение в диспетчере, повторный
  `resume` не добавляет строк аудита

## 9. Гейт G4: исправления по вердикту

- [x] 9.1 Продолжение берёт решение из записи гейта (`turns.gate_id` /
  `GateStore.find`): `approved` — исполнение, `denied`/`cancelled` — отказ,
  `pending` — повторная пауза; флаг `--deny` не перекрывает сохранённый ответ
- [x] 9.2 Один гейт на вызов: второй `tool_call` того же сообщения получает
  собственный гейт на продолжении
- [x] 9.3 Структурная маскировка аргументов гейта (`mask_payload`)
- [x] 9.4 Финал хода через `TurnState.claim` с `ended_at`/`end_reason`;
  `save` не затирает `ended_at`
- [x] 9.5 `runs.enabled` учитывается; fail-closed для `gates.tools`;
  окно разрыва `seq` зафиксировано в ограничениях CHANGELOG

## 10. Релиз 0.5.0 (T7)

- [x] 10.1 Версия `0.5.0` (`pyproject.toml`, `prokop/__init__.py`)
- [x] 10.2 `CHANGELOG.md`: `[Unreleased]` + `[0.5.0] - 2026-12-13` с
  ограничениями
- [x] 10.3 Доки: `PRODUCT_SPEC` 0.5.0, цифра тестов 1356 во всех публичных
  доках, `ROADMAP` (0.5.0 = M2, M3 → 0.6.0), `EVOLUTION` §4, `GUIDE`
  (секция `gates`/`runs`), `MEMORY_RECALL_W2` (`user_version=2`)
- [x] 10.4 `BACKLOG.md`: M2/0.5.0 — сделано
- [ ] 10.5 Архив change — после G4/интеграции (`openspec archive`)

## Приёмка

- [x] `pytest tests -q` → 1356 passed, 1 skipped
- [x] `openspec validate --all --strict` → rc 0
- [x] `python -c "import prokop; print(prokop.__version__)"` → `0.5.0`
