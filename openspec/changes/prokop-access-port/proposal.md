# Change: prokop-access-port

## Why

Домен доступа (`quota` + `promo`, ~5 176 строк) попал в ядро вне OpenSpec и
сделал обязательным то, что свойством универсального ядра не является:
`Gateway(run_turn)` из README/GUIDE падал с `QuotaRequiredError`, а поведение
ядра зависело от бизнес-данных кампании (планы, промокоды, бюджет 50 000 ₽).
Аудит 2026-12-12 (P0-2, P1-1, P1-2, P1-3) показал три следствия: у
обязательного поведения нет спеки, домен без производственной точки сборки,
и сломан публичный контракт библиотеки. Одновременно в самом домене остались
две угрозы деньгам (fail-open `reserve` и TOCTOU `campaign_status`), а
инструмент `run_command` существовал только как политика в диспетчере без
самого инструмента.

## What Changes

- **Домен вынесен.** `quota` и `promo` переезжают в отдельный пакет
  `prokop_access` (`src/prokop_access/`), туда же — бизнес-доки и таблица
  «план → наборы» с набором `pro`. Ядро `prokop` больше не импортирует форк
  и не содержит квотной лексики.
- **Шов `hooks` в ядре.** Гейтвей получает домен-нейтральные хуки
  `before_turn`/`after_turn`/`abort_turn`/`keepalive` и `budget_factory`.
  `before_turn → None` — ход разрешён; исключение — ход не выполняется.
  Остальные хуки не роняют ход.
- **Удалён контракт квот из ядра.** Убраны `require_quota`,
  `plan_resolver`, `policy`, `pricing`, `audit`, `quota_heartbeat_seconds`,
  поле `quota_error`, `QuotaRequiredError`; дефолт `Gateway(run_turn)` снова
  рабочий.
- **`run_command` в наборе `coding`.** argv без оболочки, отказ на
  shell-метасимволах, `cwd` внутри рабочего корня, деструктив → `DENY/ASK`,
  аудит с маскировкой секретов. В `core` инструмента нет.
- **Закрыты денежные дефекты домена.** `reserve` fail-closed по закрытому
  резерву и по чужому `user_key`; активация под `RLock` с повторной проверкой
  бюджета кампании внутри `BEGIN IMMEDIATE`.
- **CLI.** Тарифы и бюджет хода приходят из обвязки через провайдеры
  `Context`; ядро не импортирует политику квот и без тарифов считает
  себестоимость нулевой.
- **Релиз 0.1.1.** Версия, CHANGELOG, README/GUIDE/FAQ/PARITY/PRODUCT_SPEC,
  CI-шаг `openspec validate --all --strict`, проверка editable-install/колеса.

## Capabilities

### New Capabilities

Новых возможностей ядра нет: домен доступа живёт вне спецификаций ядра и
подключается снаружи через шов.

### Modified Capabilities

- `gateway`: добавлен шов ограничений хода и `budget_factory`; удалён
  контракт квот (`require_quota`, `plan_resolver`, `policy`, `pricing`,
  `audit`, `quota_heartbeat_seconds`, `quota_error`).
- `tools`: инструмент `run_command` (argv, `cwd` внутри корня, деструктив →
  `DENY/ASK`, политика и аудит с маской секретов), набор `coding`, поведение
  `all`/`*`; планы и `pro`/`allows_heavy` — вне ядра.
- `cli`: тарифы и бюджет хода — опциональные провайдеры `Context`; команда
  хода не импортирует политику квот.

## Impact

- **Код:** `gateway/engine.py`, `gateway/guard.py`, `gateway/hooks.py`,
  `gateway/__init__.py`, `cli/commands.py`, `loop/turn.py`, `tools/toolsets.py`,
  `tools/command.py`, `tools/dispatcher.py`, `tools/safety.py`,
  `backends/base.py`, `backends/local.py`; новый пакет `prokop_access/*`
  (`quota`, `promo`, `plans`, `hooks`, `gateway`).
- **Публичный API (ломающее):** параметры `Gateway` `require_quota`,
  `policy`, `pricing`, `plan_resolver`, `quota_cost_estimate`,
  `quota_heartbeat_seconds`, `audit` удалены; `HandleResult.quota_error`
  переименован в `turn_note`; `SessionGuard(quota=...)` удалён. По semver это
  ломающее изменение, но выпускается как **0.1.1** по решению владельца:
  это исправление дефолта (возврат к документированному `Gateway(run_turn)`),
  а не новая функциональность; для 0.x допустимо, отмечено в CHANGELOG.
- **Спеки:** дельты `gateway`, `tools`, `cli`; main-спеки синхронизированы
  вручную. Архивация change — после приёмки (T7), без повторного применения
  дельт.
- **Документация:** README/GUIDE/FAQ/PARITY/PRODUCT_SPEC, `CHANGELOG.md`,
  бизнес-доки в `prokop_access/docs`.
- **Данные:** формат `quota.db`/`promo.db` не меняется; путь `quotas.yaml`
  следует за пакетом.
- **Зависимости:** без новых (stdlib + уже объявленные).

## Non-goals

- Межпроцессная атомарность `quota.db` ↔ `promo.db`: `RLock` и повторная
  проверка закрывают только процесс; остаточный риск фиксируется, а не
  устраняется.
- Изменение семантики `commit` после `reap` (cost пишется отдельным событием).
- Полноценный sandbox для `run_command`: политика — совещательный слой,
  `cwd`-ограничение — проверка пути, не jail.
- Перенос `prokop_access` в отдельный репозиторий (следующий этап).
- Пуш в GitVerse и архивация change (T7, роль `gitverse`).
- Новые платформы и роутинг провайдеров.
