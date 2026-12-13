# Handoff · M4, волна 1 (0.7.0) · роль кодер

> Волна 2 (`sweep-domains`, `legal-deadlines`) — во второй части файла.

Ветка `feat/m4-swarms` от `main` (`f920fa4`). Коммиты: `ce1ccdb` (T1–T4), `b480407` (DER-даты).
`main` не тронут, версия не бампалась (0.7.0 — T10).

## 1. Цель и критерий

Три внешних источника снимаются машинно и воспроизводимо, без записи в чужие данные:
13 хостов (DNS/TLS/HTTP), сроки из `SERV_URIST\01_Картотека\DL`, отпечаток «до/после».
Критерий — все `checks` из `spec.yaml` с exit 0, `red_hosts >= 5`, `fingerprint changed=0`,
`pytest >= 1558 passed`.

## 2. Что сделано

| Задача | Файл | Что внутри |
|---|---|---|
| T1 | `data/domains.yaml` | 13 записей `{slug, host, registry_row, note}` в фиксированном порядке: 11 строк реестра + `n8n.aiartel.ru` + `www.aiartel.ru` |
| T1 | `data/fixtures/dl/DL-2099-000{1..5}.md` | 5 синтетических карточек: просрочка/горизонт/missed/done/paused; ни компании, ни ФИО, ни реального срока |
| T1 | `spec.yaml` | вход + `sha256` канонического JSON (`961f9a0e…`), вариант «своп», метрики, вердикт объявлен до прогона |
| T1 | `brief.md` | цель, границы, команды, офлайн-контур на фикстуре |
| T2 | `scripts/probe_domains.py` | DNS `getaddrinfo`; TLS `ssl`+`getpeercert` (notAfter, issuer, verify-error), для недоверенного сертификата — дата и CN из DER; HTTP `urllib` без редиректа; дни до истечения; `--check` без сети, `--out`, `--timeout 8`, `--emit-fixture`, `--workers` (4), бюджет хоста |
| T3 | `scripts/collect_deadlines.py` | frontmatter `DL/*.md`; `status in (open, missed)`; `days_left` от **явного** `--as-of`; сортировка просрочка→ближайшие; `--horizon 30`; `--source` (живой `SERV_URIST` / `data/fixtures/dl`); `source_fingerprint` до/после |
| T4 | `scripts/fingerprint.py` | sha256 по глобам `SERV_URIST\01_Картотека\DL\*.md` + `SERV_WEB\00_Реестры\*.md`; `--snapshot`, `--compare` |

Что не трогал: `src/prokop/**`, `bench/**`, `SERV_*`/`PRO_*`/`OBS_*`/`DB_*` (только чтение),
`src/pyproject.toml` (версия 0.6.0). Новых зависимостей нет: stdlib + PyYAML (уже в проекте).

## 3. Чем проверено

`probe_domains.py --check` → `hosts=13`, строки реестра `11/11`, слаги `13`,
`data_sha256=961f9a0ec5ca8b1672b08eed892b4f5b60c751582bdbf2eda280ef24ceeb8ff9`
совпадает с `spec.input.sha256`, exit 0, сеть не использовалась.

`probe_domains.py --data … --out work/probe.json` → exit 0, 13 записей, `red=10`,
`wall=27.19s` (в других прогонах 3,7–12 с), `probe_sha256=720abbae…`.
Красные (10 из 13):

| Хост | Красное | Факт |
|---|---|---|
| kgorn.ru | tls_expired | серт `www.kgorn.ru` истёк 2024-10-05 (−800 дн.) |
| www.aiartel.ru | tls_expired | серт `*.aiartel.ru` истёк 2026-10-16 (−59 дн.) — совпадает с реестром |
| n8n.aiartel.ru | tls_mismatch | серт чужого имени (CN `amd.com`), дефолт VPS |
| iz-blokov.ru, lxbxh.ru | http_404 | сайтов нет |
| pianokultura.ru, svo-bo-da.ru, fjord-agency.ru, tsvyazy.ru, mikrodev.ru | dns | не резолвятся |

Зелёные: right-digits.ru (301, LE до 2027-02-12, 60 дн.), otdel-m-reshaet.ru (200),
aiartel.ru (200, до 2027-02-14), iz-blokov/lxbxh — TLS ок (до 2027-03-10 / 2027-01-17).

`collect_deadlines.py --source D:\YandexDisk\SERV_URIST\01_Картотека\DL --as-of 2026-12-13` →
exit 0, `total=148`, `open=131`, `missed=5`, `in_scope=136`, `overdue=54`,
`by_horizon(<=30)=52`, сортировка ok, `source_unchanged=True`,
`source_fingerprint=7c3b8aee…`. Офлайн-фикстура: `5 / in_scope 3 / overdue 2 / horizon 1`.

`fingerprint.py --snapshot fp_before` → `fingerprint.py --snapshot fp_after --compare fp_before` →
`changed=0 added=0 removed=0 files=152`, `digest=0216545f…` до и после.

`cd src; python -m pytest tests -q` → `1558 passed, 1 skipped` (0 failed).

Регулярные проверки кода: `ruff check` — All checks passed, `ruff format --check` — 3 files already formatted.
Сверка DER-парсера с `getpeercert()` на 5 проверенных сертификатах — дата и CN совпали (mismatches: 0).

## 4. Риски и расхождения

- **«4 хоста без DNS» — фактически 5**: pianokultura, svo-bo-da, fjord-agency, tsvyazy, mikrodev
  (mikrodev в реестре ещё и «не зарегистрирован», WHOIS «No entries found»). Метрика `dns >= 4` проходит,
  но ожидание в задании занижено на один.
- **404 два, а не один**: `lxbxh.ru` тоже 404 (в реестре отмечено).
- **Время пробы зависит от сети**: на здоровом канале 3,7–12 с; в момент сетевых провалов
  последовательная проба доходила до 74–88 с. Добавлены пул потоков (4) и бюджет хоста
  (`2 × --timeout`), после чего записанные прогоны укладываются в 27 с. Порог 60 с держится,
  но при деградации канала проба может приблизиться к нему — это свойство сети, а не кода.
- **`probe_sha256` устойчив при здоровой сети** (5 прогонов подряд дали один и тот же хеш при
  прежней схеме полей), но при таймаутах отличается: у `n8n.aiartel.ru` ошибка плавает между
  `tls_mismatch` и `tls_timeout` (в реестре это же и записано: «443 таймаут у n8n»).
  Поэтому «детерминизм» — это гарантия формата и сортировки, а не неизменности фактов сети.
- **Дата истечения недоверенного сертификата** берётся из DER: у части хостов при перегрузе
  диагностическое рукопожатие не проходит, и `not_after` остаётся `null` (у `tls_error` это не влияет).
- **ПДн**: из карточек сроков в машинный вывод не переносятся `title`/`what`/`basis` (там ФИО и
  детали дел); в `work/deadlines.json` только `id/status/date/days_left/case/owner/file`.
- Запись в `SERV_URIST` не выполнялась (только чтение): `fingerprint changed=0` и
  `source_unchanged=true` в самом `deadlines.json`.

## 5. Для приёмки

```powershell
cd D:\HARNESS\prokop            # ветка feat/m4-swarms, HEAD b480407
python experiments\2026-12-16_M4-swarms\scripts\probe_domains.py --check --data experiments\2026-12-16_M4-swarms\data\domains.yaml
python experiments\2026-12-16_M4-swarms\scripts\fingerprint.py --snapshot experiments\2026-12-16_M4-swarms\work\fp_before.json
python experiments\2026-12-16_M4-swarms\scripts\probe_domains.py --data experiments\2026-12-16_M4-swarms\data\domains.yaml --out experiments\2026-12-16_M4-swarms\work\probe.json
python experiments\2026-12-16_M4-swarms\scripts\collect_deadlines.py --source D:\YandexDisk\SERV_URIST\01_Картотека\DL --as-of 2026-12-13 --out experiments\2026-12-16_M4-swarms\work\deadlines.json
python experiments\2026-12-16_M4-swarms\scripts\fingerprint.py --snapshot experiments\2026-12-16_M4-swarms\work\fp_after.json --compare experiments\2026-12-16_M4-swarms\work\fp_before.json
cd src; python -m pytest tests -q
```

Ожидаемо: `check` → 13/13 и 11/11; `probe` → exit 0, 13 записей, красных ≥ 5 (expired 2,
mismatch 1, dns 5, 404 2); `deadlines` → `total=148, overdue=54`; `fingerprint` → `changed=0`;
`pytest` → `1558 passed, 0 failed`. Логи прогона — `experiments\2026-12-16_M4-swarms\logs\`.
Пуш: `gitverse` и `origin`, ветка `feat/m4-swarms` (`ce1ccdb..b480407`); `main` = `f920fa4`.

---

# Handoff · M4, волна 2 (0.7.0): два графа-роя · роль кодер

Ветка `feat/m4-swarms` поверх `d1839ec`. Задачи T5 (`sweep-domains`) и T6 (`legal-deadlines`).
`src/prokop/**`, `bench/**`, `SERV_*` — не тронуты; версия не бампалась (0.7.0 — T10).

## 1. Цель и критерий

Два роя собираются из DSL графа, проходят `graph validate` без замечаний, а форма роя
проверяется машиной: 13 веток/лимит 3/15 шагов/`max_steps=32` у доменов; развилка
«есть просрочка» и гейт записи только в режиме `M4_WRITE=1` у сроков.

## 2. Что сделано

| Задача | Файл | Что внутри |
|---|---|---|
| T5 | `graphs/_common.py` | `slug()` по `^[a-z0-9][a-z0-9_-]{0,63}$`; загрузчики `domains.yaml`/`probe.json`/`deadlines.json` по `M4_DOMAINS`/`M4_PROBE`/`M4_DEADLINES` с дефолтами; шаблоны целей и контекстов; контракт сводки `VERDICT=OK\|WARN\|FAIL;EVIDENCE=…` (`SUMMARY_CONTRACT`, `summary_ok`, `parse_summary`); `sys_path()`; досье хоста и дайджест сроков |
| T5 | `graphs/sweep-domains.py` | `build() -> Graph`: 13 `step` (role=leaf, `context` — досье из пробы), `fan_out(limit=3)`, `consolidate` (`context_from` 13 id), `report`; `max_steps=32` |
| T6 | `graphs/legal-deadlines.py` | `build(write=None)`, режим из `M4_WRITE` (0/1): `triage → when(escalate) → report`; при записи — `wait(approve_write)` и `step(write_request)` (только payload, без исполнения) |
| T5/T6 | `handoff.md` | этот раздел (предыдущий — волна 1, не переписан) |

`build()` доменов — чистая функция: ни `now()`, ни `random`, ни абсолютных путей в `goal`/`context`
(проверено: ни в одной ветке нет `D:\`/`D:/`); порядок веток = порядок `domains.yaml`.

## 3. Чем проверено

```text
prokop --json graph validate ...\graphs\sweep-domains.py
  {"ok": true, "codes": [], "structure_hash": "2e6659cdda21d96895efbc87068e4622a3cfdb42ef429a423c9cc0f82419699b"}
  веток 13 · limit 3 · step_count 15 · max_steps 32 · hash совпал в двух запусках

prokop --json graph validate ...\graphs\legal-deadlines.py            (read-only)
  {"ok": true, "codes": [], "structure_hash": "5b569fe4c17be8859c3fed56eaf3c557c69567d8a61c0033e8ed0fa21a17206d"}
  узлы triage/escalate/report (+escalation_note|routine_note), шагов 4, узла approve_write нет

M4_WRITE=1 prokop --json graph validate ...\graphs\legal-deadlines.py
  {"ok": true, "codes": [], "structure_hash": "a44e89215cfdc33b39b1058a09ace754cb5bc5cb39053e81d9fdd9576a97af39"}
  узлы triage/escalate/report/approve_write/write_request, шагов 5, гейт attention="юрист / человек"

стабильность: по два запуска в каждом режиме → хеш одинаков; read-only ≠ write
pytest: 1558 passed, 1 skipped, 0 failed
openspec validate --all --strict: 25 passed, 0 failed
ruff check / ruff format --check: All checks passed / already formatted
деградация входа: без work/probe.json → ok:true; без work/deadlines.json → ok:true
```

## 4. Риски и расхождения

- **`sys.path.insert(0, Path(__file__).parent)` в буквальном виде не работает**: в Python 3.13
  импорт не видит объекты `Path` в `sys.path` (проверено — `ModuleNotFoundError: _common`).
  В обоих графах стоит `sys.path.insert(0, str(Path(__file__).parent))`.
- **`title` в дайджесте сроков пуст**: `work/deadlines.json` волны 1 не содержит `title`
  (T3 сознательно не переносил заголовки — там ФИО), поэтому дайджест идёт по
  `id/date/days_left/owner/case` и честно пишет, что заголовков нет. Код поддерживает
  `title` с обрезкой до 120 символов и подставит его, как только поле появится в срезе.
- **`structure_hash` зависит от данных**: движок включает `context` в хеш, а контекст несёт
  дайджест/досье. Хеш стабилен при неизменных `probe.json`/`deadlines.json` (это и проверено),
  но изменится при обновлении среза — это свойство модели графа, а не нестабильность сборки.
- **`wait` не считается шагом**: в режиме записи шагов 5 (triage, escalation_note, routine_note,
  report, write_request), верхнеуровневых узлов 5 вместе с гейтом. `step_count()` про гейт не знает.
- **Запись в `SERV_URIST` графом не выполняется никогда**: `write_request` только формирует
  payload, гейт `approve_write` ждёт человека; исполнение — отдельный change.
- **Нет `data/domains.yaml` → граф не собирается**: файл коммитится вместе с графом, поэтому
  это не деградация, а явная ошибка входа (CLI: «файл графа не загрузился»).

## 5. Для приёмки

```powershell
cd D:\HARNESS\prokop
prokop --json graph validate experiments\2026-12-16_M4-swarms\graphs\sweep-domains.py
prokop --json graph validate experiments\2026-12-16_M4-swarms\graphs\legal-deadlines.py
$env:M4_WRITE="1"; prokop --json graph validate experiments\2026-12-16_M4-swarms\graphs\legal-deadlines.py
cd src; python -m pytest tests -q
cd ..; openspec validate --all --strict
```

Ожидаемо: `ok:true` и `codes:[]` во всех трёх validate; `5b569fe4…` (read-only) ≠ `a44e8921…` (write);
`2e6659cd…` у доменов; `pytest` 1558 passed; openspec 25 passed. Логи — `logs\g1..g5*.log`.


---

# Handoff · M4, волна 3 (0.7.0): харнесс прогона и офлайн-тест · роль кодер

Ветка `feat/m4-swarms` поверх `fcad0dc`. Задачи T7 (`run.py` + `scripts/check_report.py`)
и T9 (`src/tests/test_m4_graphs.py`). `src/prokop/**`, `bench/**`, `SERV_*` не тронуты
(живые контуры только читались), версия не бампалась.

## 1. Цель и критерий

Два роя исполняются на живом runtime с машинным учётом (токены, стоимость, пик детей,
глубина) и без записи в чужие контуры; отчёт проверяется независимым чекером против
машинного среза; сборка графов закреплена офлайн-тестом.

## 2. Что сделано

| Задача | Файл | Что внутри |
|---|---|---|
| T7 | `run.py` | `--graph sweep-domains\|legal-deadlines`, `--write`, `--rebuild`, `--validate-only`, `--resume RUN_ID`, `--approve-gate`. Порядок: отпечаток «до» → данные (probe/collect при `--rebuild`) → профиль `work/<граф>/profile/config.yaml` → `GraphRunner` напрямую → сэмплер `runtime.engine.list()` каждые 0.25 с → `results.jsonl` → `report.md` (+копия в `work/<граф>/`) → отпечаток «после» → `evidence.json`/`evidence.ok` |
| T7 | `scripts/check_report.py` | Независимая сверка отчёта: 13 строк, значения из `probe.json`, запрет `OK` при `tls_error`/`dns_error`, пересчёт `P0`/`P1`/`Красных`; для сроков — пересчёт `В области/Просрочек/В пределах N дней` и строк таблицы |
| T9 | `src/tests/test_m4_graphs.py` | 7 офлайн-тестов: валидность обоих графов, 13 веток/limit 3/15 шагов/`max_steps` 32, сведение читает 13 веток, порядок слагов = реестр, хеш стабилен и различается между режимами, гейт только в write |
| T9 | `data/fixtures/probe.json`, `data/fixtures/deadlines.json` | Синтетические фикстуры для офлайна (тестовые IP из TEST-NET, без реальных данных) |
| T7 | `report.md`, `results.jsonl` | Артефакты прогонов (отчёт последнего графа + журнал всех прогонов) |

Профиль прогона (пишется харнессом в `work/<граф>/profile/config.yaml`): `toolsets.enabled: [core]`,
`subagents{enabled: true, max_depth: 2, max_children: 3, child_iteration_budget: 3,
child_wall_seconds: 60, tree_wall_seconds: 600, tree_cost_budget: 0.05, delivery_max_turns: 4}`,
`security.commands.deny: ["*"]`, `learning.enabled: false`, `memory.provider: builtin`.
Домашний каталог профиля = `work/<граф>/profile`, поэтому CLI видит то же хранилище:
`PROKOP_HOME=work/<граф> PROKOP_PROFILE=profile prokop gates …`.

## 3. Чем проверено (фактический вывод)

```text
python run.py --graph sweep-domains
  exit 0 · status=done · steps=15 · spawned=13 (всего детей 15) · peak=3 · depth=1
  cost=$0.0038 · tokens 8487/3386 · wall=18.6 s · fingerprint changed=0
  report.md: Проверено 13 · Красных 10 · P0 8 · P1 2 · 13 строк таблицы · задачи P0/P1 названы
python scripts/check_report.py --graph sweep-domains
  [check_report] OK: report.md сходится с данными графа sweep-domains (exit 0)

python run.py --graph legal-deadlines            (read-only)
  exit 0 · status=done · steps=3 · spawned=3 · depth=1 · cost=$0.0020 · fingerprint=0
  report.md: «В области 136 · Просрочек 54 · В пределах 30 дней 52» — пересчёт по deadlines.json
  check_report --graph legal-deadlines → OK (читает архив work/legal-deadlines/report.md)

python run.py --graph legal-deadlines --write
  exit 3 · status=paused · steps=3 · gate_id=09a721f16abc4c4bb483338ed0dc87fb (в results.jsonl)
  prokop gates list --status pending → гейт wait:approve_write, subject «юрист / человек»
  prokop gates answer 09a721f1… --by «человек: приёмка M4» → status=approved
  python run.py --graph legal-deadlines --write --resume m4-20261213-233442
  exit 0 · status=done · steps=4 (добавился write_request) · spawned=1 · cost=$0.0005

cd src; python -m pytest tests/test_m4_graphs.py -q   → 7 passed (0.76 s, без сети и модели)
cd src; python -m pytest tests -q                     → 1565 passed, 1 skipped, 0 failed
ruff check / ruff format --check                      → All checks passed / already formatted
```

Каждый прогон пишет `evidence.json` + маркер `evidence.ok` с проверками
(`spawned_is_13`, `peak_children_le_3`, `max_depth_is_1`, `status_done`, `report_ok`,
`fingerprint_changed=0`). Логи — `logs\r1..r5*.log`, `logs\t9_pytest_full.log`.

## 4. Риски и расхождения — прямо

- **Сводка ребёнка приходит без `subagent_id`** (`SessionRuntime._spawn` → `run_child` →
  `SubagentResult(subagent_id=None)`), а `GraphRunner` адресует сводки по этому id — шаг
  ждёт «свою» сводку вечно. Проверено прямым вызовом `engine.delegate`: `status=done,
  summary=«Молоко», subagent_id=None`; прогон через `GraphRunner` с живым runtime повисает
  на первом шаге. Править `src/prokop` нельзя (граница задачи), поэтому харнесс оборачивает
  runtime адаптером `IdRoutingRuntime`: сопоставляет сводку с ожидающим поручением по паре
  (цель, контекст), FIFO. В `evidence.json` видно `completion_ids_synthesized`. **Следствие:
  CLI `prokop graph run|resume` с живым runtime сейчас висит на первом шаге** — это дефект
  для T10/BACKLOG, а не для этого харнесса. Поэтому `graph resume` в приёмке выполняется
  через `run.py --resume` (тем же хранилищем и тем же графом), а гейт подтверждается
  штатной командой `prokop gates answer`.
- **`spawned=13` ≠ полный счёт детей 15**: в графе каждый шаг — делегирование, поэтому
  кроме 13 веток порождаются `consolidate` и `report`. План требует `spawned=13` —
  это «дети веток» (рой); полный счёт движка лежит рядом в `spawned_total` и в
  `evidence.json.snapshot.spawned`. Обе цифры в одной строке `results.jsonl`, вранья нет.
- **`cost` — оценка по тарифам deepseek-chat** (0.28/0.42 USD за 1M токенов, как в B2/B3),
  а не счёт провайдера; за прогон роя это ≈ $0.004, дерево ограничено `tree_cost_budget: 0.05`.
- **Отчёт сроков без заголовков карточек**: `deadlines.json` волны 1 не содержит `title`
  (в карточках ФИО), поэтому таблица идёт по `id/date/days_left/owner/case`, и агент
  предупреждён «названия не выдумывай».
- **`report.md` в корне — отчёт последнего прогона**; копии по графам лежат в
  `work/<граф>/report.md`, и `check_report.py` сам берёт архив, если корневой отчёт
  принадлежит другому графу (иначе проверка после переключения графа ложно падала бы).
- **`legal-deadlines` в режиме записи не пишет в картотеку вообще**: `write_request` только
  формирует payload, гейт ждёт человека; фактическая запись — отдельный change.

## 5. Для приёмки

```powershell
cd D:\HARNESS\prokop
python experiments\2026-12-16_M4-swarms\run.py --graph sweep-domains
python experiments\2026-12-16_M4-swarms\scripts\check_report.py --graph sweep-domains
python experiments\2026-12-16_M4-swarms\run.py --graph legal-deadlines
python experiments\2026-12-16_M4-swarms\run.py --graph legal-deadlines --write   # exit 3 + gate_id
cd src; python -m pytest tests/test_m4_graphs.py -q
cd src; python -m pytest tests -q
```

Ожидаемо: sweep — exit 0, `spawned=13`, `peak_children<=3`, `max_depth_reached=1`,
`fingerprint_changed=0`, отчёт 13 строк и ≥5 красных; `check_report` — exit 0; legal read-only —
exit 0 и «Просрочек: 54» = пересчёт; legal `--write` — exit 3, `status=paused`, `gate_id`;
тесты — 7 passed и 1565 passed. Продолжение записи: `prokop gates answer <gate_id>` (человек),
затем `run.py --graph legal-deadlines --write --resume <run_id>`.

---

## Дополнение: дефект адресации сводок закрыт

Пункт 4.1 выше («CLI `graph run|resume` висит на первом шаге») больше не действует.

- **Причина:** `DelegationEngine._run_child` ставил `subagent_id` только в ветках
  остановки и ошибки; успешная сводка приходила с `subagent_id=None`, а `GraphRunner`
  адресует сводки по этому id — шаг ждал «свою» вечно.
- **Движок:** `_run_child` теперь всегда ставит `result.subagent_id = record.id`
  (единственный автор правильного id — тот же, кто вернул его делегатору);
  свёртка пакета адресуется по `delegation_id`.
- **Раннер:** основной путь — по id; страховка — сводка без id ищется по паре
  (цель, контекст), затем по единственной безадресной. Зависания больше нет даже
  со сторонним движком без id.
- **Тесты:** `test_graph_finishes_on_live_session_runtime` (3 шага, живой
  `SessionRuntime` с подменённым транспортом, жёсткий срок 15 с),
  `test_live_runtime_fan_out_matches_summaries_to_branches` (3 ветки не путают сводки),
  `test_graph_falls_back_to_goal_and_context_when_engine_drops_id`,
  `test_engine_sets_subagent_id_on_successful_summary`,
  `test_consolidated_batch_is_addressable_by_delegation_id`.
- **Живьём:** `prokop --json graph run graphs/legal-deadlines.py` (без адаптера)
  → exit 0, `status=done`, `steps=3`, у каждого узла свой `subagent_id` (14,5 с).
  Прогон роя через `run.py --graph sweep-domains` → exit 0, `spawned=13`, `peak=3`,
  `depth=1`, `fingerprint_changed=0`, и в `evidence.json`
  `completion_ids_synthesized: 0` — адаптер `IdRoutingRuntime` больше не работает,
  остаётся страховкой.
- Полный прогон: **1570 passed, 1 skipped, 0 failed**; `openspec validate --all --strict` — 25 passed.

---

## Правки по G4 (`accept`) — до архива и коммита

- **Purpose спеки `graph`** заполнен по факту (DSL, валидатор, раннер, `wait`/`resume`,
  CLI `graph` и рои M4) — заглушки `TBD` в `openspec/specs/graph/spec.md` больше нет.
- **`spawned` в журнале больше ничего не маскирует**: `results.jsonl` пишет фактический
  `spawned`/`spawned_total` (15 у роя: 13 веток + сведение + отчёт), рядом
  `branches` (структурный размер роя, 13) и `spawned_branches` (13). `evidence.json`
  проверяет `spawned_matches_steps` — перепорождение (`spawned_total > steps`) валит
  `evidence.ok`, а не прячется за `min()`.
- **Строка журнала объясняет хеш**: добавлены `as_of`, `source_fingerprint`
  (`probe_sha256` у пробы, `source_fingerprint` у сроков) и `data_sha256` — видно, какой
  срез данных дал такой `structure_hash`.
- **Офлайн-тест падает, а не пропускается**: `tests/test_m4_graphs.py` при отсутствии
  графов/фикстур даёт `fail` с перечнем отсутствующего (плюс отдельный
  `test_experiment_present`); `pytest.skip` убран.
- **Комментарий в `DelegationEngine._run_child`** уточнён: id выдаётся в движке
  (`record.id`) и уходит делегатору, а результат ребёнка возвращается из `_spawn` уже
  без id — перенос делается в единственном месте, где совпадают запись реестра и
  результат.
- **`report.md` в корне — sweep** (последний прогон): 13 строк, «красных 10, P0 8, P1 2»,
  колонки без `owner`, персональных данных нет (проверено поиском `owner`/`CASE-` — 0).
- Прогон после правок: exit 0, `steps=15`, `spawned=15`, `peak=3`, `depth=1`,
  `fingerprint_changed=0`, ≈$0.0045, срез `2026-12-13T19:56:49Z`;
  `check_report` — OK. Тесты: **1571 passed**, 1 skipped; `openspec validate --all
  --strict` — 26 passed.
