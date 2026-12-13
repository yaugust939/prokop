## 1. Вход, спека, фикстуры (T1)

- [x] 1.1 `data/domains.yaml`: 13 записей `{slug, host, registry_row, note}` в
  фиксированном порядке — 11 строк реестра `SERV_WEB` плюс `n8n.aiartel.ru` и
  `www.aiartel.ru`; версия/`as_of`/`registry_rows` в шапке — факт: `--check` печатает
  13 хостов, слаги уникальны, строки реестра 11/11.
- [x] 1.2 `data/fixtures/dl/DL-2099-0001..0005.md`: пять синтетических карточек
  (просрочка, горизонт, `missed`, `done`, `paused`) — без компаний, ФИО и реальных
  сроков — факт: фикстура даёт `total=5, in_scope=3, overdue=2, by_horizon=1`.
- [x] 1.3 `spec.yaml`: замороженный вход с `sha256` канонического JSON
  (`961f9a0e…`), вариант «своп» (обратный порядок входов), метрики и правило вердикта
  объявлены **до** прогона — факт: `probe_domains.py --check` сверяет `sha256` входа
  со `spec.yaml` и падает при расхождении.
- [x] 1.4 `brief.md`: цель, контекст, границы (read-only, без новых зависимостей),
  команды приёмки и офлайн-контур на фикстуре.

## 2. Проба доменов (T2)

- [x] 2.1 `scripts/probe_domains.py`: DNS `getaddrinfo`, TLS `ssl`+`getpeercert`
  (дата, издатель, ошибка проверки), для непроверенного сертификата — дата и CN из DER,
  HTTP `urllib` без редиректа, дни до истечения, пул потоков и бюджет хоста.
- [x] 2.2 Режимы: `--check` (валидация без сети, 13 записей, покрытие 11/11, сверка
  `sha256`), `--out`, `--timeout 8`, `--emit-fixture`, `--workers` — факт: exit 0,
  проба 13 записей за 3.7–27 с, `probe_sha256` устойчив при здоровой сети.
- [x] 2.3 Классификация красного: `tls_expired` (kgorn.ru — серт `www.kgorn.ru` истёк
  2024-10-05, `www.aiartel.ru` — `*.aiartel.ru` истёк 2026-10-16), `tls_mismatch`
  (`n8n.aiartel.ru` — серт чужого имени, CN `amd.com`), `dns` (5 хостов),
  `http_404` (`iz-blokov.ru`, `lxbxh.ru`) — факт: 10 красных из 13.

## 3. Сроки картотеки (T3)

- [x] 3.1 `scripts/collect_deadlines.py`: frontmatter `DL/*.md`, область
  `status in (open, missed)`, `days_left` от **явного** `--as-of`, сортировка
  «просрочка → ближайшие», `--horizon 30`, `--source` (живой `SERV_URIST` или фикстура).
- [x] 3.2 Read-only гарантия: `source_fingerprint` до и после, `source_unchanged=true` —
  факт: 148 карточек, `in_scope=136`, `overdue=54`, `by_horizon=52`, источник не изменён.
- [x] 3.3 Без ПДн: в машинный вывод идут только `id/status/date/days_left/case/owner/file`;
  `title`/`what`/`basis` не переносятся (в карточках встречаются ФИО).

## 4. Отпечаток контуров (T4)

- [x] 4.1 `scripts/fingerprint.py`: sha256 по глобам `SERV_URIST/01_Картотека/DL/*.md`
  и `SERV_WEB/00_Реестры/*.md`, `--snapshot`, `--compare`, `--list` — факт: 152 файла,
  `digest=0216545f…`, `changed=0 added=0 removed=0`.

## 5. Граф роя доменов (T5)

- [x] 5.1 `graphs/_common.py`: правило слага `^[a-z0-9][a-z0-9_-]{0,63}$`, загрузчики
  входов по `M4_DOMAINS`/`M4_PROBE`/`M4_DEADLINES` с дефолтами, шаблоны целей и
  контекстов, контракт сводки `VERDICT=OK|WARN|FAIL;EVIDENCE=…`, `sys_path()`,
  досье хоста и дайджест сроков.
- [x] 5.2 `graphs/sweep-domains.py`: `build() -> Graph` — 13 шагов-веток (`role=leaf`,
  контекст — досье из `probe.json`), `fan_out(limit=3)`, `consolidate` с
  `context_from` всех 13 веток, `report`; `max_steps=32` — факт: `step_count()=15`,
  `structure_hash=2e6659cd…`, валидация чистая.

## 6. Граф роя сроков (T6)

- [x] 6.1 `graphs/legal-deadlines.py`: `build(write=None)`, режим из `M4_WRITE`;
  `triage` (дайджест ≤30 ближайших, сводка `OPEN/OVERDUE/P0`) → `when(escalate)` по
  `ctx.summary('triage')` → `report`; при записи — `wait(approve_write)` и
  `write_request` (только payload).
- [x] 6.2 Факт: чтение — 4 шага, `hash=5b569fe4…`; запись — 5 шагов,
  `hash=a44e8921…`; гейта `approve_write` в чтении нет, в записи есть.

## 7. Харнесс прогона (T7)

- [x] 7.1 `run.py`: fingerprint «до» → данные (`--rebuild` пересобирает) → профиль
  `work/<граф>/profile/config.yaml` → `GraphRunner` напрямую → сэмплер
  `runtime.engine.list()` 0.25 с → `results.jsonl` → `report.md` → fingerprint «после»
  → `evidence.json`/`evidence.ok`; режимы `--write`, `--rebuild`, `--validate-only`,
  `--resume`, `--approve-gate`.
- [x] 7.2 Профиль прогона: `toolsets [core]`, `security.commands.deny ["*"]`,
  `subagents{max_children 3, child_iteration_budget 3, child_wall_seconds 60,
  tree_wall_seconds 600, tree_cost_budget 0.05, delivery_max_turns 4}`,
  `learning.enabled false`, `memory.provider builtin`.
- [x] 7.3 `scripts/check_report.py`: 13 строк, значения из `probe.json`, запрет `OK`
  при `tls_error`/`dns_error`, пересчёт `P0/P1/Красных`; для сроков — пересчёт
  «В области/Просрочек/В пределах N дней» и строк таблицы; берёт архив
  `work/<граф>/report.md`, если корневой отчёт от другого графа.
- [x] 7.4 Факт прогонов: `sweep-domains` — exit 0, `steps=15`, `spawned=13`
  (`spawned_total=15`), `peak_children=3`, `max_depth_reached=1`, ≈$0.004,
  `fingerprint_changed=0`, отчёт «13 / красных 10 / P0 8 / P1 2»; `legal-deadlines` —
  exit 0, «просрочек 54» = пересчёт; `--write` — exit 3, `status=paused`, `gate_id` в
  журнале; после ответа человека `--resume` — exit 0, 4 шага.

## 8. Офлайн-тест графов (T9)

- [x] 8.1 `src/tests/test_m4_graphs.py` (7 тестов): оба графа валидны; 13 веток /
  `limit=3` / 15 шагов / `max_steps=32`; сведение читает 13 веток; порядок слагов =
  порядок реестра; `structure_hash` стабилен и различается между режимами; гейт только
  в записи.
- [x] 8.2 Фикстуры для офлайна: `data/fixtures/probe.json` (13 записей, IP из
  TEST-NET) и `data/fixtures/deadlines.json` (синтетика) — тест не читает `SERV_*` и
  не тратит токены — факт: 7 passed за 0.8 с.

## 9. Фикс адресации сводок (найден на живом прогоне)

- [x] 9.1 Причина: `DelegationEngine._run_child` ставил `subagent_id` только в ветках
  `stopped`/`failed`; успешная сводка приходила с `subagent_id=None`, а `GraphRunner`
  адресует сводки по id — шаг ждал «свою» вечно (`prokop graph run|resume` вставал на
  первом шаге).
- [x] 9.2 Движок: `result.subagent_id = record.id` для любого исхода; свёртка пакета —
  по `delegation_id`. Публичные сигнатуры не менялись.
- [x] 9.3 Раннер: основной путь по id, страховка — поиск сводки без id по паре
  (цель, контекст), затем по единственной безадресной.
- [x] 9.4 Тесты: живой `SessionRuntime` с подменённым транспортом (3 шага и `fan_out`
  из 3 веток завершаются, сводки сопоставлены, `spawned` корректен), fallback по паре,
  заполнение `subagent_id` движком, адресуемость свёртки пакета — факт: 1570 passed,
  1 skipped.
- [x] 9.5 Живьём: `prokop --json graph run graphs/legal-deadlines.py` — exit 0,
  `steps=3`, у узлов заполнен `subagent_id`; харнессный адаптер `IdRoutingRuntime`
  оставлен страховкой, `completion_ids_synthesized=0`.

## 10. Релиз 0.7.0

- [x] 10.1 Версия: `src/pyproject.toml` и `src/prokop/__init__.py` = `0.7.0` —
  факт: `python -c "import prokop; print(prokop.__version__)"` → `0.7.0`,
  `tests/test_version.py` зелёный.
- [x] 10.2 `CHANGELOG.md`: раздел `[0.7.0] - 2026-12-16` (два роя, сборщики, харнесс,
  read-only профиль, гейт записи, фикс `subagent_id`, CI-тест) и «Известные
  ограничения» (запись только payload, ПДн, сеть только системный резолв, стоимость —
  оценка).
- [x] 10.3 Документация: `docs/PRODUCT_SPEC.md` — версия 0.7.0 и 1570 тестов;
  `README.md`, `docs/FAQ.md`, `docs/GUIDE.md`, `docs/PARITY.md` — цифра 1570;
  `docs/ROADMAP.md` — M4 закрыта 16.12, следующий шаг M5?; `docs/EVOLUTION.md` —
  §4 (этап 7) и §5 (блок «Рои»); `docs/GUIDE.md` — пример `graph run` и ссылка на
  `experiments/2026-12-16_M4-swarms/`; `BACKLOG.md` — W12 «сделано 16.12».
- [x] 10.4 Change **не архивируется**: архив — после ревью (G4) и интеграции, как у
  предыдущих вех — факт: `openspec/changes/prokop-m4-swarms/` лежит вне `archive/`,
  `openspec validate --all --strict` его видит (26 passed).
- [x] 10.5 Purpose базовой спеки `graph` был заглушкой («TBD - created by archiving
  change prokop-graph-m3») — заполнен по факту после `accept` от G4: DSL, валидатор,
  раннер, `wait`/`resume`, CLI `graph` и рои M4 (`sweep-domains`, `legal-deadlines`) —
  факт: `openspec/specs/graph/spec.md` больше не содержит `TBD`,
  `openspec validate --all --strict` зелёный.
- [x] 10.6 Правки по G4 до коммита: `run.py` пишет фактический `spawned` (без
  маскировки `min`), отдельно `branches`/`spawned_branches`, в строку журнала добавлены
  `as_of`/`source_fingerprint`/`data_sha256` (объясняют зависимость `structure_hash` от
  среза); проверка `spawned_matches_steps` в `evidence`; офлайн-тест при отсутствии
  графов **падает**, а не пропускается; уточнён комментарий в
  `DelegationEngine._run_child`; `report.md` в корне — отчёт `sweep-domains` без
  персональных данных.
