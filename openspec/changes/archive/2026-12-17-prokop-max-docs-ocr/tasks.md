# Tasks — prokop-max-docs-ocr (0.23.0)

- [x] T1. **MAX документы → OCR (M).** `src/prokop/gateway/vision.py`:
  `OCR_FILE_TEXT_PREFIX`, `DOCUMENT_FALLBACK_TEXT`, `DOCUMENT_FETCH_FAILED_TEXT`,
  поддержка `DOCUMENT` в `MediaIngest` (скачивание с `kind="document"`,
  имя `file.<ext>`, проверка типа PDF/DOC/DOCX/PPT/PPTX/изображения, OCR →
  `[Текст из файла: …]` с подписью, describer не вызывается, заглушки для
  выключенного OCR/неподдерживаемого формата/сбоя/загрузки).
  `src/prokop/gateway/runtime.py`: вызов `media_ingest` для `PHOTO` и
  `DOCUMENT`, запасной `DOCUMENT_FALLBACK_TEXT`. `src/prokop/gateway/max.py`:
  `_ATTACHMENT_EXTENSIONS` для PDF/DOC/DOCX/PPT/PPTX/изображений.
- [x] T2. **OCR-улучшения (M).** `gateway/vision.py`: `\btable\b` в
  `_OCR_LAYOUT_HINT_RE`; `_recognize` повторяет `text_recognition` один раз
  после пустого/короткого `rich_layout_recognition`. `ocr/engine.py`:
  `truncate_pages`, усечение `pages` в `_parse_body`.
  `tools/ocr_tool.py`: усечение `pages` усечённого результата.
  `cli/commands.py`: `--max-chars` 200..200000.
- [x] T3. **Встроенный провайдер `gigachat` (S).** `providers/builtin.py`:
  профиль `gigachat` (алиасы `gigachat-proxy`/`giga`, `base_url`,
  `GIGACHAT_PROXY_KEY`, `supports_vision`, `supports_health_check`).
- [x] T4. **Хардненинг 0.22.0 (S).** `calendar/caldav.py`: origin-check
  абсолютных href (`_origin`/`_same_origin`/`_resolve_url`, проверка в
  `calendars()`). `mail/imap.py`: запрет `\` в `validate_folder_name`,
  `_search_value`, `validate_search_tokens`.
- [x] T5. **Тесты, версия, доки (M).** `test_gateway_max_documents.py`,
  `test_provider_gigachat.py`, дополнения `test_gateway_vision.py`,
  `test_ocr_engine.py`, `test_ocr_cli.py`, `test_ocr_tool.py`,
  `test_calendar_caldav.py`, `test_mail_imap.py`. Версия `0.23.0`,
  `CHANGELOG.md`, README, GUIDE, FAQ, PARITY, PRODUCT_SPEC, EVOLUTION,
  ROADMAP, BACKLOG. Полный прогон, `compileall`, `openspec validate --all
  --strict`.
- [x] T6. **Интегратор (M).** Ревью G4 (accept после закрытия блокеров
  origin-check home и USER_AGENT), мерж `feat/max-docs-ocr` в `main`
  (`4f4d73a`..`992a304`), архивирование change, `bench gate --publish`, тег
  `v0.23.0`, пуш в GitVerse/GitHub, синхронизация `D:\HARNESS\prokop`; на LXC
  обновить код, удалить ручной entry-point плагин `gigachat` и проверить, что
  builtin профиль работает.
