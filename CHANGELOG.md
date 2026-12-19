# Changelog

Все значимые изменения проекта документируются в этом файле.

Формат основан на [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
проект следует [семантическому версионированию](https://semver.org/lang/ru/).

## [Unreleased]

## [0.32.0] - 2026-12-19

### Безопасность (`prokop-least-privilege-0320`)

- **Шаблоны systemd с минимальными привилегиями.** `deploy/systemd/prokop-gateway.service` и `deploy/systemd/gigachat-proxy.service` запускают сервисы от разных системных пользователей без входа (`prokop` и `prokop-proxy`), с `ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`, пустым `CapabilityBoundingSet`, `PrivateTmp`/`PrivateDevices`, `RestrictAddressFamilies`, `LockPersonality` и `UMask=0077`. Шлюз пишет только в `/var/lib/prokop/home`, прокси — только в `/opt/gigachat-proxy/logs`; код, venv и сертификаты доступны только на чтение; секреты шлюза — в `EnvironmentFile` `/etc/prokop/prokop-gateway.env` (`0600 root:root`), прокси — в `.env` (`0640 root:prokop-proxy`).
- **Миграция и приёмка.** `deploy/systemd/README.md` описывает перенос состояния из `/root`, права, перенос `SSL_CERT_FILE` из `/root` (иначе `ProtectHome=yes` даёт `Permission denied`), проверку после перезапуска и откат. Стенд LXC 103 переведён: состояние в `/var/lib/prokop/home` (`chmod -R go-rwx`), CA-бандл в `/etc/ssl/certs/prokop-ca-bundle.pem`; после перезапуска `prokop-gateway` работает от `prokop`, `gigachat-proxy` — от `prokop-proxy`, приёмочный скрипт пакета проходит под пользователем `prokop`.
- **Проверка:** `tests/test_systemd_hardening.py` разбирает шаблоны (непривилегированные и разные пользователи, директивы песочницы, единственный `ReadWritePaths`, отсутствие значений секретов).

## [0.31.1] - 2026-12-19

### Исправлено

- **Каталог или спецфайл на месте `logs/security.jsonl`.** На POSIX ротация могла переименовать каталог в `security.jsonl.1` и записать решение в новый файл, из-за чего счётчик пропусков не рос. Теперь под `FileLock` до ротации проверяется, что существующий журнал — обычный файл; иначе это ошибка записи: решение не теряется молча, увеличивается `security.dropped.json` и выводится предупреждение. Добавлен регрессионный тест с `max_bytes=1` и каталогом на месте журнала.

## [0.31.0] - 2026-12-19

### Добавлено (`prokop-audit-backup-0310`)

- **Ротация журнала аудита.** `security.jsonl` ротируется перед записью строки под межпроцессной блокировкой при превышении `security.audit.max_bytes` (по умолчанию 10 МиБ), хранит до `security.audit.backup_count` архивов `.1`…`.N` (по умолчанию 5); `max_bytes: 0` отключает ротацию, `backup_count: 0` оставляет только текущий файл. `prokop security audit` читает хвост из текущего файла и архивов; `security show` показывает параметры ротации.
- **Контроль отказов аудита.** Пропуски записи учитываются в `logs/security.dropped.json` (`count`, `last_error`, `last_at`, best-effort) и в памяти экземпляра; `security audit --json` содержит поле `dropped`, а текст выводит предупреждение о пропущенных записях; в лог ядра пишется счётчик пропусков. Операция при сбое журнала по-прежнему не прерывается.
- **Резервные копии профиля.** `prokop backup create [--out PATH]`, `prokop backup verify PATH`, `prokop backup restore PATH --to DIR`. ZIP с `manifest.json` (формат, версия, профиль, время, файлы, размер и SHA-256 каждого файла) и согласованным снимком SQLite через API backup; симлинки, `*.lock`, `*.tmp` и `-wal`/`-shm` не копируются. `verify` отклоняет повреждения, дубликаты, лишние/недостающие записи и zip-slip; `restore` пишет только в новый пустой каталог, не поверх активного профиля, проверяет SHA-256 каждого файла и не оставляет частично восстановленный каталог.
- **Проверка:** 19 новых тестов — ротация и лимиты, обрезка устаревших архивов, чтение хвоста по архивам, конкурентная запись, счётчик пропусков (диск и память), CLI-предупреждение; полный цикл create/verify/restore с сессиями в SQLite, повреждение архива, zip-slip, лишние/недостающие записи, дубликаты с разным регистром, занятая SQLite-база (`BackupError` за ограниченное время), неверные счётчики манифеста, отказ восстановления в непустой каталог и активный профиль.

## [0.30.0] - 2026-12-19

### Безопасность (`prokop-profile-isolation-0300`)

- **Изоляция профилей.** Имя профиля валидируется как один безопасный сегмент каталога (буквы, включая кириллицу, цифры, `_`, `-`, `.` до 64 символов) в `PROKOP_PROFILE`, `home_dir()`, `paths.resolve_home()` и CLI. Пути с разделителями, `.`/`..`, NUL, пробелы, завершающая точка и зарезервированные имена Windows отклоняются; CLI завершается с кодом ошибки пользователя и не создаёт каталоги вне корня. `home.resolve()` не выходит за домашний каталог профиля.
- **Граница между профилями.** `SecurityPolicy.check_path` жёстко запрещает пути в каталог другого профиля в том же `PROKOP_HOME` (даже при разрешающем `path_allow`). `send_file` и `ocr_recognize` отклоняют файлы чужого профиля даже при широкой рабочей области.
- **Проверка:** 28 новых тестов, включая два профиля в одном корне (раздельные сессии, память, гейты, cron и состояние шлюза), обход через `PROKOP_PROFILE=../escape`, запрет `path_allow` и инструменты чтения. На базе 0.29.0 — 25 failed.

## [0.29.0] - 2026-12-19

### Исправлено (`prokop-cron-0290`)

- **Сохранность результата cron при аварийной остановке.** `_finalize_run` записывает результат в outbox под блокировкой реестра до сохранения итогового `run_state`. Запись outbox содержит `run_state` и `run_error`. Остановка процесса или ошибка сохранения `jobs.json` после этого не теряет результат: следующий тик после истечения аренды восстанавливает состояние задания из outbox (`recovered` в `TickResult`) и доставляет результат без повторного исполнения скрипта.
- **Ошибка записи outbox** больше не помечает задание `done`: оно остаётся `running` и после истечения аренды становится `interrupted`. Stale-завершение по-прежнему не создаёт outbox, старые записи outbox без итоговых полей восстанавливаются как `interrupted`.
- **Проверка:** сценарии остановки после записи outbox, ошибки сохранения реестра, ошибки записи outbox, неудачного запуска и остановки отдельного процесса через `os._exit` с последующим восстановлением без повторного эффекта.

## [0.28.0] - 2026-12-19

### Безопасность (`prokop-audit-0280`)

- `AuditLog` маскирует распознаваемые секреты перед записью и при просмотре старых записей. Учитываются пробелы в значениях флагов и переменных в кавычках. Новые файлы POSIX доступны только владельцу.
- `security audit` читает журнал с конца блоками по 64 КиБ и пропускает повреждённые строки. События больше 1 МиБ и ошибки сериализации приводят к предупреждению без содержимого события. Существующие файлы и их права остаются без изменений.

## [0.27.0] - 2026-12-19

### Исправлено (`prokop-calendar-0270`)

- **Правка события без потери `VALARM` и неизвестных свойств.**
  `CalendarService.update` теперь передаёт в `update_event` только явно
  запрошенные поля (для дат — пересчитанные `start`/`end` и `all_day`, если
  он передан). При изменении только `summary`, `location` и т. п. исходный
  ICS патчится точечно: `DTSTART`/`DTEND`, `TZID`, `VALARM` (включая
  `ACTION:EMAIL`, `REPEAT`, `DURATION`, `X-*` и параметры `TRIGGER`),
  `ATTENDEE`, `EXDATE`, `CATEGORIES`, `X-*` сохраняются дословно.
  Изменение `start`/`end` пересчитывает только `DTSTART`/`DTEND` (в UTC)
  и `all_day` (если передан), не перегенерируя будильники. Явно переданный
  `reminders` (включая пустой список)
  по-прежнему заменяет набор напоминаний простыми `DISPLAY`-будильниками.
- **Проверка:** сквозной тест `CalendarService.update` → `CalDavClient` PUT
  → чтение ICS обратно через тестовый CalDAV-обработчик → сравнение
  неизменённых свойств и повторная правка времени.

## [0.26.0] - 2026-12-18

### Исправлено (`prokop-cron-0260`)

- **Аренда запуска.** У запуска есть `run_owner` и `lease_until`; владелец
  продлевает аренду во время работы. Второй `cron tick` не прерывает живой
  скрипт и показывает задание в `active`. После истечения аренды запуск
  помечается `failed`/`interrupted` без повторного эффекта; устаревший
  владелец не перезаписывает результат и не создаёт доставку
  (`stale_completions`). Каждое задание захватывается прямо перед эффектом;
  ошибка магазина останавливает тик до захвата следующего.
- **Расписание повторов outbox.** Сохраняются `attempts`, `next_attempt_at`,
  `terminal_reason` и `terminal_at`: backoff 30→60→120→240 с (потолок 3600 с),
  не более 5 попыток и 24 ч; после исчерпания запись остаётся `dead`, а ID
  задания виден в `delivery_exhausted`. Часы повтора считаются от момента
  ошибки, переживают рестарт; старые записи без новых полей читаются, включая
  `Z`/смещения. В `last_error` пишется только класс исключения. «Пропавший
  отправитель» помечается `duplicate_possible` и повторяется at-least-once:
  для `local` повтор перезаписывает тот же файл по `run_id`, для будущих
  неидемпотентных каналов возможен дубликат. `jobs.json` и outbox не связаны
  общей транзакцией; перед обновлением остановите старый тикер.

## [0.25.0] - 2026-12-18

### Добавлено / исправлено (модуль размышления, `prokop-reasoning-0250`)

- **Сквозная передача `reasoning_effort`.** `model.reasoning_effort` теперь
  доходит до вызова: `run_turn_once` передаёт его в `AgentTurn`, `AgentTurn`
  — в `TransportConfig`, транспорт — в тело запроса; суб-агенты получили
  опциональный pass-through. При включённом роутере
  `router.models.<name>.reasoning_effort` перекрывает глобальное значение,
  при `null` сохраняется глобальное. `auxiliary.vision.reasoning_effort`
  передаётся в `OpenAIVisionDescriber` и добавляется в payload только при
  непустом значении. При `reasoning_effort=None` payload байт-в-байт прежний.
- **Валидация уровней.** `REASONING_EFFORTS = ("low", "medium", "high")`,
  публичный `normalize_reasoning_effort` (trim/lower, None/пусто → None,
  иное → `ConfigError`); строгая проверка `model.reasoning_effort`,
  `auxiliary.<slot>.reasoning_effort` и `router.models.<name>.reasoning_effort`
  с путями ошибок.
- **Провайдерский контракт reasoning.** `ProviderProfile`:
  `supports_reasoning=False`, `reasoning_effort_field="reasoning_effort"`,
  `reasoning_effort_values=("low","medium","high")` (валидация, trim поля,
  lower-нормализация значений, запрет reserved-полей
  `model/messages/tools/max_tokens/temperature`). Встроенные
  `openai-compatible`/`openrouter`/`deepseek`/`gigachat` —
  `supports_reasoning=True`; `anthropic-messages`/`ollama` — False.
  `ModelTransport.prepare_request` пишет поле под именем профиля только при
  поддержке и допустимом уровне, иначе warning без секретов/тела и поле не
  отправляется.
- **Наблюдаемость и редакция reasoning.** Зафиксировано тестами: reasoning
  хранится в истории/`runs`/SQLite, но не пишется в `store/journal` и не
  сериализуется в API-сообщения; trace `capture=full` маскирует секреты в
  `response.reasoning`, `metadata` вырезает `response`/`reasoning`,
  `redacted` усекает длинный reasoning (`truncated/len/bytes/sha256/preview`).

### Тесты

- **5053 passed, 3 skipped, 0 failed** (собрано
  5056; +34 к 0.24.0). OpenSpec: change
  `prokop-reasoning-0250` валиден; после архивации 37/0.

### Ограничения (0.25.0)

- Уровни только `low|medium|high` (прежние нестандартные значения
  `router.models.*.reasoning_effort`, например `minimal`, теперь дают
  `ConfigError`).
- Провайдеры без `supports_reasoning=True` (включая `anthropic-messages`,
  `ollama` и пользовательские плагины без флага) поле не получают — warning
  на каждый такой вызов; провайдерские форматы вроде Anthropic `thinking` не
  реализованы.
- Прямые конструкторы `ModelConfig(reasoning_effort=...)`/`AgentTurn(...)`
  нормализацию парсера конфигурации не выполняют; UI/стриминг reasoning и
  оценка качества/стоимости на живых моделях — вне релиза.

## [0.24.0] - 2026-12-18

### Исправлено (по независимому аудиту 0.22.0)

- **Почта: безопасный перенос (`mail/imap.py`, `prokop-audit-0240`).** `move`
  больше не вызывает папочный `EXPUNGE`: при capability `MOVE` (RFC 6851)
  выполняется `UID MOVE`; иначе при `UIDPLUS` (RFC 4315) — `UID COPY` →
  `UID STORE +FLAGS (\Deleted)` → `UID EXPUNGE <uid>` строго для указанного
  UID; без `MOVE`/`UIDPLUS` — явный отказ до `SELECT` без мутаций.
  Частичные отказы поднимают `MailRuntimeError` без fallback на небезопасный
  expunge; классификация «папка не найдена» сужена (`Mailbox is busy`/`Unknown
  error` больше не маскируются).
- **Календарь: сохранение полей и фактический href (`calendar/ics.py`,
  `calendar/caldav.py`).** `update_event` патчит исходный `raw_ics` (или
  получает его GET по href), сохраняя `ATTENDEE`, `EXDATE`,
  `RECURRENCE-ID` (date-only и timed, `VALUE=DATE`), `CATEGORIES`, `X-*`,
  `VTIMEZONE`, VALARM и другие VEVENT; меняются только поля белого списка,
  неизвестные ключи отклоняются `CalendarUsageError`. `find_event` ищет
  через CalDAV REPORT `calendar-query` с фильтром `UID` и берёт фактический
  `href`/`etag`/`raw_ics` из multistatus (origin-check сохранён); BOM
  игнорируется, «не найден» и ошибка разбора различаются.
- **Cron: сохранность реестра и состояние запуска (`cron/store.py`,
  `ticker.py`, `model.py`, `delivery.py`, CLI).** `JobStore.load()` различает
  отсутствие файла (`[]`) и повреждение/недоступность (`JobStoreError`); при
  ошибке чтения `tick()` не сохраняет и возвращает `store_error`, исходный
  `jobs.json` не меняется; `save()` хранит предыдущий валидный реестр в
  `jobs.json.bak`. Добавлены обратно совместимые поля `run_id`/`run_state`/
  `run_started_at`/`run_error`, claim до эффекта, выполнение и доставка вне
  блокировки, outbox `<home>/cron/outbox/<job_id>/<run_id>.json` с
  идемпотентным повтором и полями `TickResult` `delivery_errors`/
  `delivery_pending`/`interrupted`/`warnings`. `validate_job` отклоняет
  prompt-only без скрипта при цели не `opencode…` и неподдерживаемые цели
  (`локально`/`local`, `opencode…`); legacy prompt-only в тикере не теряют
  `next_run` (попадают в `deferred_agent`/`warnings`). CLI `cron add
  --target`, `cron tick` отдаёт новую диагностику.
- **Журнал задач и часовые пояса (`tasks/journal.py`, `memory/recall.py`,
  `pyproject.toml`).** `TaskJournal.read()` ловит `OSError`
  (`NotADirectoryError`/`PermissionError`) и возвращает `[]` с warning без
  секретов. В базовые зависимости добавлен `tzdata>=2024.1`; неизвестная зона
  в recall логирует warning с именем зоны и даёт UTC.
- **CI и Docker (`.github/workflows/tests.yml`, `tests-full.yml`,
  `Dockerfile`, `requirements.txt`).** В `tests.yml` добавлен job `smoke` на
  базовом пакете, `test` ставит `src[dev,docs]`; `tests-full.yml` — тоже
  `[dev,docs]`; `hygiene` сканирует только production-код (`src/prokop`,
  `src/prokop_access`), фикстуры тестов не дают ложных срабатываний.
  Dockerfile multi-stage: `test` ставит `[dev,docs]` + pytest и гоняет тесты,
  финальная `runtime` — только базовый пакет без dev/docs и исходников. В
  `dev` добавлен `pypdf`, `requirements.txt` синхронизирован.

### Тесты

- **5019 passed, 3 skipped, 0 failed** (собрано 5022;
  +58 к 0.23.0). OpenSpec: change `prokop-audit-0240` валиден;
  после архивации 37/0.

### Ограничения (0.24.0)

- Cron остаётся at-least-once: падение между эффектом и фиксацией помечает
  запуск `interrupted` и не повторяет его молча, но внешний эффект не
  откатывается.
- Outbox пока без TTL/prune и лимита попыток/backoff; legacy prompt-only
  задания остаются в очереди с предупреждением (команда миграции — 0.25).
- `mail move` на серверах без `MOVE`/`UIDPLUS` всегда отказывает (fail-closed).
- Живые IMAP/CalDAV не тестировались (mock-тесты); Docker build проверяется на
  CI/стенде.

## [0.23.0] - 2026-12-18

### Добавлено

- **MAX: входящие документы → OCR (`prokop-max-docs-ocr`).** `MediaIngest`
  (`gateway/vision.py`) обрабатывает не только `PHOTO`, но и `DOCUMENT`:
  скачивает первое вложение через `adapter.fetch_attachment` (имя файла из
  вложения/URL или `file.<ext>` по `content-type`), проверяет тип
  (PDF/DOC/DOCX/PPT/PPTX и JPEG/PNG/GIF/WebP/BMP/TIFF) и отправляет в
  DeepSeek OCR → при тексте ≥ `min_text_chars` к ходу добавляется блок
  `[Текст из файла: <текст>]` (подпись сохраняется, vision-describer для
  документов не вызывается). Заглушки вместо пустого prompt: без OCR —
  `[Пользователь прислал файл «файл»; распознавание документов не настроено]`,
  неподдерживаемый формат — `...; формат не поддерживается для OCR]`,
  сбой/пусто/короткий текст — `...; текст распознать не удалось]`, сбой
  скачивания — `[Пользователь прислал файл; загрузка не удалась]`. Рантайм
  (`gateway/runtime.py`) вызывает `media_ingest` для `PHOTO` и `DOCUMENT`,
  запасной текст для документа — `[Пользователь прислал файл]`; при
  `media_ingest=None` поведение прежнее. `MaxAdapter._attachment_filename`
  знает расширения PDF/DOC/DOCX/PPT/PPTX/изображений. В MAX-группе документ
  без упоминания игнорируется, с упоминанием в подписи — обрабатывается;
  требования к адресации не менялись.
- **OCR-улучшения.** Подсказка разметки в подписи — по границе слова для
  `table` (`portable`/`stable`/`suitable` не переключают режим; «таблиц»,
  «разметк», «структур» работают как раньше). Если
  `rich_layout_recognition` дал пустой/короткий текст, выполняется один
  повтор с `text_recognition`; если и он короче порога — прежний fallback
  (vision для фото, заглушка для документа). При усечении по `max_chars`
  движок режет и `pages` (склейка страниц ≤ лимита, последняя с `…`);
  инструмент `ocr_recognize` применяет то же ограничение к `pages`
  усечённого результата. CLI `prokop ocr --max-chars` ограничен диапазоном
  200..200000 (как секция `ocr`).
- **Встроенный профиль провайдера `gigachat`.** `providers/builtin.py`:
  `gigachat` (алиасы `gigachat-proxy`, `giga`), режим
  `chat_completions`, `base_url: http://127.0.0.1:8787/v1`,
  `models_url`, `hostname: 127.0.0.1`, `env_vars: [GIGACHAT_PROXY_KEY]`,
  `supports_vision: true`, `supports_health_check: true`,
  `default_max_tokens: 4096` — ручной entry-point плагин больше не нужен.
  `resolve_credentials` и `resolve_provider_by_url` находят профиль без сети.

### Исправлено

- **CalDAV: origin-check абсолютных `href`.** `CalDavClient._resolve_url`
  проверяет, что абсолютный `http(s)://` URL из ответа сервера совпадает по
  origin (scheme, host, port) с `calendar.base_url`; чужой origin →
  `CalendarRuntimeError("CalDAV вернул URL чужого origin")` до создания
  клиента, OAuth-запроса и отправки `Authorization`. Список календарей
  (`calendars()`) отклоняет ответ с чужим абсолютным `href`; относительные
  `href` и свой origin работают как раньше.
- **IMAP: обратный слэш запрещён в значениях поиска и имени папки.**
  `build_search_criteria` и `validate_folder_name` отклоняют `\` с
  `MailUsageError` до обращения к серверу; `validate_search_tokens` также
  отклоняет `\` в сырых токенах.

### Тесты

- Новые: `test_gateway_max_documents.py`, `test_provider_gigachat.py`;
  дополнены `test_gateway_vision.py` (DOCUMENT → OCR, заглушки, граница
  слова, повтор rich_layout), `test_ocr_engine.py`, `test_ocr_cli.py`,
  `test_ocr_tool.py` (усечение `pages`, границы `--max-chars`),
  `test_calendar_caldav.py` (origin-check), `test_mail_imap.py` (обратный
  слэш). Итог — **4961 passed, 3 skipped, 0 failed** (собрано 4964;
  +63 к 0.22.0). OpenSpec: change `prokop-max-docs-ocr` валиден; после
  архивации 37/0.

### Ограничения (0.23.0)

- MAX-документы обрабатываются только при `ocr.enabled: true`; поддержка
  DOC/PPT зависит от DeepSeek OCR API; вложения > 20 MiB не скачиваются
  (лимит `fetch_attachment`), несколько вложений — только первое; голос MAX
  по-прежнему `unsupported`.
- Повтор rich_layout → text_recognition — один дополнительный платный вызов
  OCR; при таймауте первого вызова время ожидания до `timeout_s + 5` на
  попытку.
- `gigachat` требует запущенный `gigachat-proxy` на `127.0.0.1:8787`;
  ключ прокси — в `GIGACHAT_PROXY_KEY` (не хранится в конфиге).
- CalDAV по-прежнему только `provider: yandex`; IMAP без OAuth/XOAUTH2 и
  IDLE/push; CLI `mail move`/`mail attachments` нет (только инструменты).

## [0.22.0] - 2026-12-17

### Добавлено

- **Почта (`mail`, opt-in; `prokop-mail-calendar`).** Новый пакет
  `src/prokop/mail/` и секция `mail` (`enabled: false` по умолчанию —
  без неё поведение 0.21.0 байт-в-байт): `credentials_path` (`null` или
  непустая строка без NUL; относительный путь — от профиля),
  `allow_write: false`, `timeout_s: 20.0` (1..120), `max_list: 20` (1..100),
  `max_chars: 20000` (500..100000), `max_search_results: 50` (1..200),
  `max_attachments: 10` (1..50), `max_attachment_bytes: 10485760`
  (1 KiB..50 MiB), `max_message_bytes: 5242880` (64 KiB..50 MiB); строгий
  разбор (`MailConfig` frozen, `mail_config_from_dict`): неизвестный ключ
  (включая `login`/`password`/`token`) → `ConfigError`, секретов в секции
  нет. `mail.json`-совместимость (`~/.config/opencode/secrets/mail.json`):
  `default` (str|null) и `accounts` (непустой словарь), у аккаунта
  обязательны `login`/`password`, опционально `from_name`, `password_kind`,
  `imap_host`/`imap_port`, `smtp_host`/`smtp_port`, `smtp_starttls`;
  дефолты `imap_host=mail.<домен>`, `993`, `smtp_host=imap_host`, `465`,
  `smtp_starttls=false`. Путь кредов: `credentials_path` → env
  `MAIL_CREDS` → `<профиль>/secrets/mail.json`. Stdlib IMAP (`imaplib`):
  MUTF-7 имена папок, `SELECT readonly` + `BODY.PEEK[]`/`BODY.PEEK[HEADER…]`
  — чтение не ставит `\Seen`, поиск `ALL`/`UNSEEN`/`FLAGGED`, `FROM`/`TO`/
  `SUBJECT`/`TEXT`, `SINCE`/`BEFORE` с ISO→`DD-Mon-YYYY` (месяцы без
  локали), `UID FETCH` порциями по 25, вложения `list_attachments`;
  stdlib SMTP (`smtplib`): `SMTP_SSL` или `STARTTLS` (`smtp_starttls:
  true`), `In-Reply-To`/`References` при ответе на письмо, MIME-вложения с
  `mimetypes`. Вложения — только внутри workspace/из workspace: безопасные
  имена (`safe_attachment_name`), при совпадении `имя_2.ext`, лимиты
  `max_attachments`/`max_attachment_bytes`, лишние/слишком большие — в
  `skipped` с причиной, перезапись запрещена. Инструменты `mail_*` (9):
  `mail_accounts`, `mail_folders`, `mail_list`, `mail_search`, `mail_read`,
  `mail_attachments`, `mail_flag`, `mail_move`, `mail_send` — async через
  `asyncio.to_thread`, ошибки JSON `{"error": ...}` без исключений, схемы
  без `"type": [...]` (GigaChat-совместимость). CLI `prokop mail accounts|
  folders|list|search|read|flag|send` (`--json`, коды 0/1/2), чек `doctor`
  «почта» (без сети и значений секретов).
- **Яндекс.Календарь (`calendar`, opt-in; `prokop-mail-calendar`).** Новый
  пакет `src/prokop/calendar/` и секция `calendar` (`enabled: false`):
  `provider: yandex|yandex_calendar` (канонизируется в `yandex`),
  `credentials_path`, `allow_write: false`, `base_url:
  https://caldav.yandex.ru`, `token_url: https://oauth.yandex.ru/token`,
  `timeout_s: 20.0` (1..120), `default_days: 7` (1..60), `max_events: 100`
  (1..500), `max_description_chars: 4000` (200..20000); строгий разбор
  (`CalendarConfig` frozen, `calendar_config_from_dict`, URL http/https без
  userinfo). `yandex_calendar.json` (`refresh_token`, `client_id`,
  `client_secret`, `access_token`, `expires_at`; `home`/`redirect_uri` и
  прочие ключи сохраняются): OAuth refresh `POST token_url`
  (`grant_type=refresh_token`), атомарная запись под `FileLock` на
  `<creds>.lock`, `chmod 600` best-effort, 400/401 → «нужна повторная
  авторизация», без тела/токенов в ошибках. CalDAV на `httpx` + stdlib XML
  (`xml.etree.ElementTree`): discover home (`current-user-principal` →
  `calendar-home-set`), PROPFIND календарей, REPORT `calendar-query`, PUT с
  `If-None-Match: *`/`If-Match: <etag>`, DELETE; 401 → один refresh и один
  повтор. Ручной ICS без внешних библиотек: timed в UTC, all-day
  `VALUE=DATE`, TZID-карта 11 зон + MSK, `RRULE`, `VALARM`, складки не
  длиннее 75 октетов UTF-8, битый ICS не падает. Инструменты `cal_*` (8):
  `cal_calendars`, `cal_events`, `cal_event_get`, `cal_today`, `cal_week`,
  `cal_create`, `cal_update`, `cal_delete` (async, JSON-ошибки, схемы без
  `"type": [...]`). CLI `prokop calendar list|events|today|week|create|
  update|delete` (`--json`, коды 0/1/2), чек `doctor` «календарь».
- **Общее (тулсеты, opt-in, доки).** `mail.enabled`/`calendar.enabled`
  авторитетны: без флагов даже `toolsets.enabled: [all]`/`["*"]`
  инструменты не включаются; явный `disabled` сильнее; порядок включения
  `web → ocr → mail → calendar → subagents`, `delegate` последний;
  `build_toolbelt(Config())` не изменился. Навыки
  `docs/skills/mail/SKILL.md` и `docs/skills/calendar/SKILL.md`.
  `doctor` показывает чеки «почта» и «календарь» без сети.

### Безопасность

- Секреты (пароли, токены) — только в JSON-файлах кредов/env; в `Config`
  их нет; пароли/токены не попадают в логи, тексты ошибок и `--json`
  (`mask_text` + `make_scrubber`).
- `allow_write: false` по умолчанию: `mail_flag`/`mail_move`/`mail_send`,
  `cal_create`/`cal_update`/`cal_delete` работают только при
  `allow_write: true`; удаление события (`cal_delete`) — ещё и при
  `confirm=true` (без него — отказ).
- Вложения и пути — только внутри workspace; TLS-проверка не отключается
  (`ssl.create_default_context` для IMAP/SMTP, httpx с проверкой).
- **Предупреждение про MAX-бота:** при `gateway.platforms.max.allow_all:
  true` включать `mail.allow_write: true` (или `calendar.allow_write: true`)
  нельзя без ограничения `allowed`/`allowed_chats` — иначе любой
  отправитель сможет отправлять письма и создавать события от вашего имени.
  Включайте `allow_write` только вместе с белым списком или держите
  `allow_write: false`.

### Тесты

- `test_mail_config.py`, `test_mail_accounts.py`, `test_mail_message.py`,
  `test_mail_imap.py`, `test_mail_service.py`, `test_mail_tools.py`,
  `test_calendar_config.py`, `test_calendar_creds.py`,
  `test_calendar_ics.py`, `test_calendar_caldav.py`,
  `test_calendar_service.py`, `test_calendar_tools.py`,
  `test_toolsets_mail_calendar.py`, `test_cli_doctor_mail_calendar.py`,
  `test_cli_mail.py`, `test_cli_calendar.py`,
  `test_skill_templates_mail_calendar.py`. Полный прогон — **4898 passed,
  3 skipped, 0 failed** (собрано 4901; +592 к 0.21.0), без сети. OpenSpec:
  36/0 valid.

### Ограничения (0.22.0)

- Почта: без OAuth/XOAUTH2 для ящиков (логин/пароль или пароль
  приложения), без IDLE/push, черновиков и правил; CLI `prokop mail move`
  и `prokop mail attachments` нет (только инструменты `mail_move`/
  `mail_attachments`).
- Календарь: только `provider: yandex`; без Яндекс.Диска/материалов,
  `cal_from_agenda`/`cal_import_ics`, MKCALENDAR, `ATTENDEE`/приглашений,
  воркера напоминаний и развёртывания RRULE-серий; произвольные TZ не
  поддерживаются (MSK + карта 11 зон при чтении); повторяющиеся события
  показываются мастер-событием; `rich_layout_recognition`-расширения, капчи
  и пр. — вне 0.22.0.
- Оба набора выключены по умолчанию (`mail.enabled: false`,
  `calendar.enabled: false`) и не входят в `DEFAULT_ENABLED`; тесты не
  ходят в сеть.

## [0.21.0] - 2026-12-17

### Добавлено

- **OCR через DeepSeek OCR API (`prokop-ocr`, opt-in).** Новый пакет
  `src/prokop/ocr/` и секция `ocr` (по умолчанию `enabled: false` — поведение
  0.20.0 байт-в-байт): `OcrConfig` (frozen) и строгий
  `ocr_config_from_dict` (`ConfigError` на не-словарь, неизвестный ключ,
  включая `api_key`, неверные типы/диапазоны; ключ API — только имя
  переменной окружения в `api_key_env`, по умолчанию `DEEPSEEK_API_KEY`).
  `DeepSeekOcrEngine`: `POST {base_url}/tools/ocr` (multipart `file` +
  `purpose`, `Authorization: Bearer <ключ из api_key_env>`), `base_url` по
  умолчанию `https://api.deepseek.com/v1`, `purpose`
  `text_recognition|rich_layout_recognition`, таймаут 180 с, `max_chars=12000`
  (обрезка с `…`, флаг `truncated`), `max_file_bytes=100 MiB`,
  `min_text_chars=20`, `fallback_vision=true`; разбор ответа 200 с ведущими
  переводами строк: `pages[].text`, `page_count`, `pages`, `id`; error-in-200
  разбирается безопасно; ретраи (2 повтора, backoff 1/3 с) только для
  транзиентных 429/500/503/504, сетевых ошибок/таймаута и транзиентных
  сообщений `error` (`temporarily unavailable`, `Internal Server Error`,
  `gateway_timeout_error`, `service unavailable`); 400/402/408/413 и
  «did not finish in time/within …» — без ретраев; `strip_layout_tokens`
  убирает `<|ref|>…<|/ref|>` (оставляя текст), `<|box|>[[…]]<|/box|>` и
  остальные `<|…|>`-теги; логи без ключа/байтов/текста, `CancelledError`
  пробрасывается, `aclose()` закрывает только собственный HTTP-клиент.
- **Интеграция в `MediaIngest` (`gateway/vision.py`).** Для `PHOTO`:
  `fetch_attachment` → OCR (таймаут `timeout_s + 5`); если текста не меньше
  `min_text_chars` — блок `[Текст на изображении: …]` (подпись сохраняется,
  describer не вызывается); иначе/ошибка/пусто → при `fallback_vision` и
  describer прежний `[Изображение: …]`, без describer — заглушка; подсказка
  «таблиц/table/разметк/структур» в подписи переключает на
  `rich_layout_recognition`; `ocr=None` — поведение 0.20.0 байт-в-байт.
  Проводка `_build_gateway_runtime`/`gateway_run`: движок создаётся при
  `ocr.enabled: true`, закрывается best-effort в `finally`.
- **CLI `prokop ocr`.** `prokop ocr <file> [--layout] [--purpose
  text_recognition|rich_layout_recognition] [--max-chars N] [--json]`:
  требует `ocr.enabled: true`, ключ из окружения (`ocr.api_key_env`), проверки
  файла/лимита/типа по расширению; коды 0/1; `--json` —
  `{"ok": true, "purpose", "page_count", "text", "pages", "truncated"}` или
  `{"ok": false, "error"}`.
- **Тулсет `ocr`.** `includes: ["core"]`, инструмент
  `ocr_recognize(path, purpose?, max_chars?)` (не в `DEFAULT_ENABLED`; путь
  только внутри `workspace_root()`, denylist секретов, лимит
  `max_file_bytes`); при `ocr.enabled=false` — JSON `{"error": ...}`, ошибки —
  JSON без исключений; `build_toolbelt(Config())` не изменился.

### Тесты

- `test_ocr_config.py`, `test_ocr_engine.py` (MockTransport: multipart,
  заголовок, error-in-200, ретраи/без ретраев, лимиты, логи без секретов,
  `aclose`), `test_ocr_cli.py`, `test_ocr_tool.py`, дополнения
  `test_gateway_vision.py` (OCR/fallback/hint/MAX MockTransport) и
  `test_gateway_wiring.py`. Полный прогон — **4306 passed, 3 skipped,
  0 failed** (собрано 4309; +142 к 0.20.0), без сети. OpenSpec: 35/0 valid.

### Ограничения (0.21.0)

- OCR работает только при `ocr.enabled: true`; по умолчанию выключен.
- PDF/DOCX/PPTX и изображения (PNG/JPEG/WebP/GIF/BMP/TIFF) — по
  возможностям DeepSeek OCR API (лимиты: файл ≤ 100 MiB, ≤ 1000 страниц,
  ≤ 180 с, 15 параллельных; цена $0.225 / 1000 страниц — тариф провайдера, не
  наши расчёты).
- Данные уходят в DeepSeek (вне РФ): для РФ-контура оставлять vision
  GigaChat/локальные варианты (Tesseract/веса DeepSeek-OCR) — вне 0.21.0.
- `rich_layout_recognition` зависит от изображения: на скриншотах может
  вернуть только image-бокс — проверять на документах/таблицах.
- Один OCR-движок (`deepseek`), без кэша/дедупликации файлов.
- Для вложений голоса/видео/документов в MAX OCR нет (только `PHOTO`);
  MAX-медиа по-прежнему только `PHOTO`; `auxiliary.vision` не менялся.

## [0.20.0] - 2026-12-17

### Добавлено

- **MAX: входящие фото (`prokop-max-media-vision`).** `MaxAdapter._content`
  для вложений предпочитает `payload.url` из Update MAX (временная прямая
  ссылка), `payload.token` остаётся fallback (если в payload только токен —
  поведение прежнее). `MaxAdapter.fetch_attachment` реализован: принимает
  только `http(s)://`-URL, отклоняет до запроса literal IP, чужие хосты и
  не-URL (голый токен → `None` + warning); допустимые хосты — MAX/CDN
  (`platform-api2.max.ru`, `platform-api.max.ru`, `max.ru`, `oneme.ru`,
  `okcdn.ru` и поддомены, `MAX_TOKEN_HOSTS`); `Authorization` уходит только
  на эти хосты. Лимит `MAX_ATTACHMENT_BYTES = 20 MiB` проверяется по
  `content-length` до чтения и потоково по накопленным чанкам; имя файла —
  из пути URL или `attachment.<ext>` по `content-type`
  (`image/jpeg`→`jpg`, `image/png`→`png`, иначе `bin`); HTTP ≠ 200, сеть,
  таймаут, превышение лимита → `None` + warning без токена, query URL и
  содержимого (`CancelledError` пробрасывается).
- **Зрение в gateway (`gateway/vision.py`).** `VisionDescriber` (контракт
  `describe(data, content_type, *, hint)`), `OpenAIVisionDescriber` —
  OpenAI-совместимый `POST {base_url}/chat/completions` с `image_url` data URL
  (`data:<mime>;base64,...`), `Authorization: Bearer <api_key>` только при
  заданном ключе, `max_tokens=400`, `temperature=0.2`, таймаут по умолчанию
  90 с, `aclose()` для собственного клиента; ошибки сети/HTTP/JSON/таймаута →
  `None` + warning без ключа, base64 и содержимого. `MediaIngest`: для
  сообщения `PHOTO` с вложениями скачивает первое вложение через
  `adapter.fetch_attachment`, при настроенном описателе получает описание
  (`asyncio.wait_for`, таймаут 30 с) и дописывает к подписи блок
  `[Изображение: <описание>]` (подпись сохраняется); без зрения — заглушка
  `[Пользователь прислал изображение; просмотр изображений не настроен]`,
  при сбое/таймауте/пустом описании —
  `[Пользователь прислал изображение; описание получить не удалось]`; тип
  события остаётся `PHOTO`, текст всегда непустой; не-PHOTO и фото без
  вложений не меняются.
- **Рантайм и проводка.** `GatewayRuntime(..., media_ingest=None)` — новый
  опциональный kwarg последним; в `_process` для `PHOTO` с вложениями после
  `voice_ingest` и до `_ensure_chat_info`/привязки хода вызывается
  `media_ingest.ingest` (сбой не роняет ход, пустой текст → запасной
  `[Пользователь прислал изображение]`); `media_ingest=None` — поведение
  0.19.0. Конфиг `auxiliary.vision`: `provider`/`model`/`base_url`/`timeout`/
  `api_key_env`; `AuxiliaryModelConfig.api_key_env` (имя переменной
  окружения, не значение) и строгий разбор секции `auxiliary`
  (`_parse_auxiliary`: не-словарь, неизвестный ключ слота, нестроковый пустой
  `api_key_env`, нечисловой/неположительный `timeout` → `ConfigError`).
  `_build_gateway_runtime`: `_build_vision_describer` (дефолтные `base_url`:
  `gigachat` → `http://127.0.0.1:8787/v1`, `openai-compatible` →
  `https://api.openai.com/v1`, `openrouter` → `https://openrouter.ai/api/v1`;
  при отсутствии `model` — `None`), `media_ingest=MediaIngest(describer)`;
  `gateway_run` в `finally` закрывает describer (`aclose`, best-effort).
- **Тесты.** `test_gateway_vision.py` (`OpenAIVisionDescriber` на
  `MockTransport`, `MediaIngest`, интеграция `MaxAdapter` + `GatewayRuntime`
  для фото в ЛС и группе, проводка `_build_gateway_runtime`, строгий разбор
  конфига) и дополнения `test_max_adapter.py` (приоритет URL, `fetch_attachment`:
  хосты/CDN, `Authorization`, лимит 20 MiB по `content-length` и потоково,
  HTTP 403/сеть/исключение → `None`, токен и query не в логах). Полный
  прогон — **4164 passed, 3 skipped, 0 failed** (собрано 4167; +47 к 0.19.0).
  OpenSpec: 35/0 valid.

### Ограничения (0.20.0)

- Только `PHOTO`: документы/видео/аудио MAX в зрение не идут; голос MAX
  по-прежнему `unsupported`.
- Одно изображение на сообщение для vision-провайдера: в описание уходит
  первое вложение, лишние не отправляются.
- Файлы больше 20 MiB не скачиваются (заглушка «описание получить не удалось»).
- Временный URL MAX может истечь до скачивания → заглушка, ход не падает.
- Зрение — отдельный вызов модели: токены/биллинг на стороне vision-провайдера.
- Без `auxiliary.vision` бот получает заглушку и не падает (в том числе фото
  без подписи в ЛС).
- Провайдер `gigachat` требует поднятый OpenAI-совместимый прокси с
  поддержкой `image_url` (data URL → `POST /v1/files` → `attachments`).

## [0.19.0] - 2026-12-17

### Добавлено

- **Память 3.0 (`prokop-memory-sessions`, opt-in).** Новые секции
  `memory.sessions` и `memory.sources` в конфиге; по умолчанию
  `enabled: false` — поведение 0.18.1 сохраняется байт-в-байт (журнал не
  пишется, саммари и recall не собираются, источниковая память не ведётся,
  набор инструментов памяти прежний: `memory_save`, `memory_search`,
  `memory_forget`). Строгий разбор секций (`memory/settings.py`): неизвестный
  ключ или неверный тип — `ConfigError`, числовые значения зажимаются в
  диапазоны.
- **Журнал сообщений всех источников (`TurnJournal`, `store/journal.py`).**
  Единая точка записи хода: роли `user`/`assistant`/`tool` (`system` и
  `reasoning` не пишутся), метаданные `message_meta` (source, channel,
  chat_type, chat_id, thread_id, author_id, author_name), `user` — оригинальный
  ввод без `<memory-context>`, `assistant` — текст и сокращённые
  отредактированные `tool_calls`, `tool` — однострочная сводка результата
  (`tool_summary_chars=600`), для `delegate` — `source="subagent"`. Новые
  сообщения — suffix `result.messages` после переданной `history` (fallback
  для `FakeTurn`: `prompt` + `final_response`), при `resume` новый `user` не
  дублируется. Редакция `redact_for_storage`, лимиты `message_max_chars=20000`
  и `max_messages_per_session=5000`; запись best-effort (ошибка — WARNING без
  текста, ход не падает). Аддитивные таблицы `state.db`:
  `message_meta`, `session_summaries` + FTS5 и триграммы
  (`session_summaries_fts`, `session_summaries_fts_tri`); `SCHEMA_VERSION`
  остаётся 2, таблица `messages` не менялась (`add_message(..., meta=None,
  created_at=None)`, `message_meta` пишется в той же транзакции).
- **Саммари сессий без LLM (`memory/session_summary.py`).** Детерминированный
  `summarize(session, messages, meta)` с разделами фиксированного порядка:
  `Сессия`, `Источник`, `Период`, `Тема` (запросы user + ключевые слова),
  `Участники`, `Что сделано` (инструменты, файлы, ссылки), `Открытые вопросы`,
  `Факты`; бюджет `summary_max_chars=1200`. Хранение — upsert в
  `session_summaries` + FTS; триггеры: после записи хода, `sessions summary
  <id> [--refresh]`, дренаж gateway, ленивая сборка в recall. Редакция
  секретов/ПДн в тексте и ключевых словах (фикс `95ef172`).
- **Recall прошлых сессий (`memory/recall.py`).** `parse_time_window` для
  RU/EN и ISO-дат (`сегодня`, `вчера`, `позавчера`, «N дней назад», «неделю
  назад», «на прошлой неделе», `YYYY-MM-DD`) в локальных сутках; поиск по
  окну времени по саммари или по FTS (`session_summaries_fts`, `messages_fts`)
  с ранжированием совпадение+свежесть и дедупом по `session_id`; scope
  `ALL`/`LOCAL`/`source_key`; `format_recall_block` → «Из прошлых сессий:»
  (редакция, `recall_budget_chars=800`). Впрыск — через
  `FileMemoryProvider.prefetch_parts` в `<memory-context>`; системный промпт
  байт-стабилен.
- **Память источников (`memory/sources.py`, `sources.db`).** Новый файл
  `<профиль>/sources.db` (`PRAGMA user_version = 1`, WAL): таблицы `sources`,
  `participants`, `source_events`, `source_notes`, `source_meta`; ключ
  `source_key = "<platform>:<chat_type>:<chat_id>"`. Текст сообщений не
  хранится — только идентификаторы, имена/username, счётчики, метки времени,
  события и заметки. Автозаполнение из gateway: `SourceMemory.observe_event`
  в `GatewayRuntime._accept` до фильтра адресации (upsert источника и
  участников, `message_count`, `first_seen`/`last_seen`), `observe_update` в
  адаптерах (MAX `bot_added`/`bot_removed` → `SystemEvent` и
  `bot_added_at`/`bot_removed_at`, Telegram `my_chat_member`/`chat_member`,
  VK — `None`), `chat_info` один раз на новый источник (группа/канал, таймаут
  5 с, повтор не чаще 24 ч, ЛС пропускается). `render_card` ≤ бюджета
  `prompt_budget_chars=600`, участники ≤ `max_participants_in_prompt=10`,
  роли — `role="unknown"`. Инструменты `source_note(key, value)` и
  `source_read(query?, limit?)` доступны только при `memory.sources.enabled`
  и только в gateway-чате. Карточка источника впрыскивается в группы/каналы
  при `inject: true`, в ЛС — при `inject_dm: true`.
- **Scope и приватность.** `memory_records.source` (nullable, идемпотентный
  `ALTER TABLE`, в JSONL — опциональное `"source"`); `memory_save` в
  gateway-чате сохраняет факт со `source=current_source_key`, вне gateway —
  глобальный факт. `memory_search`/`prefetch`/`candidates`/`iter_active`
  фильтруют по `allowed_sources`: группа/канал/ЛС — `{None, "", source_key}`,
  CLI/TUI/chat — `{None, ""}`, операторский `memory search` — без фильтра.
  Саммари в prefetch: группа/канал — только свой `source_key`, `LOCAL` —
  `source_key IS NULL`, ЛС — NULL + текущий DM. Секреты/ПДн маскируются в
  журнале, заметках, саммари и recall; логи без текста сообщений и токенов.
- **CLI памяти 3.0.** `sessions summary <id> [--refresh]`,
  `sessions recall <query> [--limit N] [--json]`, `sessions prune --days N`;
  `memory sources list [--platform]`, `memory sources show <source_key|chat_id>
  [--platform]`, `memory sources note <...> <key> <value>`;
  `memory forget --source <source_key|chat_id> [--platform]`,
  `memory forget --all [--purge]` (W2-семантика `removed == {"jsonl","index",
  "messages"}` сохраняется, `messages.content` при `--all` не удаляется,
  `--purge` физически удаляет журнал и саммари); `memory search --json`
  дополнен `journal`, `journal_count`, `summaries` (без изменения `count`
  записей памяти); `sessions show --json` содержит `meta` и `summary`;
  `doctor` — read-only чек «память 3.0» (базы не создаёт). Проводка
  TUI/CLI/gateway/tasks: при включённом журнале `TurnJournal` — единственный
  писатель (TUI не дублирует вручную), при выключенном — прежнее поведение.
- **Тесты.** Приёмочный набор 0.19.0 (журнал всех источников, идемпотентность,
  детерминизм саммари, «что делал 3 дня назад», MAX-группа через MockTransport
  с рестартом, изоляция групп, редакция и логи, лимиты, opt-in/совместимость с
  0.18.1, без сети). Полный прогон — **4117 passed, 3 skipped, 0 failed**
  (собрано 4120; +211 к 0.18.1). OpenSpec: 35/0 valid.

### Ограничения (0.19.0)

- Только opt-in: секции `memory.sessions`/`memory.sources` включаются
  конфигом, в коде дефолт `enabled: false`; в профилях включается после релиза.
- Нет LLM-саммаризации, embeddings, rerank и семантического/векторного поиска
  (саммари и recall детерминированные, без сети и платных вызовов).
- Нет web-UI и TUI-экранов для источников/саммари (только CLI и впрыск в ход).
- Нет межпрофильного обмена и синхронизации источников.
- Отдельных сессий субагентов нет: в журнал родителя попадает tool-сводка
  `delegate` с `source="subagent"`; ходы `graph` через `GraphRunner` журнал
  не пишут (журнал ведут CLI turn/chat, TUI, gateway и задачи `tasks`).
- Участники накапливаются из событий, `role="unknown"`; списки участников и
  ролей автоматически по сети не запрашиваются (кроме одного `chat_info` на
  новый источник).
- Нет медиа-источников (голос, вложения) и ответов голосом.

## [0.18.1] - 2026-12-16

### Исправлено

- **MAX: нативное markdown-форматирование ответов бота.** `MaxAdapter.send_text`
  отправляет `POST /messages` с телом `{"text": part, "format": "markdown"}`
  для каждой части (включая первую часть с `link`/reply); константа
  `TEXT_FORMAT = "markdown"`. Сервер MAX сам разбирает markdown в
  `body.markup`: жирный, курсив, зачёркнутый, подчёркнутый, код, ссылки,
  заголовки и цитаты отображаются нативно; блоки кода и `code` → `monospaced`.
  Неизвестные конструкции, таблицы и незакрытая разметка не дают ошибку
  (200, `markup: null`, текст как есть). Разбиение длинных сообщений
  (>4000 символов) сохраняет `format` на всех частях. `split_text`, лимит
  4000, `reply_to` только на первой части, `send_media` (caption) и команды
  `/start`/`/help`/`/id` не менялись.
- **Тесты.** `test_max_adapter.py`: `format == "markdown"` в успешной
  отправке, на всех частях длинного текста, на частях с reply/без reply и в
  полном payload; `test_gateway_max_groups.py`: реальный путь
  `GatewayRuntime` → `MaxAdapter.send_text` шлёт `body["format"] == "markdown"`
  в группе (включая разбитый ответ) и в канале. Прогон
  `tests/test_max_adapter.py tests/test_gateway_max_groups.py` — 121 passed;
  полный прогон — **3906 passed, 3 skipped, 0 failed** (собрано 3909).

## [0.18.0] - 2026-12-16

### Добавлено

- **MAX: группы, чаты и каналы (`prokop-max-groups`).**
  - Новые события MAX (`gateway/max.py`): `bot_started` → синтетическое
    событие `/start` в ЛС (`event_id="bot_started:<chat_id>:<timestamp>"` или
    `None`, `message_id=None`); `bot_added`/`bot_removed` — только `log.info` с
    `chat_id`, без сообщения в чат; `message_edited` и неизвестные типы
    игнорируются; self-loop (`sender.user_id == bot.user_id`) отбрасывается до
    дедупликации и адресации; `resolve_chat_type` (`dialog`→`dm`,
    `channel`→`channel`, иное непустое→`group`, пусто → `is_channel ? channel
    : dm`); `message_id` = `mid`; callback адресован боту
    (`reply_to_bot=True`), несёт `message_id` сообщения с кнопкой и
    `is_callback=True` (ответ без ссылки); `_display_name` учитывает
    `name`/`first_name`/`username`.
  - Контракт ядра: `InboundEvent.message_id` и `is_callback` в конце
    dataclass (позиционная совместимость); `SenderGate.allow_chat` и
    `authorize(platform, user_id, *, chat_id=None)` — чат вне непустого
    `allowed_chats` запрещён даже при `allow_all`, старый вызов без `chat_id`
    и пустой список работают как раньше. Секция
    `gateway.platforms.<name>`: `allowed_chats` (список int/str → строки) и
    per-platform `require_mention` (bool/строка/null — `null` наследует
    глобальный; строгий разбор); `GatewayConfig.addressing_policy(platform)`;
    `build_authorizer` раздаёт `allowed_chats`.
  - Встроенные команды `gateway/commands.py`: `/start`, `/help`, `/id` без
    вызова модели и до legacy `command_handler`/кэша/хода
    (`event_command_handler`, `HandleOutcome.COMMAND`); `/id` показывает
    `platform`, `chat_type`, `chat_id`, `user_id` (в MAX у ЛС `chat_id` ≠
    `user_id`, поэтому показываются оба) и подсказку про
    `allowed_chats`/`require_mention` для группы/канала; `/cmd@username` и
    аргументы распознаются; неавторизованный получает `IGNORED`.
  - Рантайм: `addressing_by_platform` (переопределение политики по
    платформе), `event_command_handler`, ответ в группу/канал — в
    `event.source.chat_id` (не `user_id`), цитирование исходного сообщения
    (`message_id` → `reply_to`) только в первой части ответа; `bot_started`
    и callback — без `link`. Разные `chat_id` — разные сессии
    (`max:group:<id>`, `max:channel:<id>`, `max:dm:<id>`).
  - CLI: `prokop gateway status [--json]` показывает `allowed_chats` и
    эффективный `require_mention` по платформам и `toolsets.enabled`
    (включая `chat`); `_build_gateway_runtime` передаёт
    `addressing_by_platform` и `event_command_handler`.
- **Отправка файлов из чата: инструмент `send_file` и тулсет `chat` (T10).**
  `tools/chat_file.py` (`path` обязателен, `caption` ≤1024 по умолчанию `""`,
  идемпотентная регистрация на импорте и `register_tools`), `gateway/chat_scope.py`
  на `contextvars` (`bind_chat_delivery`/`reset_chat_delivery`/
  `current_chat_delivery`); `GatewayRuntime` привязывает контекст чата вокруг
  обработки события и сбрасывает в `finally`. Вне чата — `{"error": "send_file
  доступен только в чате"}`. Ограничения: путь только внутри
  `workspace_root()` (без `..`, NUL и выхода за корень), существующий обычный
  файл, denylist (`.env`, `.env.*`, `id_rsa`, `id_ed25519`, `auth.json`,
  `credentials`, `kubeconfig`, `*secret*`/`*password*`/`*passwd*`), размер
  ≤ 50 МБ, подпись ≤ 1024; вызов `adapter.send_media(chat_id, path,
  caption=...)`; ответ `{"ok": true, "path", "chat_id", "platform"}` или
  `{"error": ...}` без исключений наружу. Тулсет `chat` (`includes=["core"]`,
  `tools=["send_file"]`) не входит в `DEFAULT_ENABLED` и включается через
  `toolsets.enabled` (тулбелт по умолчанию не меняется).
- **Фикс загрузки вложений MAX (`MaxAdapter.send_media`).** Убран ручной
  `Content-Type: multipart/form-data` — `httpx` сам формирует
  `multipart/form-data; boundary=…` (ручной заголовок без boundary ломал
  разбор); часть `data` уходит с именем файла и MIME-типом
  (`application/pdf` для PDF, иначе `application/octet-stream`); имя файла
  обрезается до 200 символов с сохранением расширения; токен вложения
  извлекается из `token`, `fileId`/`url`+`token` и `photos.photoIds`
  (включая словарь значений с токеном); отправка сообщения с вложением
  повторяется при ответе `attachment.not.ready` /
  `errors.process.attachment.file.not.processed` (400 или 200 с
  `success: false`) с задержками `(5, 15, 45, 90)` секунд (4 повтора;
  `media_ready_delays` и `sleep_fn` инжектируются в `MaxAdapter.__init__`,
  по умолчанию `asyncio.sleep` без блокировки цикла); после исчерпания —
  `SendResult.failure` с понятной деталью без тела и токена; прочие ошибки
  (401/403/429/5xx, обычный 400) не ретраятся. Живой тест на LXC подтвердил:
  PDF доставлен в ЛС владельца после паузы 5 с и повтора.
- **Навык `max-community`.** Шаблон `docs/skills/max-community/SKILL.md`
  (`name: max-community`, `version: 1.0.0`, `author: prokop`, `license: MIT`,
  `metadata.prokop.origin: template`, `category: messaging`): адресация в
  ЛС/группе/канале, команды, доступ и YAML, каналы и права администратора,
  лимит 4000 и разбивка, вложения, чего не делать, диагностика, инструменты.
  Тест `test_skill_max_community.py` (разбор, копирование во временный
  профиль и `skills list --json`, отсутствие чужих имён, без сети).
- **Версия и OpenSpec.** `version = "0.18.0"` (`pyproject.toml`,
  `prokop.__version__`). Change `prokop-max-groups`: дельты `gateway`,
  `messaging`, `cli`, `tools` (новые требования в `ADDED`, изменённые — в
  `MODIFIED` с каноническими заголовками).

### Изменено

- Документация: `README.md`, `docs/GUIDE.md`, `docs/EVOLUTION.md`,
  `docs/PRODUCT_SPEC.md`, `docs/ROADMAP.md`, `docs/PARITY.md`, `docs/FAQ.md`,
  `BACKLOG.md` — MAX-группы/каналы, `allowed_chats` и per-platform
  `require_mention`, встроенные команды, `send_file`/тулсет `chat`, фикс
  загрузки MAX, навык `max-community`, счётчики тестов.

### Ограничения 0.18.0

- Входящие медиа MAX не скачиваются: `fetch_attachment` для MAX возвращает
  `None` (голос MAX — `unsupported`); вложения MAX (картинки/файлы) не
  разбираются агентом.
- Webhook-приём MAX (`POST /subscriptions`), `PATCH /me/commands` и режим
  спаривания (pairing) для групп/каналов — нет; используется длинный опрос.
- Авто-приветствия на `bot_added` нет: событие только пишется в лог; один бот
  на токен; для публикации в канал бот должен быть администратором канала с
  правом публикации (иначе платформа отклоняет отправку).
- Ответы MAX — без тредов: цитирование только `link` типа `reply` на первую
  часть; `send_file` доступен только в чате (тулсет `chat` не входит в
  `DEFAULT_ENABLED`), подпись ≤ 1024 символов, файл ≤ 50 МБ.
- Лимиты платформы MAX: 30 rps на API и не более 2 сообщений в секунду в один
  чат; ретраи доставки текста — только у адаптеров с `retry_safe` (MAX — нет).
- Живая проверка упоминаний и прав администратора на боевом боте — после
  релиза; тесты без сети (`MockTransport`/фейки).

### Тесты 0.18.0

- Новые: `test_gateway_commands.py`, `test_gateway_access.py`,
  `test_gateway_max_groups.py`, `test_chat_file.py`,
  `test_skill_max_community.py`; дополнены `test_gateway_config.py`,
  `test_gateway_runtime.py`, `test_max_adapter.py`,
  `test_gateway_wiring.py`.
- Полный прогон: **3905 passed, 3 skipped, 0 failed** (собрано 3908) на
  Windows; в 0.17.0 было 3771 passed, 3 skipped (+134 теста).

## [0.17.0] - 2026-12-15

### Добавлено

- **Браузерный провайдер поиска `browser` (opt-in, extra `browser`).** Явный
  `web.provider: browser` — Bing через Playwright/Chromium: движок только
  `bing`, локаль `ru-RU`, viewport 1366×768, один браузер и один контекст на
  вызов (закрытие в `finally`; пула контекстов и `web.fallback` нет).
  Секция `web.browser`: `engine` (`bing`), `search_url` (http/https-шаблон
  ровно с одним `{query}`, по умолчанию `null` → `https://www.bing.com/search?q={query}`),
  `headless` (true), `timeout_s` 1..60 (20.0). Стартовый URL — подстановка
  `quote_plus(query)`, навигация ждёт `domcontentloaded` и `#b_results`
  (≤5 с, ошибки ожидания подавляются). Выдача разбирается `parse_bing` из
  `li.b_algo` (первый `h2 a` — заголовок/URL, первый `p` — сниппет,
  `published_at=""`), редиректы `bing.com/ck/a?...&u=a1<base64url>`
  раскрываются в целевой URL, в результаты попадают только валидные
  `http/https` URL. Таймаут — «таймаут браузера (Xs)»; ошибки Playwright
  маскируются («браузер: не удалось открыть страницу» / «браузер: ошибка
  рендера») без query и тела страницы. Playwright импортируется лениво;
  без extra `browser` — ошибка «для браузерного провайдера нужен playwright:
  установите extra browser (pip install 'prokop[browser]') и playwright install
  chromium»; Chromium из кода не скачивается.
- **JS-рендер `web_fetch` (`web.fetch_render`, opt-in).** Режимы
  `off|fallback|always` (по умолчанию `off` — поведение 0.16.0): `fallback` —
  сначала `fetch_http`, рендер браузером только если HTTP-ответ успешен и
  `len(text.strip()) < 200` символов (ошибки HTTP-пути: SSRF, HTTP 4xx/5xx,
  таймаут, неподдерживаемый content-type — пробрасываются **без** фолбэка);
  `always` — сразу браузер без HTTP-вызова. Результат — `{url, title, text,
  truncated}`: финальный `page.url`, очистка HTML `extract_text`, обрезка до
  `max_chars` (потолок `web.max_fetch_chars`), HTML из браузера обрезается до
  2 000 000 символов. Без extra `browser` — «для JS-рендера нужен playwright:
  установите extra browser (pip install 'prokop[browser]') и playwright install
  chromium».
- **SSRF-безопасность браузерного пути.** `BrowserGuard` (`validate_url` +
  `check_public_host` с инъектируемым резолвером): стартовый URL проверяется
  до вызова драйвера, финальный `page.url` — после рендера; приватный литерал,
  DNS→приватный, `localhost`, `file://`, `javascript:`, `chrome://`, `ftp://`
  — `WebBlockedError` без запуска браузера. Route-хендлер `page.route("**/*", …)`:
  публичные запросы `continue_()`, навигация/редиректы/субресурсы на приватный
  или запрещённый адрес — `abort()` + фиксация первой причины →
  `WebBlockedError`; ресурсы `image`/`media`/`font` абортируются без загрузки.
- **Проводка в инструменты `web_search`/`web_fetch`.** `WebSession` получил
  `browser_driver`; `search_func`/`fetch_func` — только явные переопределения
  (по умолчанию диспетчеризация внутри: `provider == "browser"` →
  `search_browser`, иначе `search_http`; `fetch_render == "off"` → `fetch_http`,
  иначе `fetch_page`). Ключ кэша поиска для `browser` —
  `(owner, "search", "browser", browser.search_url или Bing-шаблон,
  query.casefold().strip(), limit)`; ключи остальных провайдеров, кэш чтения,
  `enabled=false`, лимит K с кэш-хитами и scope хода не изменились. В
  `tools.py`: `_RUNTIME["browser_driver"]`, `configure_web_tools(...,
  browser_driver=None)`, `reset_web_tools()` сбрасывает драйвер, `_make_session`
  прокидывает его. Имена инструментов, набор `web` и схемы `SEARCH_SCHEMA`/
  `FETCH_SCHEMA` не менялись.
- **`doctor`.** Если `web.enabled: true` и задействован браузер
  (`provider: browser` или `fetch_render != off`), чек `веб` проверяет наличие
  пакета `playwright` через `importlib.util.find_spec` (без импорта, браузера
  и сети): есть → `; браузер: playwright` (и `; JS-рендер: <режим>`); нет —
  предупреждение с `pip install 'prokop[browser]'` и `playwright install
  chromium`, `ok=false`. Когда браузер не задействован, текст и `ok` чека
  прежние.
- **Версия и extra.** `version = "0.17.0"` (`pyproject.toml`,
  `prokop.__version__`), optional extra `browser = ["playwright>=1.45,<2"]`
  (обязательные зависимости ядра — по-прежнему `httpx` и `PyYAML`).
  OpenSpec change `prokop-browser-web`: дельта `web` (MODIFIED «Секция
  конфигурации `web`»; ADDED «Браузерный провайдер поиска `browser`»,
  «JS-рендер `web_fetch` (`fetch_render`)», «SSRF-безопасность браузерного
  пути») и дельта `cli` (MODIFIED «Чеки `веб` и `документы` в `doctor`»).

### Изменено

- `WebConfig` дополнен `browser: BrowserConfig` и `fetch_render: str = "off"`
  (в конец датакласса); `PROVIDERS += "browser"`; новые ключи `WEB_KEYS`
  (`browser`, `fetch_render`), `BROWSER_KEYS`, `BROWSER_ENGINES`,
  `FETCH_RENDER_MODES`; строгие ошибки `web.browser.<key>:` /
  `web.fetch_render:` (прежние тексты `web.<key>:` байт-в-байт);
  `provider: browser` не требует `base_url`/`api_key_env`.
- Документация: `README.md`, `docs/GUIDE.md`, `docs/EVOLUTION.md`,
  `docs/PRODUCT_SPEC.md`, `docs/ROADMAP.md`, `docs/PARITY.md`, `docs/FAQ.md`,
  `BACKLOG.md` — браузерный провайдер, JS-рендер, extra `browser` и счётчики
  тестов.

### Ограничения 0.17.0

- Капчи и anti-bot-защита не обходятся; селекторы выдачи Bing хрупкие —
  провайдер конфигурируем (`browser.search_url`), движок только `bing`.
- Chromium занимает 200–500 МБ памяти; один браузер на вызов, без пула
  контекстов и фонового процесса; `playwright install` из кода не запускается.
- Остаточный DNS-TOCTOU внутри Chromium (браузер резолвит хост сам):
  `BrowserGuard` проверяет старт/финал и каждый запрос в route-хендлере, но
  подключение Chromium идёт по своему DNS; изоляция — отдельный контур.
- Нет авто-fallback `web.fallback: browser` (провайдер выбирается явно);
  в `fallback` при ошибках/SSRF/таймауте HTTP-пути фолбэка нет.
- Тесты — без сети и без запуска браузера: фейковый драйвер, фейковый
  Playwright, `httpx.MockTransport`, фейковый резолвер.
- Тесты: новые `test_web_browser_config.py`, `test_web_browser_search.py`,
  `test_web_browser_fetch.py`, `test_web_browser_tools.py` и дополнения
  `test_cli_doctor_web_docs.py`. Полный прогон: **3771 passed,
  3 skipped, 0 failed** (собрано 3774) на Windows; в 0.16.0 было
  3595 passed, 3 skipped (+176 тестов к 0.17.0).

## [0.16.0] - 2026-12-15

### Добавлено

- **Веб-поиск и чтение страниц (набор `web`, opt-in).** Новый пакет
  `prokop.web`: инструменты `web_search(query, limit)` → JSON-массив
  `[{title, url, snippet, published_at}]` и `web_fetch(url, max_chars)` →
  `{title, text, url, truncated}`. Секция `web` строгая и выключена по
  умолчанию (`enabled: false`, авторитетный флаг — без сети и при прямом
  вызове в обход реестра): `provider` (`ddg` по умолчанию без ключа,
  `searxng` с `base_url`, `mojeek`, `brave`/`serpapi` только явно и с ключом
  из `api_key_env` в переменной окружения; ключ `api_key` в YAML отвергается),
  `timeout_s` 1..30 (10), `max_results` 1..10 (5), `max_fetch_chars`
  200..20000 (4000), `max_fetch_bytes` 1024..10000000 (2 000 000),
  `max_calls_per_turn` 1..50 (8), `cache_ttl_s` 0..3600 (300),
  `cache_max_entries` 1..1000 (128). Неизвестный ключ/тип/диапазон —
  `ConfigError` (`web.<key>: ...`).
- **SSRF-защита и pinned IP.** `validate_url` (только `http`/`https`, запрет
  `user:pass@`, порт 1..65535, непустой хост), `resolve_host` (инъектируемый),
  `is_public_ip` (флаги `ipaddress` + явные сети IPv4/IPv6, IPv4-mapped
  IPv6 как IPv4), `check_public_host` (все разрешённые адреса публичные; DNS→
  приватный/`localhost`/пустой ответ — `WebBlockedError`). `fetch_http`:
  `follow_redirects=False`, `trust_env=False`, ручные редиректы ≤3 с
  повторной проверкой на каждом хопе, подключение к закреплённому проверенному
  IP (URL с IP + заголовок `Host` исходного хоста + `sni_hostname` для HTTPS;
  резолвер вызывается один раз на хоп — закрыт TOCTOU/DNS rebinding),
  whitelist content-type `text/html`, `text/xhtml`, `application/xhtml+xml`,
  `text/plain`, потоковое чтение до лимита байт, таймаут «таймаут чтения
  (Xs)», ошибки «HTTP <code> для <host>» без утечек query/тела/ключа.
- **Провайдеры поиска и очистка HTML.** `ddg` (HTML-выдача DuckDuckGo,
  раскрытие `/l/?uddg=...`), `mojeek`, `searxng` (`{base_url}/search?q=...&
  format=json`), `brave` (ключ в заголовке `X-Subscription-Token`), `serpapi`
  (ключ в параметре из env); в результаты попадают только `http/https` URL;
  пустая выдача — «поиск не дал результатов: <provider>», отсутствие env —
  «не задана переменная окружения <ENV> для провайдера <provider>». Очистка
  HTML stdlib: удаление `script/style/noscript/nav/header/footer/aside/form/
  svg/template/iframe`, блочные теги → перевод строки, схлопывание пробелов,
  декодирование сущностей, `<title>`, обрезка; charset: заголовок → meta-sniff
  → `utf-8` (`errors="replace"`).
- **Кэш, лимит K и область хода.** In-process кэш `OrderedDict` (на диск не
  пишется): ключ поиска `(owner, "search", provider, base_url,
  query.casefold().strip(), limit)`, чтения `(owner, "fetch", url, max_chars)`,
  `owner` — `session_id` или `turn_id`; TTL `cache_ttl_s` (0 выключает),
  размер ≤ `cache_max_entries`, глобально ≤512 записей. `tools/scope.py` —
  `ContextVar` хода (`turn_id`, `session_id`, счётчик вызовов); `AgentTurn.run`/
  `resume` привязывают и сбрасывают scope в `try/finally`; лимит
  `max_calls_per_turn` учитывает кэш-хиты, ошибка «лимит вызовов
  веб-инструментов на ход исчерпан (K=...)» без сети, новый ход начинает
  счётчик с нуля. Логи `web_*` без текста запроса, содержимого и ключей;
  ошибки инструментов — JSON `{"error": ...}` без исключений наружу.
- **Документы из Markdown (`prokop.documents`).** Модель блоков и парсер
  (заголовки 1–3, абзацы, маркированные/нумерованные списки, pipe-таблицы с
  строкой-разделителем, блоки кода, инлайн `**bold**`/`*italic*`/`` `code` ``),
  нумерация `1`/`1.1`/`1.1.1` с нормализацией пропуска уровня и якорями
  `sec-…`, `DocumentError` («пустой документ», «таблица: строка N содержит M
  колонок, ожидалось K»). Шаблоны `report` («Отчёт»), `spec` («ТЗ»), `guide`
  («Инструкция») с подписями RU/EN и CSS A4 (поля, шрифты, цвета, титул,
  оглавление, таблицы, код).
- **HTML / PDF / DOCX и extra `docs`.** HTML5 с инлайн-CSS, титульным листом
  `<section class="title-page">`, оглавлением `<nav class="toc">` со ссылками
  `#sec-…`, нумерованными заголовками и экранированием всего пользовательского
  текста (номеров страниц в HTML нет). PDF — ReportLab (ленивый импорт,
  встраивание TrueType `/FontFile2`, A4, титул, `TableOfContents` +
  `multiBuild` с реальными номерами страниц, колонтитул «Стр. N из M»
  двухпроходно, таблицы/списки/код, `(bytes, pages)`); DOCX — python-docx
  (ленивый импорт, `Heading 1..3` с явными номерами, `List Bullet`/
  `List Number`, `Table Grid`, `Courier New`, поле `TOC \o "1-3" \h \z \u` с
  подсказкой обновить в Word, колонтитул `PAGE`/`NUMPAGES`, свойства
  title/author, Calibri). Шрифт PDF: `documents.font_path` → Windows DejaVu
  (+Bold) → arial → Linux DejaVu → Liberation → macOS Arial; без шрифта/библиотек
  — `DocumentError` с подсказкой (`documents.font_path`,
  `pip install 'prokop[docs]'`). Extra `docs` в `pyproject.toml`
  (`reportlab>=4.0,<6`, `python-docx>=1.1,<2`); ядро по-прежнему зависит только
  от `httpx` и `PyYAML`.
- **`build_document` и инструмент `document_create`.** Единая сборка
  `build_document(markdown, *, fmt, template, title, author, date, version,
  lang, out_path, font_path, restrict_to_workspace)` → `BuildResult(path,
  format, template, sections, pages, bytes)`: строгая валидация формата/языка/
  шаблона/непустых markdown и title/расширения, путь от `workspace_root()`,
  запрет выхода из рабочего пространства при `restrict_to_workspace=True`,
  политика `get_policy().check_path(..., mode="write")` (DENY →
  `DocumentError`), дата по умолчанию `YYYY-MM-DD`, атомарная запись (temp +
  `paths.replace_file`), наружу только `DocumentError`. Инструмент
  `document_create` (набор `documents`, `TOOLSET="documents"`) — JSON-схема с
  `markdown`/`out_path`/`format`/`title` и опциями `template`/`author`/`date`/
  `version`/`lang`, ответ `{"ok": true, "path", "format", "template",
  "sections", "pages", "bytes"}` или `{"error": ...}`, `restrict_to_workspace=
  True`, `font_path` из профиля; тяжёлые библиотеки не импортируются на
  верхнем уровне.
- **CLI `prokop docs`.** `docs build --input <file.md> --out <path> --format
  html|pdf|docx [--template report|spec|guide] [--title …] [--author …]
  [--date …] [--version …] [--lang ru|en] [--json]` (`--title` по умолчанию —
  stem файла; `restrict_to_workspace=False`, политика путей действует) и
  `docs templates [--json]` (список `report`/`spec`/`guide`). Коды `0`/`1`;
  сеть не используется.
- **Проводка и `doctor`.** Секции `Config.web`/`Config.documents` (сырые
  словари, не-словарь → `ConfigError`; round-trip `from_dict`/`to_dict`/
  `save_config`). Тулсеты `web` (`web_search`,`web_fetch`) и `documents`
  (`document_create`) в `toolsets.py`, регистраторы `web.tools`/
  `documents.tool`; `web.enabled` авторитетен (выключен — принудительно
  вычитается даже из `all`/`*`; включён — добавляется перед `subagents`;
  `toolsets.disabled:[web]` сильнее флага); `documents` — обычный тулсет;
  `subagents` остаётся последним; `build_toolbelt(Config())` =
  `["skills_list","skill_view","skill_manage"]`; `ConfigError` из
  `build_toolbelt`/`build_turn_tools` пробрасывается (код CLI 1). `doctor`
  получил чеки `веб` (выключен/включён, провайдер и лимиты, для `brave`/
  `serpapi` — наличие переменной окружения ключа; без сети) и `документы`
  (шаблоны, наличие `reportlab`/`python-docx` через `find_spec`, найденный
  TTF-шрифт; отсутствие — `ok=False` с подсказками).
- **OpenSpec change `prokop-web-documents`.** Новые capability `web` и
  `documents`, дельты `tools` и `cli`; шаблон навыка
  `docs/skills/documents/SKILL.md`.
- **Версия пакета — 0.16.0** (`pyproject.toml`, `prokop.__version__`);
  системный промпт не менялся (байт-стабилен), новых зависимостей ядра нет,
  `state.db` v2 не менялась.

### Ограничения 0.16.0

- Playwright и рендер JavaScript/SPA: `web_fetch` читает только статический
  HTML/текст по HTTP; SPA-страницы без серверного HTML могут дать пустой текст.
- Авторизация на сайтах, обход капч, скрапинг соцсетей — нет; браузер как
  основа поиска не используется.
- История поиска на диск не хранится, кэш только в памяти процесса (теряется
  между запусками; глобальный потолок 512 записей).
- Платные API (`brave`, `serpapi`) — только при явном выборе провайдера и
  ключе в переменной окружения; по умолчанию `ddg` без ключа. Ключи в
  ошибках/логах/выдаче не логируются и маскируются.
- Диаграммы/графики, электронные подписи, совместное редактирование — нет.
- Конвертация DOCX→PDF и вызов LibreOffice из кода — нет; DOCX-оглавление
  заполняет Word по F9 (в файле есть поле `TOC`, подсказка и поля
  `PAGE`/`NUMPAGES`); в HTML номеров страниц нет (они только в PDF/DOCX).
- WeasyPrint, Jinja2, trafilatura, bs4, markdown в зависимости не
  добавлялись: HTML/PDF/DOCX — ReportLab/python-docx (extra `docs`), очистка
  HTML — stdlib `html.parser`.
- Флага `allow_private` и доступа к приватным сетям нет: SSRF-блокировка
  безусловна; сетевые тесты не используются (только `httpx.MockTransport`,
  собственный транспорт и фейковые резолверы).
- `web.enabled: false` по умолчанию; без секции `web` поведение 0.15.0
  сохраняется, набор `web` не попадает в схемы даже при `toolsets.enabled:
  [all]`. `documents` включается только через `toolsets.enabled`/`all`.

### Исправлено по ревью G4

- **NUL-байт в `out_path`** (`documents/build.py`): отклоняется с
  `DocumentError` («путь вывода содержит недопустимый символ NUL»), `ValueError`
  от `Path`/`replace_file` заворачивается в `DocumentError`; CLI `docs build`
  возвращает код 1, `document_create` — `{"error": ...}` без «внутренней
  ошибки».
- **BOM в Markdown**: ведущий `\ufeff` снимается в `parse_markdown`
  (покрывает `build_document`, CLI и `document_create`), CLI читает вход как
  `utf-8-sig`; первый заголовок нумеруется и попадает в HTML без BOM.
- **Секреты в ошибках конфигурации**: `web.api_key_env` не выводит значение в
  `ConfigError` (только шаблон имени), прочие поля маскируются `mask_text`;
  `doctor` (`_web_check`) и `main` маскируют текст `ConfigError`.
- **Лимит ответа поиска**: `search_http` читает ответ потоково с потолком
  `min(web.max_fetch_bytes, 2 000 000)`; превышение — ошибка «ответ провайдера
  превышает лимит N байт» без тела.
- **Общий дедлайн `fetch_http`**: `asyncio.wait_for` по `timeout_s` на весь
  вызов (все редиректы и чтение потока); медленный стрим обрывается с
  «таймаут чтения (Xs)».

### Тесты

- Полный прогон: **3595 passed, 3 skipped, 0 failed** (собрано 3598) на
  Windows; в 0.15.0 было 3188 passed, 3 skipped (+407 тестов к 0.16.0).
  Новые наборы: `test_documents_parser.py`, `test_documents_html.py`,
  `test_web_config.py`, `test_web_safety.py`, `test_web_search.py`,
  `test_web_fetch.py`, `test_documents_pdf.py`, `test_documents_docx.py`,
  `test_documents_build.py`, `test_web_tools.py`, `test_web_turn_scope.py`,
  `test_documents_tool.py`, `test_docs_cmd.py`,
  `test_toolsets_web_documents.py`, `test_web_documents_config.py`,
  `test_cli_doctor_web_docs.py`, `test_web_fetch_pinned.py`,
  `test_web_documents_review_fixes.py`.
- `bench/tests`: **105 passed**; гейт `python -m bench gate --agent
  fake,prokop --compare-baseline` — **PASS** (шаблон профиля
  `toolsets.enabled: [core, coding]` новых инструментов не получает).

## [0.15.0] - 2026-12-15

### Добавлено

- **Task Engine (opt-in).** Собственная очередь задач профиля — отдельный пакет
  `prokop.tasks` и каталог `<профиль>/tasks/`; реестр `orchestrator/tasks.json`, его
  очередь, `cron`, `graph`, `subagents` и схема `state.db` v2 не затрагиваются.
  Секция `tasks` строгая и выключена по умолчанию (`enabled: false`; без неё
  поведение 0.14.0 сохранено, каталог `tasks/` не создаётся).
- **Модель и переходы.** `tasks/model.py`: `Task` с полями `task_id, title,
  prompt_hash, status, priority, needs, executor, attempts, max_attempts, review,
  deadline, budget, max_wall_s, acceptance, session_id, turn_id, run_id, gate_id,
  pid, lease_until, started_at, finished_at, created_at, updated_at, result_path,
  error, tokens_in, tokens_out, cost, api_calls, note`; 9 статусов (`created`,
  `planned`, `running`, `waiting`, `review`, `completed`, `failed`, `cancelled`,
  `paused`), терминальные `completed`/`failed`/`cancelled`; жёсткая таблица
  переходов `TRANSITIONS` с условными правилами (`add` без `needs` → `planned`, с
  `needs` → `created`; `created → planned` при готовых `needs`; retry `failed →
  planned` при `attempts < max_attempts` и готовых `needs`; `recover` зависшей
  `running` → `failed` без автоповтора); `TaskError`, `validate_task_id`
  (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, без `..`), `validate_dependencies`
  (существующие id, без self, без циклов — DAG), `hash_goal = sha256[:16]`, строгая
  сериализация `to_dict`/`from_dict`. Исполнитель в 0.15.0 — только `turn`.
- **Секция `tasks` (opt-in).** Строгий разбор `TasksConfig`/`tasks_config_from_dict`:
  `enabled=false`, `max_parallel=1` (1..3), `max_attempts=1` (1..10),
  `max_wall_s=1800` (>0), `review=false`, `max_tasks=1000`, `retention_days=30`,
  `stale_after_s=3600`; не-словарь, неизвестный ключ и значение вне диапазона —
  `ConfigError`. `Config.from_dict({})` не падает, `Config().to_dict()["tasks"] == {}`.
  Исполнение (`run`/`run --next`/`resume`) требует `tasks.enabled: true`;
  `add`/`list`/`show` работают всегда. `paths.TASKS_DIR = "tasks"`,
  `resolve_tasks_path(profile)` (каталог только вычисляется, на диске не создаётся).
- **Хранилище и журнал.** `tasks/store.py`: реестр `tasks.json`
  (`{"version": 1, "seq": N, "tasks": [...]}`, атомарная запись `mkstemp` + `fsync`
  + `replace_file` под `prokop.lockfile.FileLock` `tasks.lock`); битый реестр
  (не JSON/версия/структура/задача/цикл) перемещается в карантин
  `tasks.json.broken-<ts>` (`strict=True` — `TaskStoreError`, `strict=False` — работа
  с пустым реестром); текст цели — в `prompts/<id>.txt` (в реестре только
  `prompt_hash` и заголовок), результат — в `results/<id>.txt` (`result_path`);
  журнал `tasks/journal/<id>.jsonl` (append-only: `seq, ts, type, task_id,
  from_status, to_status`, маскирование секретов `mask_payload`, best-effort запись);
  `error`/`note` маскируются и усекаются до 500 знаков; методы `add/get/list/claim/
  complete/fail/mark_waiting/resume_to_running/accept/reject/pause/resume_paused/
  cancel/retry/promote_ready/recover_stale/prune`, лимит `max_tasks`, продвижение
  зависимых `created → planned` в той же транзакции `complete`/`accept`, возврат
  копий `Task`.
- **Движок одного хода.** `tasks/engine.py`: `TaskRunOutcome` (`done|failed|paused`),
  протокол `TaskRunner` (`run(task)`, `resume(task, *, approved=True, note="")`),
  `TaskEngine` с `RunResult` (`ran`, `reason` `empty|limit|deadline_exceeded`, `task`,
  `outcome`); `enabled: false` → `TaskError` для `run`/`run_next`/`resume`; перед
  запуском `recover_stale`, в `run_next` ещё `promote_ready`; лимит `max_parallel`;
  атомарный `claim` с арендой `now + stale_after_s`; `deadline < now` → `failed`
  (`error="deadline_exceeded"`) без runner'а; исключения/мусорный исход runner'а
  изолируются (`failed`, маска, ≤500, `run_next` продолжает со следующей задачи);
  повторный `run` при живой аренде/`waiting`/`review` → `TaskBusyError`; пауза гейта
  `waiting` + `resume` (без роста `attempts`); runner получает копию задачи с
  `budget`/`max_cost`, `max_wall_s` (из задачи или секции), `deadline`, `prompt_path`;
  токены, стоимость, `api_calls`, `session_id`/`turn_id`/`run_id` пишутся в задачу.
- **CLI `prokop tasks`.** `tasks_cmd.py` + `cli/main.py` + `cli/commands.py`:
  `add "<goal>" [--id] [--title] [--priority] [--needs] [--deadline] [--max-attempts]
  [--max-wall-s] [--max-cost|--budget] [--review] [--acceptance]`; `list [--status]
  [--limit]`; `show <id>`; `run <id> | --next [--provider] [--model] [--max-wall-s]`;
  `resume <id> [--deny] [--note] [--provider] [--model] [--max-wall-s]`; `accept <id>
  [--note]`; `reject <id> [--reason] [--note]`; `pause <id>`; `cancel <id> [--note]`;
  `retry <id>`; `recover`; `prune [--days]`; везде `--json`. Коды возврата: `0` —
  успех (в т.ч. `run --next` при пустой очереди/лимите: `{"ran": false, "reason":
  "empty|limit"}`); `1` — ошибка пользователя/конфигурации (неизвестный id, дубль,
  плохой id, неизвестная зависимость, цикл, `max_tasks`, недопустимый переход,
  `run`/`resume` при `enabled: false`, неверные аргументы, битый реестр, `resume` не
  из `waiting`); `2` — исполнение задачи завершилось ошибкой (задача `failed`, в т.ч.
  `deadline_exceeded`); `3` — задача ждёт человека (`waiting` с `gate_id`/`turn_id`/
  `session_id` и `command = prokop tasks resume <id>`, `review` с `command =
  prokop tasks accept <id>`) или занята живой арендой (`reason="busy"`). JSON:
  `add` → `{"task", "generated_id"}`; `list` → `{"count", "tasks"}`; `show`/`accept`/
  `reject`/`pause`/`cancel`/`retry` → `{"task"}`; `recover` → `{"recovered", "count"}`;
  `prune` → `{"removed", "count"}`; `run`/`resume` → `{"ran", "reason", "status",
  "task", "outcome"}` (+ поля гейта/команда/`error`). Без `--title` заголовок —
  `Задача <id>`; сырой `goal` в `tasks.json`/`list`/`show` не попадает. Штатный
  исполнитель `CliTaskRunner` выполняет ход через существующие `_turn_async`
  (`budgets=Budgets(run_budget_seconds=max_wall_s, cost_budget=budget)`,
  `source="task"`) и `run_turn_resume` — без нового LLM-клиента; шов для тестов —
  `Context.task_runner_factory`. `doctor` получил чек `задачи` (секция `tasks`,
  наличие/размер/число задач реестра; битый реестр/секция — предупреждение при коде
  `doctor` `0`, файл не перемещается).
- **OpenSpec change `prokop-task-engine`.** Новые capability `tasks` и дельта `cli`
  (подкоманды `tasks`, коды `0/1/2/3`, JSON-формы, границы с `orchestrator`/`cron`/
  `graph`/`subagents`).
- **Версия пакета — 0.15.0** (`pyproject.toml`, `prokop.__version__`); новых
  зависимостей нет, схема `state.db` v2 не меняется, системный промпт байт-стабилен.

### Ограничения 0.15.0

- Один ход на задачу: `executor` только `turn`; исполнителей `graph`/`subagent`/shell
  нет; перерисовки/стриминга и нового LLM-клиента нет.
- Демона, фонового расписания и интеграции с `cron` нет (задачи запускаются вручную
  командами `run`/`run --next`/`resume`); с `orchestrator/tasks.json` не
  пересекается и его не замещает.
- Нет MCP-инструментов задач для агента и команд TUI.
- `acceptance` — метаданные (текст критерия) без машинной автопроверки результата;
  `review` — ручное `accept`/`reject`.
- `tasks.enabled: false` по умолчанию; `add`/`list`/`show` и локальные действия
  работают без него. Каталог `tasks/` создаётся только при работе с задачами.
- `max_wall_s`/`budget` передаются ходу как `Budgets`; `deadline` проверяется перед
  запуском; `prompt_hash` — `sha256(goal)[:16]`, текст цели в реестре не хранится.
- Живые ходы модели в CI не проверяются (тесты без сети: фейковые runner/ход);
  схема `state.db` v2 не менялась.

### Тесты

- Полный прогон: **3188 passed, 3 skipped, 0 failed** (собрано 3191) на Windows;
  было 2967 passed, 3 skipped до 0.15.0 (+221 тест). Новые наборы:
  `test_tasks_model.py`, `test_tasks_config.py`, `test_tasks_store.py`,
  `test_tasks_engine.py`, `test_cli_tasks.py`, правки `test_paths.py`.
- `bench/tests`: **105 passed**; гейт `python -m bench gate --agent fake,prokop
  --compare-baseline` — **PASS**.

## [0.14.0] - 2026-12-15

### Добавлено

- **Отказоустойчивость провайдеров (opt-in, 0.14.0).** Новые строгие секции
  профиля `providers`, `trace`, `hooks`; без них поведение 0.13.0 сохранено
  (байт-идентичные запросы к модели, `traces/` не создаётся,
  `state/health.json` не пишется).
- **Классификация ошибок провайдера.** `providers/errors.py`: `ProviderError` с
  категориями `rate_limit`, `auth`, `transient`, `network`, `invalid`,
  `context`, полями `status`/`retry_after`/`provider`/`key_id`; разбор статуса
  и исключений `httpx`, `Retry-After` (секунды и HTTP-date), `key_id =
  sha256[:8]`, редакция ключей в `str`/`repr`. HTTP-транспорт поднимает
  `ProviderError` вместо строкового `RuntimeError`, делает ровно одну попытку
  на вызов и отдаёт `usage_present` (недоступные токены — `null` в трассе).
- **Единый владелец ретраев — `ResilientTransport`.** Цикл (`loop/turn.py`) не
  повторяет вызов при `handles_retries=True`; политика `providers.retry`:
  `max_attempts=3`, `base_s=1.0`, `cap_s=30.0`, полный jitter, `Retry-After`
  с потолком `retry_after_cap_s=60.0`, общий `fallback.max_wait_s=120` в
  бюджете настенных часов; 429 → ротация ключа без ожидания, 401/403 → ключ
  нерабочий; `invalid`/`context` не повторяются и не переключают провайдера.
- **Фолбэк-цепочка и здоровье.** `providers.fallback`: `chain[{provider,
  model}]`, `triggers` (по умолчанию `rate_limit, transient, network, auth`;
  `invalid`/`context` запрещены `ConfigError`), `cooldown_s=60`,
  `max_cooldown_s=600`, `max_wait_s=120`. Залипание запасного провайдера в
  пределах хода, новый ход снова с первичного; кулдаун удваивается до потолка;
  состояние best-effort пишется атомарно в `state/health.json` v1; системный
  промпт и история при переключении байт-идентичны.
- **Пул ключей.** `providers.<имя>.keys` (`env:ИМЯ` или имя переменной),
  `env_vars`, `key_strategy: fill_first|round_robin`; значения ключей в
  конфиге запрещены, в логах/трассе/health — только `key_id`.
- **Трасса хода (opt-in).** `trace.enabled: false` по умолчанию; при включении
  `capture: redacted` (есть `metadata` и `full`), `retention_days=30`,
  `max_mb=500`, `max_value_bytes=2048`. JSONL в
  `~/.prokop/<профиль>/traces/<session_id>.jsonl` с событиями `turn_start`,
  `model_call`, `retry`, `provider_switch`, `tool_call`, `compression`,
  `hook_error`, `turn_end`; `seq` растёт, `v=1`, редакция секретов на записи
  во всех режимах, ошибка записи не прерывает ход, ретеншн не трогает активный
  файл; при `capture: full` доступен `ReplayTransport` для тестов (в
  `redacted`/`metadata` отказывается запускаться с указанием нужен `full`).
- **Hooks жизненного цикла.** `hooks/`: `ToolResultEvent`/`TurnEndEvent`/
  `SessionEndEvent` (frozen), `HookRegistry` (регистрация только кодом),
  `HookDispatcher` — неблокирующий `emit`, ограниченная очередь
  (`queue_size=1000`), таймаут (`timeout_s=30`), слив
  (`drain_timeout_s=10`), изоляция ошибок (`hook_error` в трассе: `timeout`,
  `queue_full`, `drain_timeout`); без наблюдателей потоки не создаются.
  Ключи `command`/`exec`/`plugins` не исполняются и предупреждаются `doctor`.
- **Однократность инструментов.** Детерминированный `exec_id`, множество
  выполненных вызовов хода, результат пишется в историю сразу; повтор/смена
  провайдера не исполняют инструмент второй раз.
- **CLI.** `prokop providers health [--json]` (без сети, только `key_id`);
  `prokop trace show <сессия|ход> [--turn] [--type] [--json]` и
  `prokop trace export <сессия|ход> --format md|jsonl`, код `1` при отсутствии
  трассы; `doctor` проверяет цепочку, ссылки ключей, каталог трасс, hooks и
  предупреждает о конфликте `providers.fallback` с `router.enabled: true`;
  `doctor --live` делает пробный запрос с предупреждением о расходе токенов;
  `turn --json` всегда содержит `usage.{retries,provider_switches,trace_path}`
  (`0/0/null` без новых секций), прежние поля сохранены.
- **Совместимость с роутером и источниками.** При `router.enabled: true` без
  явных `--provider/--model` переключением владеет `RoutedTransport`, а
  `providers.fallback` игнорируется (без двойных ретраев: ровно
  `max_attempts` на кандидата); с явными флагами роутер обходится и
  `providers.fallback` применяется. Ходы TUI/гейтвея/субагентов получают
  события жизненного цикла, устойчивый транспорт и (у субагентов) трассу с
  `parent_turn_id`/`depth`.
- **Тестовая оснастка.** `tests/fakes/resilience.py`:
  `FaultInjectingTransport`, мини-сервер `chat/completions` на stdlib
  (`MiniChatServer`, только loopback) и `ReplayTransport`; chaos-сценарии
  500→backup и 429→key2 через настоящий HTTP-транспорт без внешней сети.
- **OpenSpec change `prokop-resilience`**: capabilities `provider-resilience`,
  `turn-trace`, `lifecycle-hooks`, дельты `transport`, `providers`, `store`,
  `agent-loop`, `cli`.

### Изменено

- Версия пакета — 0.14.0 (`pyproject.toml`, `prokop.__version__`).
- `config.py` — сырые секции `providers`/`trace`/`hooks`; строгий разбор в
  `providers/config.py`, `trace/config.py`, `hooks/config.py`; пути
  `traces/`/`state/health.json` в `paths.py`.
- `loop/errors.py` — `ErrorKind.AUTH`, маппинг `ProviderError`; `loop/turn.py` —
  отключён дублирующий `retry_transient`, счётчики, `exec_id`, трасса, hooks.
- `security/redact.py` — `make_scrubber`, маскирование `sk-...` → `***`.
- `tui/app.py`, `gateway/engine.py`, `gateway/runtime.py`, `subagents/*` —
  события жизненного цикла и устойчивый транспорт (аддитивно).
- `docs/GUIDE.md` — раздел «Отказоустойчивость (провайдеры, ключи, трасса,
  hooks)»; обновлены `README.md`, `docs/EVOLUTION.md`, `docs/PRODUCT_SPEC.md`,
  `docs/PARITY.md`, `docs/ROADMAP.md`, `BACKLOG.md`, `docs/FAQ.md`.

### Тесты

- Полный прогон: **2967 passed, 3 skipped, 0 failed** (собрано 2970) на
  Windows; было 2916 passed, 3 skipped до финальной волны 0.14.0 (база `main`
  `fb3f6c3` — 2563 passed, 3 skipped; +404 теста). Новые наборы волны:
  `test_provider_errors.py`, `test_resilience_config.py`,
  `test_http_transport_errors.py`, `test_keypool.py`, `test_resilient_transport.py`,
  `test_health.py`, `test_trace_schema.py`, `test_trace_writer.py`,
  `test_trace_retention.py`, `test_hooks.py`, `test_turn_resilience.py`,
  `test_hooks_sources.py`, `test_subagents_resilience.py`,
  `test_cli_resilience.py`, `test_cli_health.py`, `test_routing_resilience.py`,
  `test_resilience_tooling.py` (27 тестов в финальной волне T09/T11).
  Тесты без внешней сети: `MockTransport`, мини-сервер на loopback, фейковые
  транспорты и часы.

### Известные ограничения

- Hooks-команды (`command`/`exec`) и сторонние плагины (`plugins`) из конфига
  не загружаются и не исполняются — только наблюдатели из кода; ключи
  принимаются для предупреждения `doctor`.
- Стриминг токенов в HTTP-транспорте и событие `stream_reset` вне 0.14.0;
  повторы относятся только к целому вызову модели.
- Схема `session_model_usage` не меняется: `provider`/`key_id` живут в трассе
  и `state/health.json`, а не в БД.
- Воспроизведение `ReplayTransport` требует трассы с `capture: full`;
  стандартный ход пишет `model_call` без тела ответа, поэтому для реальной
  трассы запись ответа модели в `model_call` — следующий шаг (вне границ T11).
- Продолжение хода после аварийного завершения процесса и экспорт трасс во
  внешние системы (OpenTelemetry и т.п.) — нет.
- Роутинг по стоимости/скорости/возможностям модели — отдельный change;
  `providers.fallback` при включённом роутере без явных флагов игнорируется
  осознанно.
- Живые провайдеры в CI не проверяются: `doctor --live` и chaos-тесты идут
  через подставной транспорт/мини-сервер.

## [0.13.0] - 2026-12-14

### Добавлено

- **Голосовой контур (opt-in, 0.13.0).** Секция `voice` профиля выключена по
  умолчанию (`voice.enabled: false`); строгий разбор (`корень` `url` без `/`,
  неизвестный ключ любого уровня — `ConfigError`, `engine` ∈ `{http, command}`,
  `enabled: true` требует `stt`/`tts`, `token_env` — только имя переменной,
  умолчания `language="ru"`, `max_bytes=20971520`, `stt.timeout=60`,
  `tts.timeout=30`, `tts.format="wav"`).
- **STT/TTS `http` — OpenAI-совместимый.** STT: `POST {url}/audio/transcriptions`
  (`multipart/form-data`: `file` с MIME по расширению, `language`,
  `response_format=json`, опционально `model`), ответ JSON `{"text": ...}` или
  `text/plain`. TTS: `POST {url}/audio/speech` (JSON `{"input", "response_format"}`
  + опционально `model`/`voice`), ответ — байты аудио (`audio/*`,
  `application/ogg`, `application/octet-stream` или пустой тип; иной тип —
  `engine`). Токен — только из `token_env` заголовком `Authorization: Bearer`,
  в конфиг/логи/ошибки не попадает.
- **STT/TTS `command` — argv без shell.** Список аргументов (`subprocess.Popen`,
  `shell=False`), плейсхолдеры `{input}`/`{language}`/`{output}` по элементу
  argv, для STT без `{input}` путь дописывается последним; TTS получает текст
  на **stdin** в UTF-8, результат — файл `{output}` (не пустой и ≤ 50 MiB);
  временные файлы удаляются в `finally`; таймаут убивает дерево процессов
  (`kill_tree`) в категорию `timeout`; окружение — allowlist `engine_env`
  (`PATH`, `SystemRoot`, `COMSPEC`, `TEMP`, `TMP`, `HOME`, `USERPROFILE`,
  `LANG`, `LC_ALL`, `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`).
- **Сетевые ограничения голоса.** Loopback по умолчанию (`localhost`,
  `127.0.0.0/8`, `::1`); внешний URL запрещён разбором, пока явно не задано
  `voice.allow_remote: true`; зашитых облачных URL и новых зависимостей нет.
- **Ошибки голоса и лимиты.** `VoiceErrorCategory`: `timeout`, `network`,
  `invalid`, `auth`, `engine`, `unsupported`; `retryable` только для
  `timeout`/`network`; `VoiceService` проверяет размер по `stat` до чтения,
  расширения `AUDIO_EXTENSIONS`, пустоту, длину текста ≤ 10000 символов,
  атомарно пишет результат (`temp` + `paths.replace_file`).
- **Шов входящего голоса в гейтвее.** `FetchedAttachment` и необязательный
  `PlatformAdapter.fetch_attachment(...) -> None`; Telegram-адаптер скачивает
  вложение через `getFile` + `/file/bot<token>/<file_path>` с лимитом 20 MiB
  (сбои → `None` + предупреждение без токена); `GatewayRuntime(...,
  voice_ingest=None)` для `MessageType.AUDIO` с вложениями подменяет текст
  события транскриптом (подпись сохраняется перед ним), при сбое распознавания
  отвечает «Не удалось распознать голосовое сообщение.», увеличивает
  `voice_failures` и не запускает ход; без `voice_ingest` поведение 0.12.0
  байт-в-байт. MAX/VK загрузку аудио не поддерживают (`unsupported`).
- **CLI `prokop voice transcribe|say`.** `voice transcribe <audio> [--json]`
  (`{"text", "language", "file"}`) и `voice say <текст> --out <файл> [--json]`
  (`{"path", "format", "bytes"}`); `--out` обязателен. Коды: `1` — выключен,
  не настроен, аргументы, `ConfigError`, `VoiceError(invalid)`; `2` —
  `timeout`, `network`, `auth`, `engine`, `unsupported`.
- **`doctor`: чек `voice` без сети и без запуска движков.** Выключен —
  `OK voice: выключен (voice.enabled: false)`; включён — перечень
  `STT/TTS: engine (url|бинарь, язык/формат)`; для `command` проверяется
  наличие бинаря в `PATH`, для `http` — только разобранный URL/loopback/
  `allow_remote`; битая секция — предупреждение с кодом `0`.
- **Проводка гейтвея.** `_build_gateway_runtime` строго разбирает `voice`;
  при `voice.enabled` и настроенном `stt` передаёт
  `voice_ingest=VoiceIngest(service)`, иначе `None`; ошибка разбора —
  `ConfigError` (код `1`).
- **OpenSpec change `prokop-voice`**: новая capability `voice`, дельты `cli`
  и `gateway` (строгий конфиг, протоколы, ошибки, сервис, ingest, шов гейтвея,
  CLI и `doctor`).

### Изменено

- Версия пакета — 0.13.0 (`pyproject.toml`, `prokop.__version__`).
- `config.py`: поле `Config.voice: dict[str, Any]` и `_parse_voice`
  (не-словарь → `ConfigError`); разбор — в `prokop.voice.config`.
- `gateway/adapters.py`, `gateway/telegram.py`, `gateway/runtime.py` — шов
  `fetch_attachment`/`voice_ingest` (аддитивно, без изменения поведения без
  `voice_ingest`); `cli/main.py`, `cli/commands.py` — подкоманда `voice`, чек
  `voice` в `doctor`, проводка `voice_ingest` в `_build_gateway_runtime`.
- `docs/GUIDE.md` — раздел «Голос (STT/TTS, opt-in)»; обновлены
  `docs/EVOLUTION.md`, `docs/PRODUCT_SPEC.md`, `docs/ROADMAP.md`,
  `docs/PARITY.md`, `BACKLOG.md`, `README.md`, `docs/FAQ.md`.

### Тесты

- Полный прогон: **2563 passed, 3 skipped, 0 failed** (собрано 2566) на
  Windows; было 2408 passed, 3 skipped в 0.12.0 (+155 тестов). Новые наборы:
  `test_voice_config` (38: правила секции, `ConfigError`, loopback,
  `allow_remote`, command-строка, `{output}`, `token_env`), `test_gateway_voice`
  (шов гейтвея и Telegram `fetch_attachment` через `MockTransport`, токен не в
  логах), `test_voice_engines` (43: multipart/JSON OpenAI-протокола, статусы
  401/400/408/429/5xx, таймаут/сеть/битый JSON; command: инъекции argv, env
  allowlist, таймаут <5 с, RU round-trip), `test_voice_service` (21: лимиты
  `stat`, расширения, атомарная запись, коды), `test_voice_ingest` (8: вложение,
  подпись, `unsupported`), `test_cli_voice` (коды 1/2, JSON, 4 ветки `doctor`),
  `test_gateway_voice_wiring` (9: `voice_ingest`/`None`, битый `voice` → код 1).
  Тесты без сети: `MockTransport`, временные python-скрипты, фейковые движки и
  `voice_service_factory`.

### Известные ограничения

- Голос в мессенджерах — только **входящий Telegram**: `getFile` + скачивание
  аудио и транскрипт в ход.
- MAX и VK аудио не загружают: `fetch_attachment` возвращает `None`, категория
  `unsupported` (рантайм отвечает «Не удалось распознать голосовое сообщение.»
  и считает `voice_failures`).
- Ответ голосом в мессенджерах (синтез и отправка voice/audio в чат) — нет.
- Без `voice.enabled: true` голос выключен: движки не собираются и сеть не
  трогается.
- Движки не устанавливаются: `http` ждёт локальный OpenAI-совместимый сервер,
  `command` — установленный пользователем CLI/скрипт.
- Облачные URL — только явно (`voice.allow_remote: true`) и только `http|https`.
- Голос в `prokop turn`/`chat`/TUI (микрофон, live-ввод) — нет.
- Живые движки в CI не проверяются (только `MockTransport` и временные
  скрипты).
- Command-движок синхронный в async-контексте: `Popen.communicate(timeout)`
  блокирует event loop на время команды.

## [0.12.0] - 2026-12-14

### Добавлено

- **Удалённый бэкенд SSH (opt-in, P2).** Второй P2-пункт: секция `backends`
  профиля получает тип `ssh` (`enabled`, `workdir`, `timeout`) и настройки
  `backends.ssh`: `host` (обязателен), `port` (`22`), `user`, `identity_file`
  (`~` раскрывается, файл проверяется), `remote_workdir` (обязателен,
  абсолютный POSIX-путь), `connect_timeout` (`10`), `known_hosts`,
  `strict_host_key_checking` (`yes` по умолчанию — fail-closed), `ssh_bin`
  (`ssh`) и `ssh_options`. SSH включается только явной секцией: тихий откат
  на локальное исполнение запрещён, `enabled: false` у выбранного ssh —
  инфраструктурная ошибка.
- **`SSHBackend` и контракт argv клиента.** `build_ssh_argv(...)` собирает
  `ssh -T -o BatchMode=yes -o StrictHostKeyChecking=<режим>
  [-o UserKnownHostsFile=…] -o ConnectTimeout=<n> [-o IdentitiesOnly=yes]
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3 [-o Key=Value…]
  -p <port> [-i <ключ>] [-l <user>] <host> <удалённая команда>`; после хоста
  ровно один элемент. Каждая команда — новый процесс `ssh`, без TTY и
  интерактивных запросов (`BatchMode=yes`, stdin закрыт); используется
  системный клиент через `subprocess`, без paramiko и новых зависимостей.
- **Удалённая команда с POSIX-цитированием.** `build_remote_command(...)`:
  `cd <каталог> || { echo prokop:remote-workdir-missing >&2 ; exit 1 ; } &&
  exec <argv…>`, каждый элемент через `shlex.quote` — аргумент с `;`, `&&`,
  `$(…)`, кавычкой или пробелом остаётся одним словом. Нужна POSIX-оболочка
  (`sh`/`bash`/`dash`) на удалённой стороне. Провал `cd` печатает уникальный
  маркер и выходит кодом `1` (оболочка возвращает `1`, а не `255`); маркер
  распознаётся при любом коде возврата, поэтому текст ошибки оболочки в
  stderr самой команды не даёт ложного срабатывания.
- **Рабочий каталог.** Локальный `cwd` внутри рабочей копии отображается
  относительным путём в `remote_workdir`; `cd <путь>` меняет только
  отслеживаемый каталог и соединения не открывает; выход за корень —
  инфраструктурная ошибка. Файлы не синхронизируются: отсутствие каталога на
  сервере — отдельная ошибка «воркспейс не синхронизирован».
- **Окружение не форвардится.** Непустой `env` — инфраструктурная ошибка;
  `os.environ` целиком клиенту не передаётся (белый список `PATH`, `HOME`,
  `SSH_AUTH_SOCK` и т. п. + UTF-8-режим вывода); секреты не попадают ни в
  argv, ни в удалённую оболочку. Файл ключа передаётся только путём (`-i`),
  его содержимое не читается и не логируется.
- **Коды возврата и категории `255`.** `0..254` — код удалённой команды;
  `255` (сбой клиента) классифицируется по stderr: `network`, `auth`,
  `host_key`, `identity`, `config` — `InfrastructureError` вида
  `ssh <категория>: <последняя строка ≤200>`; для `host_key` в тексте готова
  команда `ssh-keyscan -p <port> <host> >> <known_hosts>` и подсказка про
  `accept-new`. Нераспознанный `255` возвращается как результат с кодом `255`.
  `OSError` при запуске — «не удалось запустить ssh»; таймаут убивает дерево
  процессов клиента (`timed_out`, код `-1`).
- **Белый список опций `-o`.** `ssh_options` принимает только `ProxyJump`,
  `ServerAliveInterval`, `ServerAliveCountMax`, `TCPKeepAlive`,
  `ConnectionAttempts`; `ProxyCommand`, `LocalCommand`, `PermitLocalCommand`,
  `KnownHostsCommand`, `Match`, `Hostname` отклоняются ошибкой с именем ключа
  (локальное исполнение кода из конфигурации), прочие — с перечнем
  допустимого; значения с пробелами/NUL не принимаются.
- **Строгая секция `backends.ssh`.** Неизвестный ключ (включая `level` и
  `command_timeout`) — ошибка с именем; проверяются форма `host` (не с `-`,
  без `@`), `port` 1..65535, `user`, `remote_workdir` (абсолютный POSIX-путь
  без `..`, `\`, буквы диска, тильды), `connect_timeout` 1..60,
  `strict_host_key_checking` ∈ `yes|accept-new|no`; существование файла ключа
  и каталога `known_hosts` — на границе разбора конфигурации.
- **Выбор бэкенда профилем.** `backend_from_profile(...)` знает тип `ssh`;
  `run_command` и `until_bash` идут выбранным бэкендом, ответ инструмента
  получает `backend: "ssh"`, инфраструктурный сбой — `{ok: false, error,
  hint}` с подсказкой по `backends.ssh`; политика (`DENY`/`ASK`) по-прежнему
  применяется до бэкенда.
- **`doctor` без сети.** Чек `ssh`: не выбран — `OK ssh: не выбран
  (backends.type: <тип>)`; иначе клиент из `ssh_bin` ищется по `PATH`
  окружения команды и опрашивается `ssh -G <host>` (разбор конфигурации
  клиента, потолок 3 с, соединение не открывается); успех печатает
  `user@host:port, ключ <путь|agent>, known_hosts <режим>, remote_workdir
  <путь>`. Недоступный клиент, выключенный бэкенд, битая секция и ненулевой
  код — предупреждение (`-- ssh: предупреждение: …`), а не сбой команды.
- **OpenSpec change `prokop-ssh-backend`** (дельта `backends`: 11 требований
  со сценариями — opt-in, argv, POSIX-цитирование, рабочий каталог, env,
  коды, ключ хоста, allowlist опций, секция, таймаут, диагностика).

### Изменено

- Версия пакета — 0.12.0 (`pyproject.toml`, `prokop.__version__`).
- `backends/__init__.py` экспортирует `SSHBackend`, `SSHOptions`,
  `build_ssh_argv`; `backends/config.py` знает тип `ssh` и держит настройки в
  `BackendConfig.ssh` (в `extra` секция не попадает).
- `tools/command.py`: подсказка инфраструктурного сбоя различает docker и
  ssh; `config.py`: текст ошибки секции `backends` допускает
  `{type: local|docker|ssh}`.
- `docs/GUIDE.md` — раздел «Терминальный бэкенд (SSH, opt-in)»; `docs/EVOLUTION.md`,
  `docs/PARITY.md`, `docs/FAQ.md`, `README.md` — SSH больше не «в очереди».

### Исправлено

- `backends/ssh.py`: дробный или булев `port` (например `22.5`) больше не
  округляется молча до целого — ошибка конфигурации; несписочная форма
  `ssh_options` даёт `InfrastructureError`, а не `TypeError`.
- **Правки ревью G4 (SSH):**
  - `connect_timeout` проверяется как целое 1..60 (`bool`, дробное, `"abc"`,
    `0`, `61` → `InfrastructureError` с именем `backends.ssh.connect_timeout`),
    а не уходит строкой в `-o ConnectTimeout=abc`;
  - провал префикса `cd` распознаётся по маркеру `prokop:remote-workdir-missing`
    при любом коде возврата: реальная `sh`/`bash`/`dash` возвращает из `cd`
    код `1`, а не `255`; текст `… No such file or directory` без маркера
    больше не считается ошибкой каталога (ложных срабатываний нет);
  - `ssh_bin` невалидной формы (`42`, словарь, `bool`, `""`, `[123]`) даёт
    `InfrastructureError` про `backends.ssh.ssh_bin`, а не сырой `TypeError`:
    `doctor` показывает предупреждение с кодом `0`, `run_command` — `hint`;
  - `doctor` запускает пробу `ssh -G` с тем же белым списком окружения, что
    бэкенд (`client_env`), а не со всем `os.environ`: токены из окружения
    машины не видят даже клиента;
  - `timeout=None` больше не означает «ждать вечно»: `SSHBackend` подставляет
    `DEFAULT_TIMEOUT` (120.0), в том числе при `backend_from_profile` без
    `backends.timeout`.
- Тест «неизвестный тип бэкенда» переведён на `singularity`: `ssh` больше не
  неизвестный тип.

### Тесты

- Полный прогон: **2408 passed, 3 skipped, 0 failed** (собрано 2411) на
  Windows; из пропусков один — новый POSIX-only (`sh -c` под
  `skipif(os.name == "nt")`, исполняется на Linux/macOS, где skipped — 2).
  Было 2245 passed, 2 skipped после 0.11.0. Новые наборы: `test_ssh_backend`
  (128 тестов: golden argv, 12 инъекций и round-trip `shlex.split`, каталоги,
  маркер провала `cd` при коде 1 и ложные срабатывания, env, коды и категории
  255, таймаут, `connect_timeout`/`ssh_bin`, отказы `from_dict`),
  `test_ssh_backend_selection` (11 тестов: профиль `type: ssh` в
  `run_command` и `until_bash`, `enabled: false` без отката, `DENY` до
  бэкенда, отказ `env` без секрета в журнале, чек `doctor`, ненайденный
  удалённый каталог через профиль),
  `test_backend_config_ssh` (16) и `test_cli_doctor_ssh` (9). Реальный ssh и
  сеть в тестах не нужны: клиент подменяется скриптом в `tmp_path`.

### Известные ограничения

- **Синхронизации воркспейса нет.** Код и данные должны уже лежать на
  удалённом хосте в `remote_workdir`; бэкенд ничего не копирует. Если
  каталога нет — инфраструктурная ошибка «воркспейс не синхронизирован».
- **`strict_host_key_checking: yes` по умолчанию.** Первое подключение к
  новому хосту — ошибка `ssh host_key` с командой `ssh-keyscan`; для нового
  стенда можно явно `accept-new` (смена ключа известного хоста всё равно
  ошибка), `no` — осознанное ослабление.
- **Окружение не передаётся.** Непустой `env` в `run`/`run_argv` —
  инфраструктурная ошибка: SSH не форвардит переменные без `SendEnv`/
  `AcceptEnv`; значения передавайте в команде или настройте сервер.
- **`ControlMaster`/мультиплексирования нет**: один процесс `ssh` на команду,
  каждая команда устанавливает новое соединение.
- **Нужна POSIX-оболочка на удалённой стороне** (`sh`, `bash`, `dash`);
  `csh`/`fish` не поддерживаются.
- **`level` и `command_timeout` не поддерживаются**: изоляцию даёт сама
  машина и учётная запись, таймаут — общий `backends.timeout` плюс
  `ConnectTimeout` клиента.
- **Без paramiko и без пароля/agent-форвардинга**: используется системный
  клиент `ssh` (`BatchMode=yes`, без TTY и запросов пароля/парольной фразы);
  проброса агента (`-A`) и портов нет.
- **Флага `--backend` в CLI нет**: бэкенд выбирается только секцией профиля.
- Реальный OpenSSH в CI не запускается: контракт argv покрыт тестами на
  фейковом клиенте, совместимость с конкретной версией ловят `doctor` и
  первый реальный запуск.

## [0.11.0] - 2026-12-14

### Добавлено

- **Модельный роутер `router` (opt-in, `enabled: false` по умолчанию).** Новый
  пакет `src/prokop/routing/`: эвристическая классификация задачи → выбор
  модели/провайдера по маршруту → fallback-цепочка → учёт стоимости по `usage`
  → бюджет сессии/дня. Секция `router` (`long_context_tokens`, `fallback_on`,
  `models`, `routes`, `budget`); строгий разбор: неизвестный ключ любого
  уровня, неизвестный `task_kind`, модель в `routes` не из `models`,
  неизвестный провайдер, неполная/отрицательная пара цен, `local` в
  `fallback_on`, `on_exhausted` вне `refuse|downgrade`, `long_context_tokens <= 0`
  → `ConfigError` (код 1). Цена — число в единицах `input_per_1k`/`output_per_1k`
  без валюты в ядре; отсутствие цены — `None`, не `0`.
- **Классификатор задач (без сети, LLM и эмбеддингов).** `TASK_KINDS`
  (`text`, `code`, `long_context`, `tools`, `vision`, `subagent`),
  `TaskRequest`, `estimate_tokens(chars) = max(1, chars // 3)`, `classify` с
  приоритетом `vision > long_context > subagent > tools > code > text` и
  маркерами кода RU/EN; только локальные детерминированные эвристики.
- **`Router.decide` и `RoutingSession`.** Маршрут `routes[kind]`, иначе
  `routes.text` (`route:default-text:<kind>#N`); отбраковка кандидатов с
  причинами `no_key:<provider>`, `unsupported_api:<mode>`, `no_vision`,
  `no_context_length`, `context_length`, `no_price`; пусто → `RoutingError` с
  причинами. Детерминированное решение без сети; `build_routing_session(...)`
  возвращает `None` при выключенном роутере; `require_keys=False` для CLI
  `models route`.
- **`RoutedTransport` и fallback.** Липкий индекс кандидата на ход (отказавший
  не возвращается), кеш транспорта по провайдеру; ошибка классифицируется
  `classify_error`, вид из `fallback_on` (по умолчанию `transient`, `billing`) →
  следующий кандидат в том же вызове и запись `{from, to, error_kind}`, иначе
  проброс (в т.ч. `local`); цепочка исчерпана → последняя ошибка. Успех
  аннотирует `ModelResponse.model/provider/cost`; `usage_snapshot()` отдаёт
  `tokens_in/out`, `calls`, `cost`, `cost_known`, `models`, `fallbacks`.
  Системный промпт при fallback внутри хода не пересобирается (байт-стабилен).
- **Стоимость и бюджет.** `Price`/`price_of`, `CostBudget` (`check`, `consume`,
  `snapshot`), `BudgetExhaustedError`; дневной ledger `<home>/usage/cost.json`
  (`{"date", "spent"}`, атомарная запись temp + `os.replace` под
  `FileLock`, дата по часовому поясу профиля). `on_exhausted: refuse` по
  умолчанию (отказ до вызова модели, код CLI 2, транспорт не вызывается) или
  `downgrade` (самая дешёвая допустимая модель маршрута и один разрешённый
  вызов на ней, в т.ч. между ходами CLI/чата; повторный — отказ; отметка в
  ledger `downgrade_used`); списывается только известная цена.
  `AgentTurn._response_cost` учитывает `response.cost`.
- **Субагенты.** `SessionRuntime(..., routing=None)` и `build_child_turn(...,
  routing=None)`: ребёнок без явной модели идёт по маршруту `subagent`
  (`TaskRequest(is_subagent=True)`), транспорт — `RoutedTransport`, провайдер
  решения — для транспорта и хвоста промпта; явный `child_model`/`verify_model`
  важнее роутера; без `routing` поведение 0.10.0.
- **CLI.** `prokop models list [--json]`, `prokop models route <промпт>
  [--tools] [--vision] [--subagent] [--tokens N] [--json]` (без сети и ключа),
  `prokop usage [--json]` (дневной ledger, без ключа); чек `router` в
  `prokop doctor` (выключен / включён и валиден с числом моделей без цены /
  предупреждение при `ConfigError`). При включённом роутере `turn --json`
  добавляет `usage.cost`, `usage.cost_known`, `usage.models`, `usage.fallbacks`
  и верхний `route{task_kind, model, provider, reason}`; базовые
  `usage.tokens_in/out` — сумма по моделям; при выключенном роутере JSON
  идентичен 0.10.0. `_record_turn_usage` пишет строку на модель с
  `task=task_kind`; журнал прогонов получает события `model.route` и
  `model.fallback`. Через `resolve_turn_target` идут `turn`, `chat`,
  `turns resume`, гейтвей и runtime графа.

### Известные ограничения

- Роутер выключен по умолчанию (`router.enabled: false`): без секции `router`
  поведение 0.10.0 и baseline гейта не меняются.
- TUI (`tui/app.py`) и явные `--model`/`--provider` идут по явному выбору
  пользователя (без роутера).
- Прайс задаёт профиль (`router.models.*_per_1k`); зашитых цен и валюты в ядре
  нет, автоматического обновления прайса из сети нет.
- Классификатора на LLM/эмбеддингах/rerank нет: только локальные эвристики.
- Тесты: `2245 passed, 2 skipped` (без сети и платных вызовов).

## [0.10.0] - 2026-12-14

### Добавлено

- **Адаптер VK (Bots Long Poll API).** `VkAdapter`: `groups.getLongPollServer` +
  запрос событий с `act=a_check` (`key`/`ts`/`wait`), курсор `{"ts", "server",
  "key"}` живёт в адаптере; `failed: 1/2/3` обрабатываются перезапросом
  сервера и ключа без исключений. Отправка — `messages.send` с `random_id`
  на каждую часть и каждый вызов (иначе платформа склеивает одинаковые
  сообщения), токен уходит заголовком `Authorization`. Ошибки платформы
  приходят конвертом `{"error": {...}}` при HTTP 200 и раскладываются по
  категориям контракта. Нормализация: вид чата по `peer_id`, `event_id`
  «чат:номер сообщения», упоминание `[club<id>|…]`/`@screen_name`,
  ответ на сообщение сообщества, эхо собственных сообщений отбрасывается.
  Медиа и карточки — `UNSUPPORTED`.
- **Общий контракт опроса.** `PollingAdapter` (`platform`, `cursor`,
  `get_updates`, `normalize`): курсор — часть контракта, его хранит адаптер.
  Telegram и MAX переведены на него (`offset` → `update_id + 1`, `marker`).
- **Адресация и идентификаторы события.** В событии появились `event_id`,
  `mentions_bot`, `reply_to_bot`. Политика `AddressingPolicy`: ЛС адресовано
  всегда, группа и канал — только по упоминанию или ответу боту; сравнение
  по полному имени (`@bot_extra` не адресует `@bot`).
- **Состояние гейтвея.** `gateway/state.json` (`GatewayState`): версия, pid,
  время старта, курсоры платформ, кольцо обработанных событий (≤200), статусы
  сессий и счётчики. Запись атомарная, повреждённый файл читается как пустое
  состояние, ключи сессий опроса и токены в файл не попадают.
- **Файловая блокировка.** Публичный `prokop.lockfile.FileLock` (порт
  блокировки планировщика): POSIX `flock`, Windows `O_CREAT|O_EXCL` с
  устареванием маркера по `mtime`, `LockError` для контекстных форм.
- **Рантайм гейтвея.** `GatewayRuntime`: опрос → дедупликация → адресация →
  ход → доставка → курсор; последовательность по сессии (`interrupt`
  отменяет предыдущий ход, `queue` ждёт его), предел параллельных ходов,
  ретраи доставки только у адаптеров с `retry_safe`, дренаж по остановке
  с пометкой не успевших сессий, автопродолжение `resume_prompt` на старте,
  блокировка профиля (занята → `LockError`).
- **Секция `gateway` и CLI.** Opt-in конфигурация (`enabled: false` по
  умолчанию): `require_mention`, `turn_mode`, `max_concurrent_turns`,
  `drain_seconds`, `poll_timeout`, `resume_prompt`, `allowed`/`allow_all` по
  платформам. Токен читается только из переменной окружения (`token_env`):
  в тексте ошибки — имя переменной, не значение. Неизвестный ключ секции или
  платформы — ошибка конфигурации. Команды `prokop gateway run`
  (`--once`, `--drain-seconds`) и `prokop gateway status` (`--json`), коды
  `0`/`1`/`2`.

### Известные ограничения

- Медиа VK (`send_media`) возвращает `UNSUPPORTED`: загрузка вложений VK —
  отдельная волна.
- Демонизации нет: `gateway run` живёт на переднем плане, держит его
  systemd/аналог или человек. Отдельной команды `gateway resume` нет —
  ожидающие сессии продолжаются автоматически при следующем запуске.
- Ответы требуют настроенного доступа: `allowed` (белый список) или
  `allow_all`. Без них гейтвей авторизацию не проходит и молчит.
- Discord и Slack вне горизонта (RU-стек: VK, MAX, Telegram).

## [0.9.0] - 2026-12-14

### Добавлено

- **Контейнерный бэкенд Docker (opt-in, P2).** Секция `backends` профиля:
  `type: docker`, `enabled`, `workdir`, `timeout` и `backends.docker` с образом
  (`python:3.12-slim` по умолчанию, допускается закрепление дайджестом
  `@sha256:…`), уровнем изоляции, сетью, пользователем, `tmpfs`, лимитами
  (`pids_limit`, `cpus`, `memory`) и дополнительными bind-монтированиями
  `mounts` (`source`, `target`, `read_only`). Docker включается только явной
  секцией: тихий откат на локальное исполнение запрещён.
- **`DockerBackend` и контракт argv.** `build_docker_argv(...)` собирает
  `docker run --rm --init --name prokop-<hex12> --network … [--read-only]
  [--cap-drop ALL --security-opt no-new-privileges] -e PYTHONUTF8 [--tmpfs …]
  [--pids-limit N] [--cpus X] [--memory M] [--user U:G] --mount
  type=bind,source=…,target=/workspace -w /workspace/<путь> <image> <argv>`.
  Каждая команда — новый одноразовый контейнер, без `-t`/`-i`; окружение
  передаётся именами (`-e NAME`), значения и `os.environ` в контейнер не
  попадают.
- **Уровни изоляции.** `restricted` (сеть `none`, рабочая копия только на
  чтение, корень только на чтение, сброс capabilities, обязательный `--user`),
  `workspace` (запись в рабочую копию, корень только на чтение и `tmpfs`),
  `privileged` (сеть `bridge`, `host` только здесь, без `--read-only`).
  Уточняющие поля сужают уровень, но не расширяют его.
- **Рабочий каталог.** Рабочая копия монтируется в `/workspace`, `cd` и `cwd`
  отображаются в `/workspace/<путь>`; выход за корень — инфраструктурная
  ошибка (контейнер не запускается).
- **Отказы, коды и таймаут.** Строка с shell-синтаксисом отклоняется (оболочка
  не подставляется); код `125` — инфраструктурная ошибка, `126`/`127` — код
  команды, `OSError` — инфраструктурная ошибка; таймаут убивает дерево
  процессов и снимает контейнер (`docker rm -f`, потолок 10 с).
- **Выбор бэкенда профилем.** `backend_from_profile(...)` — единственная точка
  выбора: `run_command` и условие `until_bash` графа исполняются выбранным
  бэкендом. Рабочий каталог и таймаут команды задаёт вызывающий код
  (`PROKOP_WORKSPACE`, таймаут инструмента); `backends.workdir` и
  `backends.timeout` действуют, когда аргумент не передан. Ответ `run_command`
  получает поле `backend` только для не-локального исполнения, инфраструктурный
  сбой отдаётся как `{ok: false, error, hint}`.
- **`doctor`.** Чек `docker`: выбранный бэкенд, наличие CLI, ответ демона
  (проба ≤ 3 с), уровень и образ; недоступный Docker — предупреждение, а не
  сбой команды.
- **`backends/execution.py`.** Общие примитивы исполнения для обоих бэкендов:
  окружение дочернего процесса в UTF-8, детекция `cd`, убийство дерева
  процессов, признак shell-синтаксиса.

### Изменено

- Версия пакета — 0.9.0 (`pyproject.toml`, `prokop.__version__`).
- Локальный бэкенд переиспользует примитивы `backends/execution.py`; публичные
  имена `_child_env`, `_CD_RE`, `_kill_tree`, `OUTPUT_ENCODING`, `UTF8_ENV`
  сохранены, поведение не менялось.
- `Config` получает секцию `backends` с round-trip через файл профиля;
  неизвестный тип бэкенда по-прежнему даёт `InfrastructureError`.

### Исправлено

- **Не-словарная секция `backends` больше не включает локальное исполнение.**
  `Config.from_dict` поднимает `ConfigError` (CLI — код `1`, сообщение без
  стека), если секция задана скаляром или списком: раньше `backends: docker`
  превращалось в пустую секцию, и команды шли на хосте, хотя профиль просил
  контейнер.
- **Неизвестный ключ `backends.docker` — ошибка с именем ключа.** Опечатка
  (`levle`, `mount`) больше не отбрасывается: она давала уровень `workspace` и
  пустой список монтирований без единого сообщения, то есть молча ослабляла
  изоляцию.
- **Путь рабочей копии проверяется до запуска.** Запятая, кавычка и UNC-путь
  отклоняются тем же правилом, что и монтирования, с внятным текстом вместо
  кода `125` от docker; каталог при этом не создаётся.
- **Имена переменных окружения фильтруются по форме.** Имя с `=` (или
  недопустимыми символами) не форвардится ни в `-e`, ни в окружение docker CLI,
  поэтому значение не может попасть в argv.

### Тесты

- Версия 0.9.0; полный прогон: **1807 passed**, 1 skipped (собрано 1808); было
  1718 после 0.8.0. Новые наборы: `test_docker_backend` (контракт argv, уровни,
  секреты, `cwd`, коды, таймаут), `test_backend_config_docker` (разбор секции,
  round-trip, тексты ошибок), `test_backend_selection` (выбор профилем в
  `run_command`/`until_bash`, запрет отката, политика до бэкенда) и пять тестов
  `doctor` в `test_cli`. Реальный Docker в тестах не нужен: CLI подменяется
  скриптом в `tmp_path`, записывающим argv.

### Известные ограничения

- **Цена запуска.** Команда поднимает контейнер: ≈0.3–1 с накладных расходов
  против подпроцесса (зависит от образа и диска); образ `python:3.12-slim` при
  первом запуске может скачиваться.
- **bind mount на Windows** идёт через Docker Desktop: путь с запятой или
  кавычкой и UNC-путь отклоняются валидацией; права файлов внутри контейнера
  отличаются от хостовых, производительность на больших деревьях ниже, чем на
  Linux.
- **Изоляция ≠ песочница.** Уровни ограничивают сеть, файловую систему и
  capabilities контейнера, но `privileged` не ограничен по записи и сети; слой
  `security` фильтрует команды, а не изолирует процессы.
- **`until_bash` на уровне `restricted` может падать**: рабочая копия там
  смонтирована `:ro`, поэтому условие, которому нужно писать в неё (маркер,
  временный файл), вернёт ненулевой код. Условия держите читающими или выбирайте
  уровень `workspace`.
- Docker не проверяется реальным демоном в CI: контракт argv покрыт тестами на
  фейковом CLI, совместимость с конкретной версией Docker ловят `doctor` и
  первый реальный запуск.

## [0.8.0] - 2026-12-14

### Добавлено

- **Верификация сводки субагента (W11).** Секция `subagents` получает `verify`
  (`off|self|reviewer`, по умолчанию `off`) и `verify_model` (`null` — модель
  проверяемого ребёнка/родителя). Режимы: `off` — поведение 0.7.0
  байт-в-байт; `self` — второй ход того же ребёнка с `SELF_CHECK_PROMPT`
  (сводка остаётся сводкой первого хода, `api_calls` суммируются);
  `reviewer` — отдельный `leaf`-ребёнок без инструментов с
  `max_iterations=1` на глубине проверяемого, вердикт — JSON
  `{"ok", "issues", "corrected"}`. Проверяющий не проверяется повторно
  (рекурсии нет), работает в границах бюджета дерева; при исчерпании —
  пропуск без падения.
- **Контракт результата.** `SubagentResult` получает `verified`, `verify_mode`,
  `verify_issues`, `verify_correction`; `to_dict()` добавляет их только при
  наличии вердикта, поэтому при `off` словарь — прежние девять ключей 0.7.0.
  `ChildSpec` получает `verify`, `purpose` (`work|verify`) и `allow_tools`.
- **Доставка и граф.** `pump.format_completion` добавляет блок
  «Проверка: не пройдена (N замечаний)» с пунктами и «Предлагаемая правка: …»;
  граф передаёт этот блок в контекст зависимого шага (`context_from`), статус
  шага остаётся `done` — отказ не блокирует доставку и не роняет шаг.
- **Учёт расхода.** `usage.subagents.verify` при `verify != off`:
  `{mode, spawned, api_calls, tokens_in, tokens_out, cost, ok, rejected,
  skipped, skipped_reasons}`; проверяющий не попадает в `spawned`/`statuses`/
  `max_depth_reached`. `USAGE_KEYS` не менялись; при `off` ключа `verify` нет.
- **Детерминированный предфильтр.** Сводки не в статусе `done`, пустые,
  короче порога или с маркером `[REPLAY_EXHAUSTED]` не отправляются на проверку.

### Изменено

- Версия пакета — 0.8.0 (`pyproject.toml`, `prokop.__version__`).
- `self`-проверка не переводит успешного ребёнка в `TRUNCATED`, даже если
  израсходовала остаток бюджета дерева.

### Исправлено

- Причина пропуска проверки не теряется: пишется в журнал
  `prokop.subagents.verify` в обоих режимах; в `reviewer` дополнительно
  считается в `verify.skipped_reasons` (предфильтр, бюджет, неразобранный
  вердикт, статус проверяющего, сбой спавна).
- `ReviewerSpec.to_child_spec()` сохраняет контракт проверяющего:
  `purpose="verify"`, `allow_tools=False`, `verify="off"`, `config` — рекурсия
  и инструменты родителя исключены.
- Граф не подставляет режим: блок проверки рисуется только при непустом
  `verify_mode` узла.

### Тесты

- Версия 0.8.0; полный прогон: **1718 passed**, 1 skipped (собрано 1719);
  было 1712 после T8, 1694 после T5 и 1571 на момент 0.7.0. Новые наборы:
  `test_subagents_verify*` (ядро, контракт, `self`, `reviewer`, учёт, golden
  `off`) и `test_graph_verify_context` (блок в контексте шага); фикс G4
  добавил тесты причин пропуска, контракта `to_child_spec()` и fallback графа.

### Известные ограничения

- По умолчанию верификация выключена (`verify: "off"`) — поведение 0.7.0 не
  меняется; включать нужно явно в профиле.
- Проверяющий видит только ЗАДАЧУ, МАТЕРИАЛ и СВОДКУ: tool-evidence (вызовы
  инструментов, их вывод) в контекст проверки не попадает.
- Повтор ребёнка не делается: при отказе доставляется исходная сводка с
  замечаниями и предлагаемой правкой, `status` остаётся прежним.
- `self`-проверка не бесплатна: её расход идёт в общие счётчики ребёнка
  (`api_calls`/`tokens`/`cost`), а `usage.verify` показывает `spawned=0` —
  отдельного ребёнка нет, второй ход оплачивается из бюджета того же дерева.
- Латентность `reviewer`: проверка выполняется до `completions.put`, поэтому
  таймаут узла графа включает вызов проверяющего.
- Параллелизм: проверяющий занимает слот дерева, но не проходит
  `SubagentRegistry`/`max_children`; при `max_children=4` возможно до 4+4
  одновременных вызовов (дети + проверяющие).

## [0.7.0] - 2026-12-16

### Добавлено

- **Два роя на рабочих данных (веха M4)**. Графы собираются из штатного DSL и
  исполняются на реальных контурах: `sweep-domains` — 13 хостов реестра доменов
  (`fan_out` с лимитом 3, 15 шагов, сведение 13 досье, отчёт вебмастеру) и
  `legal-deadlines` — сроки картотеки `DL` (триаж → развилка «есть просрочка» →
  отчёт, 148 карточек, 136 в области, 54 просрочки). Эксперимент —
  `experiments/2026-12-16_M4-swarms/`.
- **Детерминированные сборщики данных** (stdlib + PyYAML, без новых
  зависимостей): `probe_domains.py` (DNS `getaddrinfo`, TLS `getpeercert` с
  датой и CN из DER для непроверенного сертификата, HTTP `urllib` без
  редиректа, `--check` без сети, `--emit-fixture`), `collect_deadlines.py`
  (`status in (open, missed)`, `days_left` от явного `--as-of`, сортировка
  просрочка → ближайшие, `source_fingerprint` до/после),
  `fingerprint.py` (sha256 по глобам, `--snapshot`/`--compare`, `changed=0`).
- **Харнесс прогона роя** (`experiments/…/run.py`): отпечаток «до» → данные →
  профиль `work/<граф>/profile/config.yaml` → `GraphRunner` напрямую (нужен
  `runtime.snapshot()`: токены, стоимость, `spawned`, глубина) → сэмплер
  `runtime.engine.list()` каждые 0.25 с (`peak_children`) → `results.jsonl` →
  `report.md` → отпечаток «после» → `evidence.json`/`evidence.ok`; режимы
  `--write`, `--rebuild`, `--validate-only`, `--resume`.
- **Независимая проверка отчёта** (`scripts/check_report.py`): строки отчёта
  сверяются с машинным срезом (`probe.json`/`deadlines.json`), `OK` запрещён у
  хоста с ошибкой DNS/TLS, `P0`/`P1`/«просрочек» пересчитываются.
- **Read-only профиль прогона**: `toolsets.enabled: [core]`, `security.commands.deny: ["*"]`,
  делегирование с потолками (`max_children 3`, `child_iteration_budget 3`,
  `tree_cost_budget 0.05`), `learning.enabled: false`, `memory.provider: builtin`.
- **Гейт записи в чужой контур**: в режиме `M4_WRITE=1` после отчёта граф встаёт
  на `wait("approve_write", attention="юрист / человек")` (код возврата `3`,
  `gate_id` в `results.jsonl`), шаг `write_request` формирует **только payload**
  записи и ничего не исполняет; продолжение — `graph resume` после ответа человека.
- **CI-тест графов** (`src/tests/test_m4_graphs.py`): 7 офлайн-проверок на
  синтетических фикстурах (`data/fixtures/probe.json`, `data/fixtures/deadlines.json`) —
  валидность обоих графов, 13 веток/лимит 3/15 шагов/`max_steps`, стабильность
  `structure_hash` и различие режимов, гейт только в режиме записи.

### Исправлено

- **Адресация сводок субагента.** `DelegationEngine._run_child` ставил
  `subagent_id` только в ветках остановки и ошибки, поэтому успешная сводка
  приходила с `subagent_id=None`; `GraphRunner` адресует сводки по этому id и
  ждал «свою» вечно — `prokop graph run|resume` с живым runtime вставал на первом
  шаге. Теперь движок всегда переносит id порождения в результат (свёртка пакета
  адресуется по `delegation_id`), а раннер дополнительно умеет находить сводку
  без id по паре (цель, контекст).

### Изменено

- Версия 0.7.0; прогон тестов: **1571 passed**, 1 skipped (собрано 1572);
  было 1558 в 0.6.0.

### Известные ограничения

- **Запись в `SERV_URIST` не выполняется**: граф формирует payload запроса и
  останавливается на гейте; фактическая запись — отдельный change.
- **ПДн**: тела карточек сроков (`title`/`what`/`basis`) в машинный вывод и в
  дайджест не переносятся — только `id/date/days_left/owner/case`; в отчётах и
  фикстурах персональных данных нет.
- **Сеть только системный резолв**: проба использует `socket.getaddrinfo`, TLS и
  HTTP; WHOIS, панели регистраторов и API-запросы не выполняются, поэтому дата
  продления домена по-прежнему требует кабинета.
- Стоимость прогона в `results.jsonl` — оценка по тарифам `deepseek-chat`
  (0.28/0.42 USD за 1M токенов), а не счёт провайдера.

## [0.6.0] - 2026-12-13

### Добавлено

- **Граф шагов (`graph`, веха M3)**. План работы описывается кодом: шаги,
  ветки, условия, циклы и паузы. Пакет `prokop/graph`: `model` (узлы
  `StepOp`/`FanOutOp`/`WhenOp`/`WaitOp`/`LoopOp` как `dataclass(frozen=True)`,
  `Graph`), `dsl`, `validate`, `runner`, `state`.
- **DSL**. `step(goal, role, context, context_from, timeout)`,
  `fan_out(branches, limit=3)`, `when(pred, then, else_)`,
  `wait(attention, reason)`, `loop(body, until, until_bash,
  max_iterations=10)`. `needs=None` — зависимость от предыдущего объявленного
  узла (в ветке — от контейнера), `needs=()` — независимый корень; узлы
  неизменяемы, у конструкторов нет побочных эффектов.
- **Структурный хеш**. `Graph.structure_hash()` — sha256 канонического JSON
  без таймстампов: одинаковый граф даёт одинаковый хеш в любом прогоне,
  предикаты-функции хешируются байткодом и константами.
- **Валидатор** (`validate`, `validate_or_raise`). 15 кодов: `dup_id`,
  `bad_id`, `unknown_need`, `self_need`, `cycle`, `unreachable`,
  `orphan_context_from`, `fan_out_limit`, `fan_out_empty_branch`,
  `loop_needs_condition`, `loop_bounds`, `nested_loop`, `wait_in_fan_out`,
  `wait_in_loop`, `max_steps_too_small`. Замечание несёт путь узла, для
  `cycle` — путь цикла (`a -> b -> a`). Некорректный граф не тратит ни одного
  делегирования.
- **Раннер** (`GraphRunner`). Топологический порядок (Кан, тай-брейк по
  индексу объявления), последовательное исполнение, **fail-closed**: первый
  `failed` останавливает граф. `max_steps` считается по фактическим шагам
  (итерации цикла тратят лимит). Runtime создаётся лениво на первом шаге —
  граф без шагов исполняется без модели.
- **Шаг и ветки**. `step` → `delegate` с ожиданием **своего** `subagent_id`
  (общий насос сводок: ветки не съедают результаты друг друга);
  `fan_out` → ветки параллельно под **общим на прогон** семафором
  (`min(limit, subagents.max_children)`) с сохранением порядка веток и
  результатов; вложенный `fan_out` не поднимает пик детей.
- **Условие и цикл**. `when` — предикат над `GraphContext` (строка или
  функция), исключение в предикате роняет узел. `loop` — тело цепочкой до
  `until(ctx)` или `until_bash` (argv без оболочки, останов на `exit_code=0`);
  `until_bash` проходит политику и журнал безопасности как `run_command`
  (`DENY`/`ASK` не исполняются, узел `failed`); сбой сборки команды — внятная
  ошибка узла, а не «условие ложно». Исчерпание `max_iterations` →
  `failed`/`loop.exhausted`. Исчерпание бюджета дерева → узел `failed`
  «бюджет дерева исчерпан».
- **Пауза `wait` и продолжение**. Узел `wait` создаёт гейт
  `wait:<id>` (`trigger="attention"`) поверх `gates`; процесс выходит с кодом
  **3**, повторный вход в паузу не создаёт второй гейт. `approved` продолжает
  исполнение, `denied` даёт `status=denied` и не исполняет шаги после паузы.
  Снимок прогона — в `turns.state["graph"]` через `runs.state`
  (статус, шаги, завершённые узлы, результаты, `gate_id`, `paused_at`,
  `structure_hash`, источник графа); `resume` сверяет `structure_hash`
  (`ResumeRejected` на чужой граф) и доигрывает план без повторного
  исполнения завершённых узлов. Пауза переживает перезапуск процесса.
- **CLI**: `prokop graph validate <файл>` (`{ok, codes, issues}`),
  `graph run <файл>` (`status`, `run_id`, `gate_id`, код 3 на паузе),
  `graph resume <run_id> [файл]`, `graph show <run_id>`; `--json` у всех
  команд. `turns resume` на граф-записи объясняет правильную команду вместо
  падения. Вложенные узлы печатаются один раз — внутри ветки.

### Изменено

- Версия 0.6.0; прогон тестов: **1558 passed**, 1 skipped (собрано 1559);
  было 1356 в 0.5.0.
- `Context` CLI получил шов `graph_runtime_factory` (тесты подменяют runtime
  графа, не поднимая провайдера).
- Снимок состояния хода (`turns.state`) теперь может нести ключ `graph`;
  схема `state.db` не менялась (остаётся v2).

### Ограничения

- `wait` внутри ветки `fan_out`, в теле `loop` и вложенные циклы запрещены
  валидатором (`wait_in_fan_out`, `wait_in_loop`, `nested_loop`): резюме
  внутри цикла повторило бы шаги и могло исчерпать `max_steps`.
- `until_bash` — одна команда по правилам `run_command` (argv без оболочки):
  `&&`, пайпы и подстановки не поддерживаются.

## [0.5.0] - 2026-12-13

### Добавлено

- **Durable-гейты подтверждения** (`gates`): опасный вызов останавливает ход
  **до исполнения** и превращается в запись в `state.db` (таблица `gates`),
  а не в ожидание внутри процесса. Источник гейта — политика
  (`NEEDS_APPROVAL` → `trigger="policy"`) или список `gates.tools`
  (`trigger="config"`); `DENY` гейта не создаёт. Секция `gates` (`enabled`
  по умолчанию `false`, `tools`, `pause_on=["ask"]`) — поведение без
  настройки не меняется.
- **Идемпотентность и ответ** (`gates/store.py`): ключ
  `sha256(session_id|turn_id|tool_call_id)` с `UNIQUE` — повтор паузы
  возвращает тот же гейт; ответ/отмена — условный переход только из
  `pending`, второй ответ даёт `changed=false` и ничего не перезаписывает.
- **Продолжение хода** (`AgentTurn.resume`): незавершённые `tool_call`
  исполняются с предодобрением (одобрено) или получают JSON-ошибку
  «отклонено человеком» (отклонено); пролог не повторяется, но системный
  промпт пересобирается байт-идентично исходному ходу. Статус хода
  `paused → resuming` — условный `UPDATE` с проверкой числа строк.
- **Журнал прогона** (`runs`): `runs/<run_id>.jsonl` с `seq`/`ts`/`type`,
  байтовый курсор в `state.db`, инкрементальное чтение (неполный хвост не
  съедается), атомарный экспорт: `journal/<run_id>.jsonl` (детерминированный,
  одинаковый sha256 при повторе) и `handoff/<run_id>.{json,md}` (статус,
  ожидающий гейт, срез событий от курсора, команда продолжения).
- **Состояние хода** (`runs/state.py`): таблица `turns` (сообщения, свободное
  состояние, времена, причина окончания), сериализация сообщений по шести
  полям, `save`/`load`/`claim`.
- **Схема `state.db` v2**: таблицы `turns`/`gates`/`runs`, индексы
  `idx_turns_status`/`idx_gates_status`; файл v1 открывается без переписи
  данных (`IF NOT EXISTS` + поднятие `user_version`).
- **Секреты — в один модуль** (`security/redact.py`): `mask_text`
  (флаги, `KEY=`, `Bearer`, `sk-…`, `ghp_…`), `mask_payload` (рекурсивно;
  ключи `token/key/secret/password/authorization/api_key` скрываются
  целиком). Маскировка — на записи события, в гейтах и повторно на экспорте;
  аудит продолжения не дублирует `ask` (предодобрение гейтом).
- **CLI**: `turn --gate/--no-gate`, `gates list|show|answer`,
  `turns list|show|resume`, `runs list|show|export --to journal|handoff`,
  `--json`, код возврата **3** для паузы (`{"status":"paused","turn_id",
  "gate_id","question","command"}`).

### Изменено

- Версия 0.5.0; прогон тестов: 1356 тестов (было 1225).
- `Config` получил секции `gates` и `runs`; существующие профили читаются без
  изменений (отсутствие секций = прежнее поведение).
- `paths.py`: каталоги профиля `runs/`, `journal/`, `handoff/` и резолверы.
- **Решение на продолжении берётся из записи гейта**, а не из флага команды:
  `approved` — исполнение, `denied`/`cancelled` — JSON-отказ «отклонено
  человеком» без исполнения, `pending` — повторная пауза. Флаг `turns resume
  --deny/--approve` отвечает только на ещё не отвеченные гейты.
- **Гейт на каждый вызов**: вызов без записи гейта (например, второй
  `tool_call` того же assistant-сообщения) на продолжении проходит через хук
  заново и получает собственный гейт; одно одобрение не закрывает весь пакет.
- **`runs.enabled` учитывается**: при `false` прогон и журнал не создаются,
  гейты и `turns resume` работают.
- **Финал хода — условный `claim`** (`resuming → completed|failed`) с
  `ended_at`/`end_reason`; `save` не затирает `ended_at` в `NULL`.
- Аргументы инструмента в предмете гейта маскируются структурно
  (`mask_payload`): значение `api_key`/`token` не попадает в `gates.subject`
  и `handoff`.
- Fail-closed: если хук гейта упал для инструмента из `gates.tools`, вызов
  не исполняется (tool-результат «гейт недоступен»); для остальных вызовов
  поведение прежнее (policy-`ASK` отклоняет диспетчер).

### Известные ограничения

- **Интерактивные гейты в `chat`/`tui`/`gateway` не подключены**: пауза
  доступна через `turn --gate` / `turns resume`, в интерактивных режимах
  подтверждение остаётся прежним (в ходе диалога).
- **TTL протухания гейтов** не реализован: статус `expired` в перечне есть,
  автоперевод ожидающих гейтов в него — следующий шаг.
- **`runs --follow`** (потоковое чтение журнала) не реализован; срез событий
  доступен через `runs show`/`runs export`.
- **`runs.keep` не применяется**: автоочистка старых прогонов объявлена
  настройкой, но не выполняется.
- Пауза на вызове без `tool_call_id` схлопывает гейты хода: ключ
  дедупликации строится из `session|turn|call_id`.
- **Разрыв `seq` при аварии записи**: событие пишется в файл и `events`
  обновляется в одной транзакции, но если процесс упадёт между записью строки
  и коммитом, в журнале останется строка без сдвига счётчика — следующий
  `seq` её повторит. Для журнала прогона это допустимо (чтение по offset не
  зависит от `seq`), автопочинка не выполняется.

## [0.4.1] - 2026-12-13

### Добавлено

- **Реестр проектов и сессий** (`orchestrator/registry.py`): read-only чтение
  `opencode.db` (только `project`, `project_directory`, `session` — по одному
  `SELECT … ORDER BY time_updated DESC LIMIT n`, таблицы `message`/`part` не
  читаются никогда: база у владельца ~6.6 ГБ). Обогащённый снимок
  `~/.prokop/<профиль>/orchestrator/registry.json` (`version`, `updated_at`,
  `projects`, `sessions`, `aliases`) пишется атомарно (`tmp` + `os.replace` +
  `fsync` под `_FileLock`). Graceful degrade: нет файла, чужая схема, битые
  строки — пустой снимок или последний известный, без исключения.
  На машине владельца: 114 проектов / 200 сессий за 0.05 с.
- **Роутер проекта и агента** (`orchestrator/router.py`): детерминированные
  правила без LLM — `session_id` → путь → тег `#project:<alias>` → имя проекта →
  алиас → `routing_keywords` → `global` → `cwd`; возврат
  `Route(project, agent, reason)`; неоднозначность → `None` и один уточняющий
  вопрос (`route_with_question`).
- **Очередь с семафором** (`orchestrator/queue.py`): очередь поверх
  `orchestrator/tasks.json` (отдельного `queue.json` нет). Семафор
  `PROKOP_ORCH_MAX_PARALLEL` (по умолчанию 2, потолок 3) и не больше одной
  `running`-задачи на проект; `enqueue/take/complete`, выбор и запись под одной
  блокировкой (`tasks.transaction`).
- **Sweeper осиротевших прогонов** (`orchestrator/sweeper.py`): `Get-CimInstance
  Win32_Process` (Windows) / `ps` (POSIX), без `psutil`. Кандидат — `opencode run`,
  чей pid записан в `tasks.json` (задача закрыта либо `running` дольше порога:
  `--min-age`/`PROKOP_ORCH_ORPHAN_AGE`, по умолчанию 1 ч). Kill дерева
  (`taskkill /T /F`, `killpg`), задача → `blocked` + `note: orphan_killed`,
  событие в NDJSON-лог; процессы вне `tasks.json` не трогаются. CLI:
  `python -m prokop.orchestrator.sweeper [--dry-run]` → «кандидатов: N».
- **Крон → оркестратор** (`cron/ticker.py`, `cron/delivery.py`): задание с целью
  доставки `opencode…` больше не уходит в `deferred_agent` — тик ставит задачу в
  `orchestrator/tasks.json` (промпт + `#project:<alias>` из цели), поднимает
  detached-воркер, отчитывается в трекер (`[ ]` — ждёт, `[!]` — блок) и кладёт
  квитанцию в `cron/outputs/<job.id>/<stamp>.txt`; `resolve_delivery("opencode…")`
  → `LocalDelivery`. Ошибка постановки/запуска → вотчдог + `blocked` с
  `note: launch_failed`, тик не падает.
- **Реестр задач**: поле `note` (пометка исхода) и `tasks.transaction()` —
  реестр под одной блокировкой `load → mutate → save`.

### Известные ограничения

- **Семафор очереди не применён к крон-воркеру**: `worker.launch` →
  `worker.run_task` берёт задачу по id (`tasks.claim`) мимо `queue.take`, поэтому
  задание крона поднимает воркер независимо от `PROKOP_ORCH_MAX_PARALLEL`. Лимит
  2–3 действует для диспетчеров, которые берут задачи через `queue.take`
  (перевод воркера на `queue.take` — следующий шаг).
- **`cron/outputs` получает квитанцию тика, а не итог прогона воркера**: воркер
  про cron-outputs не знает, поэтому в файле — какие задача/проект/агент
  поставлены; итог прогона остаётся в `orchestrator/logs/<task_id>.ndjson`.
- Реестр не сканирует `D:\OBS_*`/`D:\opencode` на `.prokop\tasks.md`
  (`initialized` определяется только у проектов из `opencode.db`);
  MCP-инструменты `prokop_orchestrate_list`/`prokop_registry_refresh` ещё не
  заведены; smoke против живого opencode не проводился (платный прогон).

### Изменено

- Версия 0.4.1; прогон тестов: 1225 тестов (было 1169).

## [0.4.0] - 2026-12-13

### Добавлено

- **Субагенты (W10)** (`subagents`, `config`, `tools`, `cli`, `tui`): делегирование
  подключено к агенту. Секция профиля `subagents` (`enabled`, `max_depth` 1..5 с
  двойной проверкой, `orchestration_enabled`, `max_children`, `child_model`,
  `child_memory` `off`/`inherit`, бюджеты ребёнка `child_iteration_budget`/
  `child_wall_seconds`/`child_cost_budget`, бюджеты дерева `tree_iteration_budget`/
  `tree_wall_seconds`/`tree_cost_budget`/`tree_max_children`, `delivery_max_turns`)
  с кругом `from_dict`/`to_dict`; всё по умолчанию выключено.
- **Дерево-бюджет и глубина** (`subagents.tree`, `subagents.engine`): `DelegationTree`
  с общим счётчиком и потокобезопасным резервированием детей; `TreeBoundBudget`
  привязан к ходу ребёнка (итерации идут в дерево), тарифы доходят до `AgentTurn`
  (стоимость списывается), исчерпание дерева → `TRUNCATED` и отказ следующего
  `spawn`; глубина передаётся в `ChildSpec` (ребёнок-оркестратор — `depth + 1`).
- **Изолированный дочерний ход** (`subagents.child`): `build_child_turn`/`run_child` —
  свежая история и транспорт, собственный системный промпт, тулсеты родителя за
  вычетом заблокированных (память — по префиксу `memory_`; схемы без обработчика не
  отдаются), read-only память при `child_memory: inherit`; статусы
  `DONE`/`TRUNCATED`/`FAILED`/`STOPPED`.
- **Инструмент `delegate` + набор `subagents`** (`subagents.tool`, `tools.toolsets`):
  движок приходит из `ContextVar` (сборка инструментов чистая), набор с capability
  `delegation`; при снятом `subagents.enabled` набор принудительно выключен даже при
  явном `toolsets.enabled`, при включённом — `delegate` последней схемой.
- **Сессионная доставка сводки** (`subagents.runtime`, `subagents.pump`, `cli`, `tui`):
  один событийный цикл на сессию; сводка доставляется отдельным ходом как
  user-сообщение (системный промпт не меняется), `delivery_max_turns` — ходов за
  проход; одноразовый `turn` ждёт дерево до `tree_wall_seconds` и отменяет
  оставшихся детей без сирот.
- **`usage.subagents`** (`spawned`, `api_calls`, `tokens_in`, `tokens_out`, `cost`,
  `wall_s`, `max_depth_reached`, `statuses`, `delivered`, `lost`): в
  `prokop turn --json`; готовые недоставленные сводки не теряются молча.

### Изменено

- `Config` получил секцию `subagents`; существующие профили читаются без изменений
  (отсутствие секции = поведение «выключено»).
- Покрытие: 1169 тестов (было 1047).

## [0.3.0] - 2026-12-13

### Добавлено

- **Оркестратор: MVP W9** (`orchestrator`, `prokop_mcp`, `docs`): кросс-проектная
  диспетчеризация задач через headless-сессии opencode. `prokop_orchestrate`
  асинхронен: задача пишется в реестр `orchestrator/tasks.json` (`queued`), промпт —
  в `orchestrator/prompts/<id>.txt`, поднимается detached-воркер
  `python -m prokop.orchestrator.worker --task <id>`, ответ — `{task_id, status}`
  сразу; `prokop_orchestrate_status` отдаёт статус, `session_id`, стоимость, токены,
  итог и последнюю строку NDJSON-лога. Реестр задач: атомарная запись
  (`tmp` + `os.replace` + `fsync`) под `_FileLock`, карантин битого файла
  (`tasks.json.broken-<ts>`) вместо затирания пустым, взятие задачи — атомарный
  переход `queued→running` (`claim`/`take_next`), повторный запуск завершённой или
  уже выполняемой задачи отклоняется. Блокировка перестала «сдаваться» на исчезнувшем
  маркере: ретраит до дедлайна, не теряет fd на POSIX, а при неудаче отдаёт
  `ACQUIRE_FAILED` вместо записи без сериализации (регресс: 8 процессов × 20 записей →
  160/160 задач и 160/160 строк трекера).
- **Трекер-адаптер с режимами** (`orchestrator.reporter`): `PROKOP_TRACKER_MODE` =
  `off` (трекер не трогаем) / `file` (строка в `tasks.md` под `_FileLock` + `RLock`) /
  `mcp` (MCP-трекер fin-memory: `Accept: application/json, text/event-stream`, SSE,
  `Mcp-Session-Id`, `tools/call` `task_add`/`task_update`, статусы
  `active|waiting|done|blocked`, номер задачи — из ответа `OK: #<id>`).
  `PROKOP_TRACKER_READONLY=1` запрещает любую запись (зеркало только для чтения);
  локальный `#id = max+1` — только при явном `allow_local_ids=True`, иначе строку не
  пишем; глобальный трекер резолвится от профиля (`PROKOP_HOME`/`PROKOP_PROFILE`).
- **Сбор результата и retry** (`orchestrator.collect`): `--fork` отправляется только
  вместе с `--session <id>` первой попытки или `--continue` (требование opencode
  1.19.6), отсутствие бинаря — `OrchestratorError` без значений окружения; разбор
  NDJSON проверен синтетической фикстурой 1.19.6 (BOM, мусорные строки,
  `message.updated`, финальный `result` с cost/tokens/durationMs).
- **Документация**: раздел «Через opencode (MCP)» в `docs/GUIDE.md` —
  `prokop_orchestrate` и `prokop_orchestrate_status`; строка кросс-проектной
  диспетчеризации в `docs/PARITY.md`; дельты спеки `orchestrator` (dispatch — async
  orchestrate и статусы, tracker-reporting — режимы/read-only/tasks.json/worker,
  registry — фактическая схема 1.19.6 без `session_input`,
  scheduler-orchestration — target `opencode` через воркер).

### Изменено

- Планировщик (`cron.store`): `JobStore.locked()` больше не выполняет тело без
  блокировки — при неудаче бросает `LockError` с кодом `ACQUIRE_FAILED`; `_FileLock`
  на POSIX не удаляет lock-файл (снимает только `flock`), чтобы ожидающий не взял
  блокировку на уже удалённом inode.

## [0.2.0] - 2026-12-13

### Добавлено

- **Контекст и индекс сообщений (W4)** (`store`, `memory`, `loop`): сообщение
  индексируется в момент записи — `add_message` в одной транзакции
  (`BEGIN IMMEDIATE`) пишет строку, оба FTS-индекса (`messages_fts`,
  `messages_fts_tri`) и счётчики сессии; при сбое индексации откатывается всё,
  повторная индексация адреса `(session_id, position)` заменяет запись, а
  `ensure_fts` (создание таблиц и починка пустого индекса) выполняется один раз
  при открытии хранилища. Забытое не воскресает: `forget` пишет надгробие в
  `forgotten_terms` (терм, основы, `message_cutoff` — наибольший `messages.id`
  на момент забывания), `rebuild_fts` и `index_message` пропускают подавленные
  сообщения, `--all` накрывает срез по `id`, а сообщения, добавленные после
  забывания, индексируются как обычно; таблица аддитивная, `PRAGMA user_version`
  остаётся 1, `state.db` побочно не создаётся. Сжатие контекста включено в цикл
  хода: порог 60 сообщений (голова 2, хвост 8, не больше 3 попыток), пара
  `assistant.tool_calls → tool` не разрезается, хвост не дублируется, сводка
  маркирована `[CONTEXT SUMMARY]: `, без суммаризатора берётся детерминированная
  заглушка, сбой сжатия не роняет ход, sha256 системного промпта до и после
  сжатия совпадает.
- **Learning Loop (W3), M-3** (`learning`, `skills`, `cli`): признаки «сложного хода»
  (≥5 ответов модели, ≥8 вызовов инструментов, ≥3 разных инструмента, исправленная
  ошибка, ≥3 повтора одного инструмента, успешный `skill_manage`; порог — 2 признака)
  дают кандидата в навык, а в финализации — tool-сообщение `learning_nudge`, которое
  не уходит модели (фильтр в подготовке сообщений API): дополнительных вызовов нет,
  sha256 системного промпта стабилен, ошибка хука ход не роняет, overhead
  финализации — медиана 0.8 мс. Кандидаты лежат в
  `<профиль>/learning/candidates/<id>.json`, дедуплицируются по
  `sha256(вид + маршрут инструментов + причина)` и ограничены суточным лимитом
  (`learning.max_candidates_per_day`, состояние `learning/state.json`); навык
  появляется только после `prokop skills promote <id>` — публикация пишет
  `metadata.prokop{origin: agent, candidate_id}`, заводит метрики и пересобирает
  индекс навыков с `generation + 1`. Новая секция `learning` (`enabled` по умолчанию,
  `practices_dir`), команды `skills candidates [--import-practices --path]`,
  `skills promote`, `skills curate`; в `turn --json` — блок `learning`.
- **Стык SERV_PRACTICA** (`learning/practices.py`): карточки
  `03_Каталог_практик/*.yaml` со статусом `validated`/`validating` и непустым
  `evidence` переносятся в кандидатов вида `practice` (`sensitive` пропускаются, текст
  маскируется скраббером); источник читается только на чтение, витрина `marts.db`
  открывается SQLite в режиме `mode=ro` с `PRAGMA query_only` и только через белые
  `SELECT` — mtime и sha256 витрины не меняются.
- **Счётчики навыков** (`skills/metrics.py`): `<корень навыков>/.metrics.json` хранит
  `use_count`, `patch_count` и `last_used`; запись атомарная через
  `paths.replace_file`, битый или отсутствующий файл считается пустым. `skill_view`
  инкрементирует использование, `edit`/`patch` — правки, `skills_list` счётчики не
  трогает; обнаружение навыков читает `provenance`/`pinned` из `metadata.prokop` и
  подмешивает счётчики.
- **Гейт `bench-gate` в CI** (`bench`, `.github/workflows/bench-gate.yml`): workflow
  прогоняет `bench/tests` и replay-гейт `python -m bench gate --agent fake,prokop`
  (на PR — сравнение с baseline, на `main` — публикация результата) на 9 задачах
  (`k = 3`, 54 строки); baseline `gate-v1` зафиксирован в
  `bench/baselines/gate-v1.json` (taskset/harness sha256, метрики стабильности).
  Этим закрыт долг: гейт не только существует локально, но и проверяется в CI.
- **Wire-up памяти и навыков в ходе** (`cli`, `memory`, `skills`, `tools`): `run_turn_once`
  собирает менеджер памяти (по умолчанию файловый провайдер профиля) и наборы
  инструментов по `toolsets.enabled` (по умолчанию `core`), схемы `memory_*` и `skill_*`
  уходят модели; `memory.provider: builtin` возвращает прежнее поведение, а `doctor`
  показывает провайдера, путь и размер файла памяти.
- **Адаптер MAX** (`gateway/max.py`): полноценная реализация контракта
  `PlatformAdapter` для российского мессенджера поверх Bot API
  (`platform-api2.max.ru`) через `httpx`, без новых зависимостей —
  подключение с проверкой токена (`GET /me`), отправка текста с разбиением по
  лимиту 4000 символов и контекстом ответа, индикатор набора (только
  групповые чаты), информация о чате, отправка файлов двухшаговой загрузкой
  (`POST /uploads` → загрузка → токен вложения), длинный опрос с указателем
  `marker` и нормализация событий (`message_created`, `message_callback`) в
  событие гейтвея. Учтены отличия от Telegram: строковый идентификатор
  сообщения, адресация получателя `chat_id`/`user_id` (поддерживается префикс
  `user:<id>`), категории ошибок по документированным кодам.
- **Реализации контрактов: память и платформа** (`integrations`). Файловый
  провайдер памяти (`memory.provider: file`): постоянные факты и дайджесты
  ходов в профиле, релевантная подгрузка в контекст по совпадению слов
  (регистр не учитывается, кириллица поддерживается), инструменты
  `memory_save` / `memory_search` / `memory_forget`, ограничение объёма с
  атомарным уплотнением, устойчивость к повреждённому хранилищу. Фабрика
  провайдеров закрывает разрыв, из-за которого `memory.provider` из
  конфигурации ни на что не влиял; неизвестное имя даёт предупреждение и
  оставляет встроенную память. Адаптер Telegram (`gateway/telegram.py`)
  реализует контракт `PlatformAdapter` поверх HTTP Bot API без новых
  зависимостей: подключение с проверкой токена, отправка с разбиением по
  лимиту платформы, индикатор набора, информация о чате, отправка файлов,
  длинный опрос и нормализация входящих в событие гейтвея; ошибки платформы
  отображаются в категории контракта. Подкоманда `prokop memory
  list|search|forget` — локальная.
- **Слой политик безопасности** (`security`): правила для команд и путей в
  секции `security` профиля, единая точка решения `allow`/`ask`/`deny` с
  фиксированным приоритетом (жёсткий блок-лист не переопределяется
  настройками), журнал решений в JSONL и подкоманда
  `prokop security show|check|audit`. Диспетчер инструментов переведён на
  политику: запрещающий список берётся из конфигурации, разрешающий снимает
  подтверждение, каждое решение пишется в аудит. Операции со снимками
  проверяют политику путей. Это **слой политик, а не песочница**: изоляции
  процессов и файловой системы нет, и это явно указано в выводе `security show`
  и в документации.
- **Снимки состояния и откат** (`checkpoints`): `prokop checkpoints
  list|create|restore|prune` и инструмент агента `checkpoint` (набор
  `checkpoints`). Снимок сохраняет содержимое файлов и манифест; откат
  безопасен по умолчанию — лишние файлы не удаляются без явного флага, а
  перед восстановлением автоматически создаётся страховочный снимок, поэтому
  откат обратим. Служебные каталоги игнорируются, потолки по размеру файла и
  числу снимков настраиваются секцией `checkpoints` профиля. Реализовано на
  стандартной библиотеке, одинаково на Windows/macOS/Linux.
- **Терминальный интерфейс** (`tui`): `prokop tui` — редактирование ввода,
  история, статусная строка (провайдер, модель, сессия, число ходов),
  потоковый вывод ответа и слэш-команды `/help`, `/status`, `/model`,
  `/provider`, `/new`, `/sessions`, `/clear`, `/quit`. Ход сохраняется в
  хранилище сессий профиля (источник `tui`). Зависимость `prompt_toolkit` —
  опциональная (extra `tui`): без неё команда подсказывает установку и
  предлагает `prokop chat`; без терминала — отказ с кодом `1`. Чистая логика
  (состояние, разбор команд) вынесена в `tui/state.py` и тестируется без TTY.
- **MCP-клиент** (`mcp`): ядро умеет подключать внешние MCP-серверы по stdio
  (JSON-RPC 2.0 на стандартной библиотеке, без MCP SDK) — рукопожатие,
  `tools/list`, `tools/call`, таймауты с завершением процесса. Инструменты
  серверов регистрируются в общем реестре под именами
  `mcp__<сервер>__<инструмент>` и вызываются тем же диспетчером, что и
  встроенные. Серверы описываются секцией `mcp.servers` профиля и по
  умолчанию выключены; недоступный сервер пропускается, не ломая остальные.
  Наблюдение и ручная проверка — подкоманда `prokop mcp list|tools|call`.
- **Командная строка** (`cli`): точка входа `prokop` после установки пакета —
  `turn`, `chat`, `sessions`, `skills`, `providers`, `config`, `doctor`,
  `cron`, `mcp`. Локальные команды работают без ключа модели и без сети; флаг
  `--json` даёт машиночитаемый вывод; коды возврата фиксированы (`0`/`1`/`2`);
  stdio приводится к UTF-8 на всех платформах. Логика не дублируется —
  команды вызывают существующие модули ядра.
- **GUI-автоматизация** (`computer`): инструмент `computer_use` — захват
  экрана/окон (som/vision/ax), клики и ввод по индексам элементов или
  координатам, скролл/драг, клавиши, `set_value`, окна и фокус; набор
  инструментов `gui`; бэкенды cua-driver и локальный Windows (mss +
  pyautogui + pywinauto); мультимодальная доставка скриншотов; скил
  `gui-automation`. Инструмент виден, только когда бэкенд доступен.
- `docs/PLATFORM_NOTES.md` — инварианты и точки, где платформа различается.
- Тесты `tests/test_paths.py` — единый резолвер путей, отсутствие
  платформенных следов и личных абсолютных путей в ядре.
- Тесты `tests/test_cua_backend.py` — покрытие бэкенда `cua-driver`
  (демон-заглушка): захват, действия, ошибки, таймаут, жизненный цикл.
- **Recall 2.0: индекс памяти и гибридный отбор (W2)** (`memory`, `cli`, `tests`).
  Рядом с `memory/memory.jsonl` ведётся индекс `memory/memory.db` (SQLite FTS5:
  обычный токенизатор + триграммы, `rowid` == `memory_records.id`) с
  идемпотентной миграцией JSONL, watermark `(размер, mtime_ns)` в `memory_meta` и
  прозрачным откатом на файл при сбое SQLite. Поиск кандидатов — широкий OR по
  термам (естественная фраза больше не даёт пустой результат), отбор —
  гибридный: FTS-находка + пересечение основ слов (русская морфология) +
  надбавка за факт + свежесть, порог 0.35 и бюджет блока 2000 символов с
  усечением по границе строки. Дедупликация фактов по ключу и дайджестов по
  тексту (`superseded_by`), TTL дайджестов по умолчанию выключен. Полное
  забывание (`resolver.forget`) чистит JSONL, индекс памяти и
  `messages_fts`/`messages_fts_tri` в `state.db`, оставляя одноразовую `.bak`;
  в CLI — `prokop memory forget --all` и JSON-отчёт с числами по хранилищам.
  Замеры: recall@5 на 20 парах словоформ — 20/20, p95 предзагрузки на 500
  фактах — ~17 мс (порог 200 мс локально, `PROKOP_PERF_P95_MS=500` в CI).
  Подробности — `docs/MEMORY_RECALL_W2.md`.
- **База состояния профиля — `state.db`** (`paths`, `store`, `cli`). Прежнее имя
  `sessions.db` мигрируется копией при первом открытии (источник сохраняется,
  повторный вызов — no-op), схема помечается `PRAGMA user_version = 1`;
  `prokop doctor` показывает путь `state.db`, версию схемы и предупреждает, если
  `sessions.db` остался рядом, а также показывает `memory.db` (размер, число
  записей, `schema_version`, режим `index`/`legacy`).

### Исправлено

- **Learning Loop (W3), фикс по ревью G4.** Куратор больше не «оживляет» архив:
  обнаружение навыков игнорирует скрытые каталоги (`.archive/`), поэтому повторный
  `skills curate --apply` не находит перемещённый навык и не падает, а
  `skills list` и индекс его не показывают. Существующий архив никогда не удаляется
  (`rmtree` убран: при совпадении имени новый перенос сохраняется под суффиксом
  `<name>.<ts>`, прежний архив остаётся). `skill_manage create/edit` проставляет
  `metadata.prokop.origin: agent` — без этого признака куратор навсегда считал бы
  агентский навык чужим. Публикация кандидата идёт через скрытый staging и
  атомарное перемещение с откатом: сбой метрик/индекса не оставляет «занятое» имя
  без индекса. Финализация хода ограничивает хук learning loop бюджетом 20 мс
  (`asyncio.wait_for`): медленный хук не тормозит ход и не ломает его. Провальный
  ход не собирает кандидата и не тратит суточный лимит, а `turn --json` при
  `learning.enabled: false` показывает настроенный `max_candidates_per_day`.

- **Счётчики и куратор навыков** (`skills`): `use_count`/`patch_count`/`last_used`
  раньше не велись, поэтому куратор смотрел только на mtime и не различал
  используемый и забытый навык. Теперь устаревание решается по метрикам (`> 30 дней`
  с последнего использования И `use_count < 1` И `patch_count == 0`), mtime — fallback
  только для навыков с записью без использования, а legacy-навык без записи в
  метриках не архивируется вовсе (0 архивов у старых профилей). `pinned`, `builtin`
  и `hub` не трогаются. `prokop skills curate` работает в dry-run по умолчанию и
  переносит в `.archive/` только с `--apply`; публикация кандидата заводит настоящие
  метрики навыка (`skills/metrics.py`), а не отдельный файл learning loop.
- **Recall 2.0 (W2), фикс по ревью G4.** Кандидаты памяти ищутся по основам слов с
  префиксным поиском (`"поставк"*`), поэтому словоформа запроса находит запись,
  даже если слово записи длиннее («поставка» → «поставки»): end-to-end recall@5
  через индекс по 20 парам — 20/20 (на точных токенах было 10/20). Индекс пишет
  нормализованный текст (`ё` → `е`), признак `fts_hit` теперь действительно
  выставляется кандидатам (слагаемое оценки больше не мёртвое), совпадения
  обычного и триграммного индексов объединяются без потери триграммной части.
  `forget` сравнивает дайджесты по основе, а не подстрокой («ок» не удаляет
  «потолок», «дом» — «домашний»), различает `ё`/`е` и ищет в индексах сообщений
  оба написания (`forget("елка")` чистит «ёлку», и наоборот), использует
  фактические пути провайдера (нестандартное имя файла памяти), обновляет
  watermark индекса и сохраняет нечитаемые строки JSONL в `.bak`; `forget --all`
  удаляет и `.bak` (полное стирание). Версия схемы индекса поднята до 2 (текст в
  FTS нормализован), при открытии старого индекса FTS пересобирается
  принудительно. Миграция `sessions.db → state.db` стала атомарной
  (`*.tmp` + `os.replace`), пустой или битый `state.db` считается отсутствующим.
  `doctor` читает индекс только на чтение, а служебный `id` индекса больше не
  попадает в `--json` памяти.
- **Репортер трекера: двойной префикс приоритета** (`orchestrator/reporter.py`). `_build_line`
  подставлял `P` к уже готовому `P1` и давал `PP1`; `_TRACKER_LINE_RE` такие строки не находил,
  поэтому `update_task_line` молча возвращал `False` — задачи навсегда оставались «в работе».
  Теперь приоритет нормализуется (`P1` / `p1` / `1` → `1`), а шаблон принимает исторические
  `PP1` и переписывает их в `P1`. Добавлен `src/tests/test_reporter.py` (8 кейсов: формат строки,
  обновление статуса, сохранение описания, легаси-строки, приоритет без префикса, `next_task_id`,
  `resolve_tracker` с `PROKOP_TRACKER` и с проектной `.prokop/`).
- **Кодировка вывода команд.** Терминальный бэкенд декодирует stdout/stderr
  дочернего процесса как UTF-8 с заменой (было — в кодировке локали, из-за
  чего на Windows вывод процессов, пишущих UTF-8, приходил искажённым) и
  задаёт ребёнку `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`. Явные значения
  из аргумента `env` и снимка сессии сохраняют приоритет. Результат команды
  больше не зависит от локали машины.
- **Универсальность путей.** Два конкурирующих резолвера домашнего каталога
  сведены в один: `prokop.paths` строится на `prokop.home` (`PROKOP_HOME`
  или `~/.prokop/<профиль>`). Убраны ветвление по платформе и старый бренд
  `AgentCore` (`%LOCALAPPDATA%\AgentCore`,
  `~/Library/Application Support/AgentCore`) — раскладка каталогов одинакова
  на Windows, macOS и Linux.
- **Личные пути вычищены.** `orchestrator/reporter.py` больше не хранит
  жёстко прописанный путь к трекеру на машине разработчика: глобальный
  трекер — `PROKOP_TRACKER` или `~/.prokop/tasks.md`. MCP-мост не привязан к
  каталогу конкретной машины (ищет пакет через `PROKOP_SRC` / установку /
  относительный путь), берёт домашний каталог из ядра и версию из
  `prokop.__version__`.
- **Кроссплатформенные точки.** `orchestrator/spawn.py`: поиск opencode по
  npm-каталогам текущей ОС, `start_new_session` на POSIX. Завершение дерева
  процессов — `taskkill` на Windows, `killpg` с откатом `SIGKILL → SIGTERM`
  на POSIX (`collect.py`, `backends/local.py`).
- Дублирование логгера устранено: `logging_setup` — реэкспорт `prokop.log`.

### Изменено

- **Дублирование MCP-протокола устранено.** Бэкенд `cua-driver`
  (`computer/cua.py`) переведён на общий MCP-клиент: управление процессом,
  блокировка, построчное чтение, разбор ошибок и таймауты живут в одном месте
  (`prokop/mcp/client.py`). У `CuaBackend` осталась только предметная логика;
  поведение сохранено — рукопожатие не выполняется (демон принимает
  `tools/call` напрямую), добавлен таймаут ожидания ответа (120 с).
- CI гоняет тесты на ubuntu / windows / macos (Python 3.11–3.13) плюс job
  `hygiene` (запрет личных абсолютных путей).
- `Dockerfile` собирается из рабочего дерева (`COPY src`), а не клонирует
  внешний репозиторий.
- Extra `gui` помечен по платформам: `pyautogui`/`pywinauto` — только
  Windows.
- `SOUL.md` платформенно-нейтрален: механика PowerShell вынесена в
  `docs/PLATFORM_NOTES.md`.
- `agent_e2e.py` → `e2e_live.py` (устранён след старого имени `agent_core`).
- README: актуальное число тестов.

## [0.1.1] — 2026-12-12

Домен доступа (`quota` + `promo`) вынесен из ядра в пакет `prokop_access`;
в ядре остался домен-нейтральный шов. Это **ломающий** релиз по публичному
API, выпущенный как patch намеренно: восстанавливается документированный
`Gateway(run_turn)`, а не добавляется новая функциональность (см.
`openspec/changes/prokop-access-port`).

### Добавлено
- **Шов ограничений хода** (`gateway/hooks.py`): `TurnContext`,
  `TurnVerdict`, протокол `TurnHooks`; `Gateway(hooks=…, budget_factory=…)`.
  `before_turn → None` — ход разрешён; исключение — ход не выполняется.
- **`run_command` в наборе `coding`** (`tools/command.py`): argv без оболочки,
  отказ на shell-метасимволах, `cwd` внутри рабочего корня, таймаут до 600 с,
  усечение вывода; политика и аудит с маской секретов. В `core` его нет.
- **Пакет `prokop_access`**: квоты, промокоды, планы, `AccessHooks` и
  fail-closed `build_gateway`.
- **`LocalBackend.run_argv`** — исполнение без оболочки.
- **Провайдеры тарифов и бюджета в CLI** (`Context.pricing_provider`,
  `budget_provider`).

### Изменено
- **Дефолт `Gateway`**: гейтвей поднимается и отвечает без квот
  (`require_quota` удалён); строгий режим — `prokop_access.build_gateway`.
- **`HandleResult.quota_error` → `turn_note`**; заметка `after_turn`
  добавляется к ответу.
- **`Budgets`** — generic cost-accounting: единицы задаёт вызывающий,
  «₽» из докстрок убран.
- **`toolsets`**: `run_command` в `coding`; псевдоним `all`/`*` тянет `coding`.

### Удалено
- **Домен из ядра**: `prokop.quota`, `prokop.promo` → `prokop_access.*`.
- **Квотные параметры `Gateway`**: `require_quota`, `policy`, `pricing`,
  `plan_resolver`, `quota_cost_estimate`, `quota_heartbeat_seconds`, `audit`;
  `QuotaRequiredError`, `QUOTA_HEARTBEAT_SECONDS`, квотные методы
  `SessionGuard`, поле `quota_error` — **ломающее изменение**, см. выше.
- **Планы из ядра**: набор `pro`, `toolsets_for_plan`, `allows_heavy`,
  `PRO_CLASS_PLANS`, `PLAN_TOOLSETS` → `prokop_access.plans`.

### Исправлено
- **fail-open `reserve`**: повтор по закрытому (`release`/`reap`) резерву —
  отказ; чужой `user_key` — отказ.
- **TOCTOU `campaign_status`**: активации под `RLock` + повторная проверка
  бюджета кампании в `BEGIN IMMEDIATE`.
- **`run_command`**: argv/`cwd`/метасимволы, деструктив → `DENY`/`ASK`
  (не `ALLOW`), маска секретов в аудите.
- **`hooks`**: `request_id`/состояние не попадают в текст отказа; сбой
  `pricing.cost` возвращает резерв.
- **Спеки**: `openspec validate --all --strict` — 0 ошибок (было 18/20).

## [0.1.0] — 2026-08-25

Первый публичный релиз: ядро универсального агента prokop, реализованное
по поведенческой спецификации.

### Добавлено
- **Цикл агента** (`loop`): пролог → «модель → инструменты → модель» → финализация;
  прерывание / steer / redirect, стриминг, байт-стабильный системный промпт,
  бюджеты итераций и настенных часов, ретраи с классификацией ошибок, аренда сессии.
- **Инструменты** (`tools`): декларативный реестр, наборы с композицией,
  коэрция аргументов по схеме, разрешения и жёсткий блок-лист, прогрессивное раскрытие.
- **Навыки** (`skills`): структура навыка, доступ (список/просмотр/управление),
  создание и патч, куратор жизненного цикла (архив без удаления).
- **Память** (`memory`): контракт провайдеров, менеджер (встроенный первый,
  максимум один внешний), впрыск контекста в пользовательское сообщение.
- **Хранилище сессий** (`store`): SQLite + FTS5 (стандартный и триграммный индексы),
  поиск по сессиям с якорным окном и «букендами», экспорт/импорт.
- **Провайдеры моделей** (`providers`): декларативные профили, реестр с приоритетами,
  провайдер-агностичное переключение модели.
- **Планировщик** (`cron`): разбор расписаний, тикер, исполнение «без агента»,
  доставка, переживание перезапуска.
- **Субагенты** (`subagents`): делегирование, изоляция ребёнка, роли лист/оркестратор,
  бюджеты, асинхронный возврат сводки.
- **Терминальные бэкенды** (`backends`): контракт, снимок окружения, локальный бэкенд,
  обрезка вывода «голова+хвост» со свалкой.
- **Гейтвей** (`gateway`): ключ сессии, нормализованное событие, контракт адаптера,
  авторизация отправителя, защита от параллельных ходов, кэш агентов, подготовка ответа.
- **Интеграция с opencode** через MCP-сервер `prokop`: `prokop_agent_turn`,
  `prokop_agent_schedule_job`, `prokop_agent_list_jobs`, `prokop_agent_run_ticker`,
  `prokop_agent_run_command`; агент `prokop` в переключателе агентов.
- **CI**: прогон тестов на Python 3.11 / 3.12 / 3.13.

### Примечание
- Код реализован по поведенческой спецификации (см. `openspec/`).
- 173 теста на момент релиза.
