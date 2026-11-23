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
  thresholds.yaml      # порог регрессии
  harness/             # раннер: python -m bench
    cli.py             # list / run / report / compare
    runner.py          # изоляция, повторы, манифест, запись results.jsonl
    sandbox.py         # генерация work/, снимок, sha256, manifest
    validate.py        # запуск авторитетного валидатора задачи
    tasks.py           # контракт task.yaml
    report.py          # агрегаты и сравнение с базовой линией
    adapters/
      base.py          # AgentAdapter, RunEnv, RunResult
      fake.py          # детерминированная заглушка (CI без ключей)
  tasks/<id>/          # task.yaml, TASK.md, generate.py, validate.py
  baselines/v1.json    # прогон 31.08.2026 (k=1, ручной, не сопоставим с v2 напрямую)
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
`snap/` и `profile/`. `work/` генерируется заново, после агента снимается
`snap/`, валидатор запускается в отдельном процессе на `snap/` и рабочем
каталоге вне `work/`. Валидатор агенту не выдаётся. Изменение входных или
защищённых файлов (`protected`) помечается флагом `tampering` и не меняет
вердикт валидатора.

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
