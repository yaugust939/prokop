# Tasks: prokop-access-port

## T1 — Снять ломающий дефолт

- [x] `Gateway(require_quota=False)` по умолчанию; `QuotaRequiredError` не
      мешает `Gateway(run_turn)` из README/GUIDE.
- [x] Импорт `prokop.quota.policy` из ядра убран (был ленивым) — вместе с выносом.

## T2 — Домен-нейтральный шов

- [x] `prokop/gateway/hooks.py`: `TurnContext`, `TurnVerdict`, протокол
      `TurnHooks`; методы опциональны.
- [x] `Gateway(hooks=…, budget_factory=…)`; `HandleResult.quota_error` →
      `turn_note`; заметки, отказ `LIMIT`, `abort`, `keepalive`.
- [x] Тесты шва: allow/deny/after/abort/keepalive/budget_factory, `hooks=None`.

## T3 — Вынос домена

- [x] `src/prokop/quota`, `src/prokop/promo` → `src/prokop_access/`; импорты,
      бизнес-доки `03`/`04` переехали.
- [x] `prokop_access.plans`: набор `pro`, план → наборы, `allows_heavy`.
- [x] Ядро очищено: `guard` без квотных методов, `cli` без `_turn_pricing`,
      `toolsets` без plan-хелперов; `Budgets` — generic cost-accounting.
- [x] Тесты перевезены на `prokop_access`; `test_access_gateway` — на
      `hooks`/`budget_factory`; инварианты ядра (0 упоминаний) проверены.

## T4 — Две угрозы деньгам

- [x] `reserve`: повтор по закрытому (`release`/`reap`) резерву — отказ;
      чужой `user_key` — отказ.
- [x] `PromoService.activate`: `RLock` + повторная проверка `campaign_status`
      внутри `BEGIN IMMEDIATE`; тесты гонки и сериализации.

## T5 / T5.1 — `run_command` и правки G3–G4

- [x] `tools/command.py`: argv без оболочки, метасимволы → отказ, `cwd` внутри
      корня, таймаут 600 с, усечение вывода; набор `coding` (не `core`).
- [x] `LocalBackend.run_argv` (`shell=False`), общий `_execute`.
- [x] `safety`: рекурсивное удаление корня/дома, `find / -delete`,
      `rmtree('/')` — `DENY`; склейка кавычек — `ASK`.
- [x] Аудит: маска секретов в `subject`; тест «токена нет в журнале».
- [x] `AccessHooks`: без `request_id` в тексте отказа; сбой `pricing.cost`
      возвращает резерв.
- [x] `build_gateway` fail-closed без `quota`/`promo`; `install_pro_toolset`.
- [x] `test_core_isolation`: ядро не ссылается на пакет доступа.
- [x] Тарифы/бюджет в `run_turn_once` — провайдеры `Context`; тест обрыва по
      деньгам.

## T6 — Релиз и контракт

- [x] OpenSpec-change `prokop-access-port`: proposal/design/tasks, дельты
      `gateway`, `tools`, `cli`; `openspec validate --strict` — зелёный.
- [x] Main-спеки `gateway`/`tools`/`cli` синхронизированы; 2 коротких
      `Purpose` исправлены (`cron`, `messaging`), `validate --all --strict` — 0 ошибок.
- [x] Версия `0.1.1`, CHANGELOG с секцией `0.1.1` и явным списком ломающих
      изменений.
- [x] README/GUIDE/FAQ/PARITY/PRODUCT_SPEC: новый дефолт и шов, `run_command`
      в `coding`, единая цифра тестов (фактический collected).
- [x] Бизнес-доки `prokop_access/docs/03`, `04` выровнены с фактом.
- [x] CI: шаг `openspec validate --all --strict`.
- [x] Editable-install и колесо: `import prokop_access` вне `src`; в колесе
      `prokop_access/quota/quotas.yaml`, нет `prokop/quota`.

## T7 — GitVerse и закрытие

- [ ] Пуш ветки и `main` в GitVerse (роль `gitverse`), зелёный CI 3 ОС.
- [ ] Архив change `prokop-access-port` после приёмки (дельты не применять
      повторно — main-спеки уже синхронизированы).
- [ ] Внешний тест-гейт изолированного прогона (EVOLUTION §9).
