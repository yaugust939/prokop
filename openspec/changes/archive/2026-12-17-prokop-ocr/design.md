# Design: prokop-ocr

## Context

В 0.20.0 входящее фото гейтвея проходит `MediaIngest`: скачивается через
`adapter.fetch_attachment`, описывается `OpenAIVisionDescriber` по слоту
`auxiliary.vision` и превращается в блок `[Изображение: ...]`. Описание теряет
точный текст, таблицы и документы. DeepSeek OCR API (`POST {base_url}/tools/ocr`,
multipart `file` + `purpose`) возвращает текст по страницам и разметку
`rich_layout_recognition`; ключ `DEEPSEEK_API_KEY` уже есть на LXC. Нужен
opt-in контур, не ломающий 0.20.0.

## Goals / Non-Goals

**Goals**

1. Строгая секция `ocr` с дефолтом `enabled=false` (поведение 0.20.0
   байт-в-байт).
2. Чистый движок `DeepSeekOcrEngine` без зависимости от гейтвея: запрос,
   разбор, ретраи только транзиентных сбоев, лимиты, безопасные логи.
3. `MediaIngest` пробует OCR для PHOTO, при успехе не вызывает describer, при
   сбое/пустом тексте откатывается на `auxiliary.vision` (если
   `fallback_vision`).
4. CLI `prokop ocr` и opt-in инструмент `ocr_recognize` только внутри
   рабочей области.
5. Тесты без сети и OpenSpec change `prokop-ocr`.

**Non-Goals**

- Другие OCR-провайдеры и хранение ключа в конфиге.
- Изменение версии/доков (T5) и деплой на LXC (T6).
- Потоковая загрузка/чанкинг файлов: лимит `max_file_bytes` (по умолчанию
  100 MiB) проверяется до запроса.

## Decisions

### D1. Секция `ocr` — сырой словарь в `Config`, строгий разбор в `prokop.ocr.config`

`Config` получает `ocr: dict[str, Any] = field(default_factory=dict)` и
сохраняет `data.get("ocr")` (не-словарь → `ConfigError`), как `web`/`voice`/
`tasks`. Строгий `ocr_config_from_dict` живёт в `prokop.ocr.config`: не-словарь,
неизвестный ключ (включая `api_key`), неверные типы/диапазоны → `ConfigError`
с префиксом `ocr.<key>:`. Провайдер пока только `deepseek`; `api_key_env` —
имя переменной окружения, не ключ.

### D2. `DeepSeekOcrEngine` — httpx, multipart, ретраи только транзиентных

Запрос: `POST {base_url.rstrip('/')}/tools/ocr`, `Authorization: Bearer <key>`,
`files={"file": (safe_filename, data, content_type)}`,
`data={"purpose": purpose}`. Имя файла очищается от CR/LF/кавычек/путей,
content-type берётся из аргумента или по расширению. Ответ 200 разбирается
через `json.loads(response.text)` (допускает ведущие `\n`); наличие `error`
в теле 200 — ошибка: ретраится только транзиентное сообщение
(`temporarily unavailable`, `Internal Server Error`, `gateway_timeout_error`),
а `did not finish in time/within` и прочие — нет. HTTP 429/500/503/504,
сеть и таймаут — ретраи с backoff `1.0, 3.0` (инжектируемый `sleep`); 400/402/
408/413 и остальные — без ретраев. `CancelledError` пробрасывается. Логи: только
статус/тип/класс ошибки и безопасный `code/type/message` (ключ маскируется,
длина ограничена); байты, текст страниц и сырое тело не логируются.

### D3. `strip_layout_tokens`

Для `rich_layout_recognition` теги `<|ref|>X<|/ref|>` заменяются на `X`,
блоки `<|box|>…<|/box|>` и оставшиеся `<|...|>`-теги удаляются; обычные
угловые скобки и строки таблиц сохраняются, пробелы и лишние пустые строки
нормализуются. Применяется постранично и к итоговому тексту.

### D4. `MediaIngest` — OCR первым, vision как fallback

`MediaIngest(describer=None, *, timeout=30.0, ocr=None, ocr_config=None)`.
При `ocr=None` вызывается прежний путь 0.20.0 без изменений. При `ocr`:
`fetch_attachment` → `ocr.recognize(data, filename=..., content_type=...,
purpose=...)` с таймаутом `ocr_config.timeout_s + 5`; если текст ≥
`min_text_chars` → `[Текст на изображении: {text}]` (подпись сохраняется,
describer не вызывается). Иначе/сбой/пусто: при `fallback_vision` и describer —
прежний `[Изображение: ...]`, иначе `[Пользователь прислал изображение;
описание получить не удалось]`. Сбой скачивания — заглушка без вызова OCR и
describer. Режим по умолчанию — `ocr_config.purpose`; ключевые слова
«таблиц/table/разметк/структур» в подписи включают `rich_layout_recognition`.
`MediaIngest` общается с OCR через duck-typing (`Any`), без импорта гейтвея в
`prokop.ocr`.

### D5. Проводка в CLI и закрытие ресурсов

`_build_gateway_runtime` строго разбирает `ocr`; при `enabled` создаёт
`DeepSeekOcrEngine` (ключ из `ctx.env`/`os.environ` по `api_key_env`) и
передаёт `MediaIngest(describer, ocr=engine, ocr_config=cfg)`; при выключенном —
`MediaIngest(describer)` как в 0.20.0. `gateway_run` в `finally` закрывает и
describer, и OCR-движок best-effort (только собственные httpx-клиенты).

### D6. CLI `prokop ocr` и инструмент `ocr_recognize`

`prokop ocr <file> [--layout] [--purpose text_recognition|rich_layout_recognition]
[--max-chars N] [--json]` требует `ocr.enabled: true` и ключ в env; проверяет
существование/обычность файла и `max_file_bytes`; content-type по расширению.
Успех без `--json` печатает извлечённый текст; с `--json` — объект с `ok`,
`purpose`, `page_count`, `text`, `pages`, `truncated`; при `None` от движка —
`{"ok": false, "error": ...}` и код 1. Инструмент `ocr_recognize` живёт в
opt-in тулсете `ocr` (`includes: [core]`, не в `DEFAULT_ENABLED`), читает
конфигурацию профиля каждый вызов (как `document_create`, без глобального
состояния), ограничивает путь `workspace_root()`, denylist секретов и лимит
файла; любые ошибки → JSON `{"error": ...}`.

## Risks / Trade-offs

- Внешний API и платность: OCR выключен по умолчанию; лимиты размера и
  `max_chars` ограничивают расход; при сбое — откат на vision.
- Секреты/приватность: ключ только в env; логи без ключа, байтов и текста;
  инструмент не отправляет секретные имена и файлы вне рабочей области.
- Эвристика подписи для `rich_layout_recognition` может включить разметку на
  слове «структура»; это безопасно (текст остаётся после очистки тегов).

## Migration Plan

1. Выкатить 0.21.0 с `ocr.enabled: false` (поведение не меняется).
2. На LXC включить `ocr.enabled: true` с `DEEPSEEK_API_KEY`, перезапустить
   гейтвей, сравнить `text_recognition` и `rich_layout_recognition` на фото.
3. Откат: `ocr.enabled: false` (или `git revert` ветки).

## Open Questions

- Нужен ли выбор `purpose` по типу файла (PDF → разметка) вместо подсказки в
  подписи — решить по лайв-тестам.
- Нужны ли отдельные лимиты страниц (`page_count`) на стороне PROKOP.
