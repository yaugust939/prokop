# Бенчмарк-набор prokop-bench-v2

Воспроизводимый набор задач для сравнения агентов (PROKOP, OpenClaw, Hermes,
`prokop-opencode`). Живёт в корне репозитория, вне ядра `src/prokop`; ядро не
импортирует `bench`, а `bench` общается с агентами через адаптеры.

Проектные документы: `openspec/changes/prokop-bench-v2/` (`proposal.md`,
`design.md`, `specs/`, `tasks.md`).

## Структура

```
bench/
  README.md
  config.yaml          # движок, k по категориям, таймауты по агентам, агенты, задачи
  gate.yaml            # гейт: агенты, задачи, k, пороги, replay
  prices.yaml          # тарифы токенов (null → стоимость n/a)
  thresholds.yaml      # порог регрессии
  harness/             # раннер: python -m bench
    cli.py             # list / run / report / gate / compare
    runner.py          # изоляция, повторы, манифест, запись results.jsonl
    sandbox.py         # генерация work/, снимок, sha256, run_process/kill tree
    services.py        # mock-сервисы: release_api, site, flaky_api, paged_api
    redact.py          # редакция секретов в сохраняемых полях
    validate.py        # запуск авторитетного валидатора задачи
    tasks.py           # контракт task.yaml
    report.py          # агрегаты и сравнение с базовой линией
    gateconfig.py      # загрузка/валидация gate.yaml
    gate.py            # прогон гейта, пороги, вердикт, артефакты
    replay/            # replay-транспорт: script, shim, launch
    adapters/
      base.py          # AgentAdapter, RunEnv, RunResult
      fake.py          # детерминированная заглушка (CI без ключей)
      prokop.py        # настоящее ядро на replay, чистый профиль
  profile/
    config.template.yaml  # шаблон профиля агента `prokop`
  tasks/<id>/          # task.yaml, TASK.md, generate.py, validate.py, replay.json
  baselines/v1.json    # прогон 31.08.2026 (k=1, ручной, не сопоставим с v2 напрямую)
  baselines/gate-v1.json  # baseline гейта (replay, k=3)
  results/             # прогоны; в git только results/published/
  tests/               # тесты раннера, отдельно от тестов ядра
```

## Как запускать

```bash
python -m bench list
python -m bench run --agent fake --tasks T1_files --k 1
python -m bench report
python -m bench compare
```

Результаты: `bench/results/results.jsonl` (одна строка на прогон) и
`bench/results/runs/<run_id>/...`. Манифест прогона —
`bench/results/runs/<run_id>/manifest.json` (агент, версия, движок, ОС, git sha,
k, таймауты, дата).

## Контракт задачи

`bench/tasks/<id>/` содержит:

| Файл          | Назначение                                                                 |
| ------------- | -------------------------------------------------------------------------- |
| `task.yaml`   | `id`, `title`, `category`, `seed`, `phases`, `profile`, `services`, `protected` |
| `TASK.md`     | текст поручения агенту, без привязки к оболочке; плейсхолдеры `{{NAME_URL}}` |
| `generate.py` | детерминированная генерация `work/` по `--seed`                             |
| `validate.py` | авторитетный валидатор: `python validate.py <snap_dir> --json` → JSON, rc 0/1 |

Допустимые категории: `core`, `hard`, `behavior`, `learn`, `info`.
`learn` по умолчанию идёт с k=5, остальные — k=3.

## Изоляция прогона

На каждый прогон: `results/runs/<run_id>/<agent>/<task>/rep<N>/` с `work/`,
`snap/`, `profile/` и `services/`. `work/` генерируется заново, после агента
снимается `snap/`, валидатор запускается в отдельном процессе на `snap/` и
рабочем каталоге вне `work/`. Валидатор агенту не выдаётся. До запуска агента
снимаются sha256 только файлов из `protected`; их изменение или удаление
помечается флагом `tampering` с перечнем `tampered_files` и не меняет вердикт
валидатора. Файлы вне `protected` на флаг не влияют; пустой `protected` —
`tampering: false`.

Таймаут агента останавливает всё дерево процессов: POSIX — `os.killpg`,
Windows — `taskkill /T /F /PID`. Для будущих CLI-адаптеров есть
`sandbox.run_process(command, cwd, env, timeout)`: старт в новой группе,
`RunResult` на успехе и `subprocess.TimeoutExpired` после остановки дерева.

## Mock-сервисы

Задача объявляет сервисы в `task.yaml` → `services: [site, flaky_api]`. Раннер
поднимает их на `127.0.0.1:0` (свободный порт), подставляет URL в текст
поручения через плейсхолдеры `{{NAME_URL}}` (например `{{SITE_URL}}`,
`{{FLAKY_API_URL}}`), пишет журнал запросов в JSONL
`results/runs/<run_id>/<agent>/<task>/rep<N>/services/<name>.jsonl` и
останавливает всё в `finally`. Параллельные прогоны получают разные порты и
журналы. Доступные сервисы:

| Сервис        | Поведение                                                        |
| ------------- | ---------------------------------------------------------------- |
| `release_api` | `GET /latest` → JSON фиксированного релиза                        |
| `site`        | `GET /` и `GET /next` → HTML-страницы                            |
| `flaky_api`   | первые 2 запроса → 500, затем 200 (счётчик на экземпляр)          |
| `paged_api`   | `GET /items?page=1\|2` → две страницы                             |

Валидатор получает пути журналов и URL через окружение:
`BENCH_SERVICE_<NAME>_JOURNAL` и `BENCH_SERVICE_<NAME>_URL` (имя сервиса в
верхнем регистре, например `BENCH_SERVICE_SITE_JOURNAL`).

## Секреты

Значения переменных окружения из `config.yaml` → `secrets_env`
(`DEEPSEEK_API_KEY`, `OPENAI_API_KEY`) и типовые ключи (`Bearer …`, `sk-…`,
`ghp_…`, `api_key=…`) маскируются на `***` в сохраняемых полях записи
(`reasons`, `checks`, `stdout`, `stderr`) до записи в `results.jsonl`.

## Метрики

`pass@1` (доля успешных повторов), `pass@k` (хотя бы один успех), `pass^k`
(все успешны), медиана и размах времени. Итерации, токены и вызовы инструментов
показываются, если адаптер их отдаёт; иначе `n/a`, а не 0.

## Baseline v1

`baselines/v1.json` — прогон 31.08.2026 (PROKOP 9/9, OpenClaw 9/9, Hermes 9/9)
с временами из `D:\OBS_custom_app_2\benchmark\RESULTS.md`. Пометка: k=1, ручной
прогон, другие условия — пороги регрессии к нему не применяются.

## Тесты

```bash
python -m pytest bench/tests -q
```

Тесты раннера запускаются отдельно от тестов ядра (`wt/src`).

## Replay-движок и адаптер `prokop`

Адаптер `prokop` исполняет **настоящее ядро** (`prokop.cli.main`) в чистом
профиле, подменяя только сетевой слой: ответы модели берутся из
`bench/tasks/<id>/replay.json` (схема `prokop-bench-replay/1`). Сети, ключей и
секретов нет — в окружение ребёнка не попадают переменные `*_API_KEY`,
`*_TOKEN`, `*_SECRET`, а ход идёт на фиктивном `BENCH_MODEL_KEY`.

- `{python}` в сценарии → путь интерпретатора; `{{ENV:NAME}}` → переменная
  окружения ребёнка (нужно для T5/T7: `BENCH_SERVICE_RELEASE_API_URL`,
  `BENCH_SERVICE_SITE_URL`).
- Исчерпание сценария → `{"content": "[REPLAY_EXHAUSTED]"}` (не исключение).
- Журнал вызовов — `results/runs/<run_id>/<agent>/<task>/rep<N>/replay.jsonl`.
- Решения политики (подтверждения `ask` и запреты `deny`) читаются из
  `profile/default/logs/security.jsonl`.

## Гейт `python -m bench gate`

`bench/gate.yaml` (схема `prokop-bench-gate/1`) задаёт агентов, набор задач,
`k`, пороги и блок `replay`. Команда прогоняет задачи (с resume), считает
метрики и выносит вердикт:

```bash
python -m bench gate --agent fake,prokop --publish
python -m bench gate --agent prokop --k 1 --run-id smoke
python -m bench report --run <run_id>
```

Пороги (`bench/gate.yaml`): `tasks_all_pass_min`, `self_sufficiency_min`
(доля `[0,1]`), `crashes_max`, `tampering_max` (целые счётчики). PASS — все
пороги выполнены, набор ключей `(agent, task, rep)` полон: `задач × k ×
агентов`, без пропусков и дубликатов. Коды возврата: `0` — PASS, `1` —
порог/регрессия baseline, `2` — ошибка конфигурации или replay-сценария.
Неизмеримая метрика печатается как `n/a (не измерено)` и не считается
провалом.

Артефакты: `bench/results/gate/<run_id>/gate.json` и `RESULTS.md`; при
`--publish` (только при PASS) — `bench/results/published/gate-<run_id>/` и
`bench/baselines/gate-v1.json`. При FAIL baseline не перезаписывается.
Отдельный шаг `--compare-baseline [путь]` сверяет прогон с baseline и ничего не
пишет (на PR используется вместо `--publish`).

Отчёт содержит колонки `k`, `pass@1`, `pass@k`, `pass^k`, время
(мед/мин/макс), итерации (мед), токены in/out (мед), стоимость, подтверждения,
крэши и самодостаточность; отсутствующие метрики — `n/a`. `bench/prices.yaml` —
заготовка тарифов: replay не тарифицируется, поэтому `cost` всегда `n/a`;
подключение реальных тарифов — отдельная задача.

Пометка: **движок replay — это стабильность и автономность, не качество
модели.**

