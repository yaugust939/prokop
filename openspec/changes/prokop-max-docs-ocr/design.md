# Design: prokop-max-docs-ocr

## Context

`MediaIngest` (`gateway/vision.py`) с 0.20.0 умеет фото MAX, с 0.21.0 —
OCR для `PHOTO`. MAX присылает документы вложением `{"type": "file",
"payload": {"url", "token", "filename?"}}`; `MaxAdapter._content` уже
превращает их в `MessageType.DOCUMENT` со ссылкой `payload.url`, а
`fetch_attachment` скачивает только с хостов MAX/CDN (≤ 20 MiB). Рантайм
`GatewayRuntime._process` вызывает `media_ingest` только для `PHOTO`.
DeepSeek OCR API принимает PDF/DOC/DOCX/PPT/PPTX и изображения, поэтому
документы можно обрабатывать тем же движком без новых зависимостей.

## Goals / Non-Goals

**Goals**

1. Входящий `DOCUMENT` MAX проходит скачивание → проверку типа → OCR →
   `[Текст из файла: …]` с сохранением подписи и без vision-describer.
2. Любой отказ (OCR выключен, неподдерживаемый формат, пустой/короткий текст,
   сбой OCR, сбой скачивания, сбой ingest) даёт непустую заглушку — ход не
   падает на пустом prompt.
3. Улучшения OCR: точная подсказка `\btable\b`, повтор
   `rich_layout_recognition` → `text_recognition`, усечение `pages`,
   границы `--max-chars` 200..200000.
4. Встроенный профиль `gigachat` в `providers/builtin.py`.
5. Хардненинг: origin-check абсолютных href в CalDAV, запрет `\` в IMAP.
6. Тесты без сети, OpenSpec change, версия/доки/CHANGELOG.

**Non-Goals**

- Видео/аудио MAX, голос MAX, несколько вложений, кэш OCR.
- Новые CLI-команды почты/календаря, OAuth для IMAP, IDLE/push.
- Автозапуск `gigachat-proxy` из ядра; новые зависимости.

## Decisions

### D1. `MediaIngest` обрабатывает `PHOTO` и `DOCUMENT` раздельно

`ingest` определяет `kind = message_type.value` (`PHOTO` или `DOCUMENT`).
Для `DOCUMENT` — отдельный путь `_ingest_document`:

1. `self.ocr is None` → заглушка
   `[Пользователь прислал файл «файл»; распознавание документов не настроено]`
   без скачивания (сеть не трогаем).
2. `_download(adapter, attachment, kind="document")` — `fetch_attachment`,
   при пустом `filename` имя `file.<ext>` по `content-type` (для фото —
   по-прежнему `photo.<ext>`); `content_type` по умолчанию пустой, чтобы
   движок угадал тип по имени файла (для фото — `image/jpeg` как раньше).
   Сбой → `[Пользователь прислал файл; загрузка не удалась]`.
3. `_document_ocr_supported(filename, content_type)` — белый список
   content-type (PDF/DOC/DOCX/PPT/PPTX и изображения) или расширений; иначе
   заглушка `[Пользователь прислал файл «<имя>»; формат не поддерживается для
   OCR]` без вызова OCR.
4. `_recognize(...)` с подсказкой = подпись; при тексте ≥
   `min_text_chars` → `caption + "\n\n" + "[Текст из файла: <текст>]"`;
   иначе заглушка `[Пользователь прислал файл «<имя>»; текст распознать не
   удалось]`. Describer для документов не вызывается (он описывает картинки).

`PHOTO`-путь не меняется (`ocr=None` — 0.20.0 байт-в-байт).

### D2. Рантайм: `media_ingest` для `PHOTO` и `DOCUMENT`

`GatewayRuntime._process`: условие расширено до
`event.message_type in (MessageType.PHOTO, MessageType.DOCUMENT)`; при пустом
тексте после ingest подставляется `PHOTO_FALLBACK_TEXT` для фото и
`DOCUMENT_FALLBACK_TEXT = "[Пользователь прислал файл]"` для документа.
Адресация (`gateway/addressing.py`) уже пропускает сообщения с вложениями в
ЛС и требует упоминание/ответ/политику в группах — не меняется.

### D3. Подсказка разметки и повтор `rich_layout_recognition`

`_OCR_LAYOUT_HINT_RE = re.compile(r"таблиц|разметк|структур|\btable\b",
re.IGNORECASE)`. `_recognize` вызывает `_call_ocr` с вычисленным `purpose`;
если `purpose == "rich_layout_recognition"` и результат `None` или короче
`min_text_chars`, выполняется один повтор с `purpose="text_recognition"`
(тот же data/filename/content_type). Если повтор дал текст ≥ порога — он
используется; иначе вызывающий код идёт прежним fallback (vision для фото,
заглушка для документа). В лог — только факт повтора, без текста.

### D4. Усечение страниц и CLI

`ocr/engine.py`: `truncate_pages(pages, limit)` накапливает полные страницы,
пока склейка через `\n\n` укладывается в `limit`, следующую режет с `…`,
остальные отбрасывает. `_parse_body` при `len(text) > max_chars` режет `text`
(как раньше) и `pages` этим помощником (`truncated=True`). `tools/ocr_tool.py`
для усечённого результата, если склейка `pages` длиннее `max_chars`,
применяет `truncate_pages`. CLI: `--max-chars` проверяется на
`MAX_CHARS_MIN..MAX_CHARS_MAX` (200..200000) с `CliError` и кодом 1.

### D5. Встроенный профиль `gigachat`

`BUILTIN_PROFILES` получает `ProviderProfile(name="gigachat",
api_mode="chat_completions", aliases=["gigachat-proxy", "giga"],
env_vars=["GIGACHAT_PROXY_KEY"], base_url="http://127.0.0.1:8787/v1",
models_url="http://127.0.0.1:8787/v1/models", hostname="127.0.0.1",
supports_health_check=True, supports_vision=True, default_max_tokens=4096)`.
Пользовательский плагин с тем же именем по-прежнему перекрывает builtin
(`PRIORITY_USER`), ручной entry-point больше не нужен. Ключ — только из
env, локальный адрес не конфликтует с `ollama` (`localhost`).

### D6. Origin-check CalDAV и запрет `\` в IMAP

`CalDavClient._origin(url)` возвращает `(scheme, host, port)` (порт по
умолчанию 80/443); `_resolve_url` для абсолютных `http(s)://` сверяет origin
с `config.base_url` и при несовпадении или некорректном URL поднимает
`CalendarRuntimeError("CalDAV вернул URL чужого origin")` до создания
HTTP-клиента и получения OAuth-токена. `calendars()` проверяет `href` из
PROPFIND тем же правилом. Относительные href склеиваются с `base_url` как
раньше. В `mail/imap.py` символ `\` добавлен к запрещённым в
`validate_folder_name`, `_search_value` и `validate_search_tokens` (тот же
`MailUsageError` до обращения к серверу), т. к. IMAP quoted string трактует
`\` как экранирование и допускает инъекцию токенов.

## Risks / Trade-offs

- Повтор `rich_layout → text_recognition` — дополнительный платный вызов
  OCR; выполняется максимум один раз и только если первый результат пуст/короток.
- Документ скачивается до проверки типа (тип становится известен из
  метаданных ответа); лимит 20 MiB и проверка хостов — в `fetch_attachment`.
- Заглушки содержат имя файла из URL/вложения (не содержимое); имя не
  логируется как секрет, но может попасть в текст хода — это ожидаемо для
  пользователя, приславшего файл.
- Builtin-профиль `gigachat` не запускает прокси: без него запрос к
  `127.0.0.1:8787` завершится сетевой ошибкой (как и с плагином).

## Migration Plan

1. Выкатить 0.23.0: при `ocr.enabled: false` документ получает заглушку,
   фото ведут себя как в 0.22.0.
2. На LXC обновить код, удалить ручной entry-point плагин
   `/opt/gigachat-provider` и его dist-info — builtin-профиль заменит его;
   перезапустить гейтвей.
3. Откат: `git revert` ветки или предыдущий тег `v0.22.0`.

## Open Questions

- Нужно ли обрабатывать несколько вложений и DOC/PPT отдельным текстовым
  путём, если DeepSeek OCR API вернёт ошибку формата — по лайв-тестам.
- Нужен ли лимит числа страниц (`page_count`) до отправки файла в OCR.
