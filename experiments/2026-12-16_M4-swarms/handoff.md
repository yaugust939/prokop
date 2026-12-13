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

