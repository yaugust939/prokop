# Tasks — prokop-audit-0240 (0.24.0)

- [x] T1. **Почта и календарь (M).** `mail/imap.py`: capability-парсер,
  безопасный `move` (`UID MOVE` / `UID COPY` + `STORE \Deleted` + `UID
  EXPUNGE`), запрет папочного `EXPUNGE`, сужение классификации «папка не
  найдена». `calendar/ics.py`: `update_event_ics` с сохранением полей,
  date-only/timed `RECURRENCE-ID`, BOM, отказ на неизвестные поля.
  `calendar/caldav.py`: `raw_ics`/фактический `href`, `find_event` через
  REPORT UID, GET-fallback для битого raw_ics, `If-Match`/412.
- [x] T2. **Cron (L).** `cron/store.py`: `JobStoreError`, `save` с `.bak`,
  без перезаписи при ошибке чтения. `cron/model.py`: поля запуска,
  `validate_job` (native prompt-only, цели доставки). `cron/ticker.py`:
  claim до эффекта, выполнение/доставка вне блокировки, outbox и повтор,
  `interrupted`, legacy prompt-only без сдвига. `cron/delivery.py`:
  идемпотентность по `run_id`. CLI `cron add --target` и поля `cron tick`.
- [x] T3. **Журнал задач, память, зависимости (S).**
  `tasks/journal.py`: `read()` ловит `OSError`. `memory/recall.py`: warning
  при неизвестной зоне. `pyproject.toml`: `tzdata>=2024.1`, `pypdf>=4.0` в
  `dev`; `requirements.txt`: `tzdata`.
- [x] T4. **CI и Docker (M).** `.github/workflows/tests.yml`: `smoke` +
  `test` с `src[dev,docs]`, hygiene только production; `tests-full.yml`:
  `[dev,docs]`. `Dockerfile`: multi-stage test/runtime, runtime без
  dev/docs/исходников.
- [x] T5. **Тесты и OpenSpec (M).** Обновлены/добавлены тесты mail, calendar,
  cron, cli, tasks, memory. OpenSpec change `prokop-audit-0240` (delta
  `mail`, `calendar`, `cron`, `tasks`, `memory`, `cli`) валиден.
- [x] T6. **Интегратор (M).** Версия/доки/CHANGELOG `0.24.0`, полный прогон
  (`5019 passed, 3 skipped`; известный флейк `test_skills_promote…` проходит
  изолированно), ревью G4 (accept после приведения MODIFIED-дельт
  cron/mail/calendar), мерж `feat/audit-fixes-0240`, архив change, `bench gate
  --publish`, тег `v0.24.0`, пуш, синхронизация LXC.
