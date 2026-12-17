# Tasks — prokop-ocr (0.21.0)

- [x] T1. **Конфиг и движок (M).** `src/prokop/ocr/config.py`: `OcrConfig`
  (frozen) + строгий `ocr_config_from_dict` (`ConfigError` на не-словарь,
  неизвестный ключ/`api_key`, неверные типы/диапазоны; дефолт
  `enabled=false`, `fallback_vision=true`, `purpose=text_recognition`).
  `src/prokop/ocr/engine.py`: `OcrResult`, `strip_layout_tokens`,
  `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart `file` +
  `purpose`, `Authorization: Bearer`, разбор ведущих `\n`, `pages[].text`,
  `page_count`, `truncated` по `max_chars`, error-in-200, ретраи только
  транзиентных 429/500/503/504/сеть/таймаут и транзиентных сообщений,
  400/402/408/413 и `did not finish` — без ретраев, лимиты
  `max_file_bytes`/`max_chars`, логи без ключа/байтов/текста,
  `CancelledError` пробрасывается, `aclose` только своего клиента,
  инжектируемый `sleep`). `src/prokop/ocr/__init__.py`. `src/prokop/config.py`:
  поле `ocr` + сохранение секции в `Config.from_dict` (не-словарь →
  `ConfigError`).

- [x] T2. **MediaIngest и проводка гейтвея (M).** `src/prokop/gateway/vision.py`:
  `OCR_TEXT_PREFIX`, опциональные `ocr`/`ocr_config` в `MediaIngest`
  (совместимость с 0.20.0); для PHOTO: fetch → OCR (таймаут `timeout_s + 5`)
  → текст ≥ `min_text_chars` → `[Текст на изображении: ...]` без describer;
  иначе/ошибка/пусто → `fallback_vision` + describer → `[Изображение: ...]`,
  иначе заглушка; подсказка «таблиц/table/разметк/структур» →
  `rich_layout_recognition`; `ocr=None` — поведение 0.20.0 байт-в-байт.
  `src/prokop/cli/commands.py`: `_build_ocr_engine`, строгий разбор `ocr` в
  `_build_gateway_runtime`, передача движка в `MediaIngest`, закрытие
  describer и OCR-движка best-effort в `gateway_run`.

- [x] T3. **CLI и инструмент (M).** `src/prokop/cli/main.py` и
  `src/prokop/cli/commands.py`: `prokop ocr <file> [--layout] [--purpose ...]
  [--max-chars N] [--json]` (проверки `ocr.enabled`, ключа, файла, лимита,
  content-type по расширению; JSON-контракт и код 1 при сбое).
  `src/prokop/tools/ocr_tool.py`: инструмент `ocr_recognize(path, purpose?,
  max_chars?)` (путь внутри `workspace_root()`, denylist секретов, лимит,
  JSON ошибок без исключений, конфиг профиля без глобального состояния).
  `src/prokop/tools/toolsets.py`: тулсет `ocr` (`includes: [core]`,
  `tools: [ocr_recognize]`, НЕ в `DEFAULT_ENABLED`), регистратор
  `prokop.tools.ocr_tool`.

- [x] T4. **Тесты (M).** `src/tests/test_ocr_config.py`,
  `src/tests/test_ocr_engine.py` (MockTransport, ретраи/без ретраев, лимиты,
  логи, `aclose`, `sleep`), `src/tests/test_ocr_cli.py`,
  `src/tests/test_ocr_tool.py`, дополнения `src/tests/test_gateway_vision.py`
  (OCR/fallback/hint/MAX MockTransport) и `src/tests/test_gateway_wiring.py`
  (сборка runtime с OCR/без). Проверка: целевые тесты, полный прогон
  `python -m pytest tests -q`, `python -m compileall -q prokop`,
  `openspec validate --all --strict`.

- [x] T5. **Версия и доки 0.21.0 (M, следующая волна).**
  `src/prokop/__init__.py` и `src/pyproject.toml` → `0.21.0`; раздел
  `CHANGELOG.md` (`[0.21.0]`); описание секции `ocr`, команды `prokop ocr` и
  тулсета `ocr` в `docs/GUIDE.md`, `README.md`, `docs/PRODUCT_SPEC.md`,
  `docs/EVOLUTION.md`, `docs/ROADMAP.md`, `docs/PARITY.md`, `docs/FAQ.md`,
  `BACKLOG.md`; актуальные счётчики тестов.

- [x] T6. **Интегратор (M).** Лайв-проверка DeepSeek OCR API на LXC: включить
  `ocr.enabled: true` в `max-test/config.yaml`, перезапустить гейтвей,
  прогнать `prokop ocr` на фото монитора (webp) и фото-таблице, сравнить
  `text_recognition` vs `rich_layout_recognition`; мерж `feat/ocr`,
  архивирование change и тег `v0.21.0`.
