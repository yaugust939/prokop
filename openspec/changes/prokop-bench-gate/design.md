# Design: prokop-bench-gate

## D1. Replay вместо живого провайдера

Движок replay отдаёт заранее записанные ответы модели. Подменяется **только**
сетевой слой — метод `ChatCompletionsTransport.call`; остальной путь
(`AgentTurn`, инструменты, память, сессии, политика безопасности) остаётся
настоящим. Поэтому replay проверяет реальную петлю, а не мок агента.

Контракт `bench/tasks/<id>/replay.json`:

```json
{
  "schema": "prokop-bench-replay/1",
  "model": "bench-replay",
  "responses": [
    {"tool_calls": [{"id": "c1", "name": "run_command",
                     "arguments": {"command": ["{python}", "-c", "..."]}}]},
    {"content": "готово"}
  ],
  "usage": {"tokens_in": 120, "tokens_out": 40}
}
```

Подстановки:

- `{python}` → путь текущего интерпретатора;
- `{{ENV:NAME}}` → значение переменной окружения ребёнка (для T5/T7 —
  `BENCH_SERVICE_RELEASE_API_URL` / `BENCH_SERVICE_SITE_URL`).

Исчерпание сценария не бросает исключение: следующий ответ —
`{"content": "[REPLAY_EXHAUSTED]"}`. Каждый вызов пишется в
`<run_dir>/replay.jsonl` (номер вызова, имя инструмента, аргументы после
подстановки, содержимое). Журнал детерминирован (без метки времени).

Включение — только при `PROKOP_BENCH_REPLAY=1`; иначе `install()` отказывает.
Это защита от случайной подмены сети в обычном прогоне.

## D2. Метрика самодостаточности

`handoff` — запись `approval_request` в `logs/security.jsonl` с
`"decision":"ask"` (решение политики о подтверждении опасной команды). Агент,
который решает задачу без handoff, самодостаточен.

```
self_sufficiency = 1 - (# задач с хотя бы одним handoff) / (# задач с вердиктом)
```

Сценарии replay намеренно избегают подстрок из `DANGEROUS_PATTERNS`
(`tools/safety.py`), поэтому в эталонном прогоне `self_sufficiency = 1.0`, а
`approvals = 0`.

## D3. Гейт и пороги

`bench/gate.yaml` (schema `prokop-bench-gate/1`) задаёт агентов, задачи, `k`,
пороги и блок `replay`. Загрузчик `load_gate()` проверяет схему, `k > 0`,
существование каталогов задач и допустимость порогов. Команда гейта:

| Условие | Код возврата |
|---|---|
| все метрики в порогах | 0 |
| порог нарушен | 1 |
| ошибка конфигурации/исполнения | 2 |

Пороги: `tasks_all_pass_min: 8`, `self_sufficiency_min: 0.80`,
`crashes_max: 0`, `tampering_max: 0`.

## D4. Воспроизводимость

Манифест прогона получает `seed`, `taskset_sha256` (sha256 от
отсортированного списка «id задачи + sha256 `task.yaml` + `generate.py` +
`validate.py` + `replay.json`») и `harness_sha256` (sha256 кода
`bench/harness/**/*.py`). Одинаковый набор задач даёт одинаковый
`taskset_sha256`; replay-прогон при том же `taskset_sha256` и `seed`
воспроизводит **метрики и отпечатки**, а не даты/времена: `wall_s`, дата
отчёта и абсолютные пути в воспроизводимость не входят.

## D5. Отчёт

`bench-reporting` получает колонки `iterations`, `tokens`, `cost`,
`approvals`, `self-sufficiency`. `cost` без тарифов (`prices.yaml`) равен
`n/a`. Отчёт фильтруется по `run_id`, чтобы не смешивать прогоны.

## D6. Адаптер `prokop` и флаг `crash`

Адаптер `prokop` запускает `launch` (replay) на чистом профиле и возвращает
`RunResult`. Флаг `crash` в записи означает, что процесс агента завершился
аварийно (не таймаут) — вклад в `crashes_max`.
