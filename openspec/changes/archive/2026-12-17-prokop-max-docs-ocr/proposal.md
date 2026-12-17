# Change: prokop-max-docs-ocr

## Why

В 0.20.0 гейтвей научился принимать входящие фото MAX, в 0.21.0 появился
OCR через DeepSeek OCR API, но документы MAX (`MessageType.DOCUMENT`, вложение
`file`) по-прежнему не обрабатываются: `MediaIngest` смотрит только на
`PHOTO`, а рантайм не вызывает ingest для документа. В результате договор,
счёт или PDF из чата теряют текст (либо ход получает пустой prompt).
Одновременно остались не-блокеры ревью 0.21.0/0.22.0: `table` в подсказке
ловит `portable`/`stable`, `rich_layout_recognition` при пустом результате не
повторяется в текстовом режиме, `pages` не усекаются по `max_chars`, CLI
`--max-chars` не ограничен сверху; CalDAV доверяет абсолютным `href` чужого
origin; IMAP пропускает обратный слэш в значениях поиска и имени папки.
Наконец, провайдер `gigachat` на LXC держится на ручном entry-point плагине,
хотя профиль декларативен и может быть встроен в ядро.

## What Changes

- **MAX документы → OCR (`gateway/vision.py`, `gateway/runtime.py`,
  `gateway/max.py`).** `MediaIngest` обрабатывает `DOCUMENT`: скачивает
  первое вложение через `adapter.fetch_attachment` (лимит 20 MiB, хосты
  MAX/CDN, имя из вложения/URL или `file.<ext>` по `content-type`), проверяет
  тип (PDF/DOC/DOCX/PPT/PPTX + JPEG/PNG/GIF/WebP/BMP/TIFF) и отправляет в
  OCR; при тексте ≥ `min_text_chars` — блок `[Текст из файла: <текст>]`
  (подпись сохраняется, vision-describer для документа не вызывается).
  Заглушки для выключенного OCR, неподдерживаемого формата, пустого/короткого
  текста/сбоя OCR и сбоя скачивания. `GatewayRuntime` вызывает
  `media_ingest` для `PHOTO` и `DOCUMENT`, запасной текст документа —
  `[Пользователь прислал файл]`; при `media_ingest=None` поведение прежнее.
  `MaxAdapter._attachment_filename` расширен для PDF/DOC/DOCX/PPT/PPTX и
  изображений.
- **OCR-улучшения (`gateway/vision.py`, `ocr/engine.py`, `cli/commands.py`,
  `tools/ocr_tool.py`).** Подсказка разметки: `\btable\b` по границе слова
  (`portable`/`stable`/`suitable` не переключают режим; «таблиц», «разметк»,
  «структур» работают как раньше). Если `rich_layout_recognition` дал
  пустой/короткий текст — один повтор `text_recognition`; при коротком
  повторе — прежний fallback (vision для фото, заглушка для документа). При
  усечении по `max_chars` движок режет и `pages` (`truncate_pages`), инструмент
  применяет то же ограничение к `pages` усечённого результата. CLI
  `prokop ocr --max-chars` — 200..200000 (`MAX_CHARS_MIN`/`MAX_CHARS_MAX`).
- **Встроенный провайдер `gigachat` (`providers/builtin.py`).** Профиль
  `gigachat` (алиасы `gigachat-proxy`, `giga`): `chat_completions`,
  `base_url: http://127.0.0.1:8787/v1`, `models_url`,
  `hostname: 127.0.0.1`, `env_vars: [GIGACHAT_PROXY_KEY]`,
  `supports_health_check`, `supports_vision`, `default_max_tokens: 4096`.
- **Хардненинг 0.22.0 (`calendar/caldav.py`, `mail/imap.py`).** CalDAV
  проверяет origin абсолютных `http(s)://` href из ответов сервера
  (scheme/host/port совпадает с `calendar.base_url`); чужой origin →
  `CalendarRuntimeError("CalDAV вернул URL чужого origin")` до создания
  клиента и отправки `Authorization`; `calendars()` отклоняет ответ с чужим
  абсолютным href. IMAP запрещает `\` в значениях поиска, имени папки и
  сырых токенах (`MailUsageError` до обращения к серверу).
- **OpenSpec change `prokop-max-docs-ocr`.** Capabilities `gateway`, `ocr`,
  `cli`, `providers`, `calendar`, `mail` — только `## ADDED Requirements`.

## Capabilities

### New Capabilities

- (нет новых capability; расширяются существующие)

### Modified Capabilities

- `gateway`: `DOCUMENT` в `MediaIngest`, заглушки и блок `[Текст из файла: …]`,
  вызов ingest для `PHOTO`/`DOCUMENT`, расширение `_attachment_filename`,
  граница слова `table` и повтор `rich_layout_recognition` → `text_recognition`.
- `ocr`: усечение `pages` по `max_chars` в движке и инструменте.
- `cli`: границы CLI `prokop ocr --max-chars` 200..200000.
- `providers`: встроенный профиль `gigachat` (алиасы, `base_url`,
  `GIGACHAT_PROXY_KEY`, `supports_vision`).
- `calendar`: origin-check абсолютных href и отклонение чужих href в
  `calendars()`.
- `mail`: запрет обратного слэша в поиске, папках и сырых токенах.

## Impact

- Код: `src/prokop/gateway/vision.py`, `src/prokop/gateway/runtime.py`,
  `src/prokop/gateway/max.py`, `src/prokop/ocr/engine.py`,
  `src/prokop/ocr/__init__.py`, `src/prokop/cli/commands.py`,
  `src/prokop/tools/ocr_tool.py`, `src/prokop/providers/builtin.py`,
  `src/prokop/calendar/caldav.py`, `src/prokop/mail/imap.py`.
- Тесты: новый `test_gateway_max_documents.py`, новый
  `test_provider_gigachat.py`, дополнения `test_gateway_vision.py`,
  `test_ocr_engine.py`, `test_ocr_cli.py`, `test_ocr_tool.py`,
  `test_calendar_caldav.py`, `test_mail_imap.py`.
- Зависимости не добавляются. При `ocr.enabled: false` документ получает
  непустую заглушку без скачивания; поведение `PHOTO` при `ocr=None`
  сохраняется байт-в-байт.

## Non-Goals

- Видео/аудио MAX и голос MAX (`unsupported`), несколько вложений (только
  первое), кэш/дедупликация OCR, локальный OCR-движок.
- Новые CLI-команды почты/календаря, OAuth/XOAUTH2 для IMAP, IDLE/push,
  развёртывание RRULE-серий.
- Автоматический запуск `gigachat-proxy` из ядра.
