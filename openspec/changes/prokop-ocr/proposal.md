# Change: prokop-ocr

## Why

Агент получает фото и документы из мессенджеров, но текстовый ход видит только
описание вспомогательной `auxiliary.vision`: длинный текст, таблицы и
документы теряют точность. DeepSeek OCR API (`POST {base_url}/tools/ocr`)
распознаёт текст и разметку по страницам за отдельную плату ($0.225 / 1000
страниц), использует уже имеющийся ключ `DEEPSEEK_API_KEY` и принимает
WebP/JPEG/PNG/PDF/DOCX/PPTX. Нужен opt-in OCR-контур без изменения поведения
0.20.0 при выключенном OCR и с честным откатом на прежнее зрение.

## What Changes

- **Новый пакет `prokop.ocr`.** `OcrConfig` + строгий `ocr_config_from_dict`
  (секция `ocr`, `ConfigError` на неизвестный ключ/тип/диапазон, по умолчанию
  выключено); `DeepSeekOcrEngine` (`POST {base_url}/tools/ocr`, multipart
  `file` + `purpose`, `Authorization: Bearer`, разбор ведущих `\n`,
  `pages[].text`, `page_count`, `truncated` по `max_chars`, error-in-200,
  ретраи только транзиентных 429/500/503/504/сеть/таймаут, `strip_layout_tokens`
  для `rich_layout_recognition`, лимиты `max_file_bytes`/`max_chars`, логи без
  ключа/байтов/текста, `CancelledError` пробрасывается, `aclose` только своего
  клиента, инжектируемый `sleep`).
- **`Config` (`config.py`).** Поле `ocr: dict[str, Any]` и сохранение секции в
  `Config.from_dict` (пустая/отсутствующая → `{}`; не-словарь → `ConfigError`).
- **`MediaIngest` (`gateway/vision.py`).** Опциональные `ocr`/`ocr_config`
  (совместимость: `MediaIngest(describer)` работает как 0.20.0). Для PHOTO:
  скачать вложение → OCR (таймаут `timeout_s + 5`) → при тексте ≥
  `min_text_chars` блок `[Текст на изображении: ...]`, `describer` не
  вызывается; иначе/ошибка/пусто → при `fallback_vision` и describer прежний
  путь `[Изображение: ...]`, без него — заглушка. Подсказка «таблиц/table/
  разметк/структур» в подписи включает `rich_layout_recognition`.
- **CLI (`cli/main.py`, `cli/commands.py`).** Подкоманда
  `prokop ocr <file> [--layout] [--purpose ...] [--max-chars N] [--json]`;
  требует `ocr.enabled: true` и ключ из `api_key_env`; `--json` →
  `{"ok": true, "purpose", "page_count", "text", "pages", "truncated"}` либо
  `{"ok": false, "error"}` с кодом 1. `_build_gateway_runtime` при
  `ocr.enabled` создаёт `DeepSeekOcrEngine` и передаёт в `MediaIngest`;
  `gateway_run` закрывает движок best-effort в `finally`.
- **Инструмент (`tools/ocr_tool.py`, `tools/toolsets.py`).** Новый тулсет
  `ocr` (`includes: [core]`, `tools: [ocr_recognize]`, НЕ в `DEFAULT_ENABLED`)
  и инструмент `ocr_recognize(path, purpose?, max_chars?)`: путь только внутри
  `workspace_root()`, denylist секретов, лимит `max_file_bytes`,
  `ocr.enabled=false` → JSON error, любые ошибки → JSON `{"error": ...}`.
- **Тесты.** `tests/test_ocr_config.py`, `tests/test_ocr_engine.py`,
  `tests/test_ocr_cli.py`, `tests/test_ocr_tool.py`, дополнения
  `tests/test_gateway_vision.py` и `tests/test_gateway_wiring.py` (без сети).
- **OpenSpec change `prokop-ocr`.** Capabilities `ocr` (новая), `gateway`,
  `cli`, `tools` — только `## ADDED Requirements`.

## Capabilities

### New Capabilities

- `ocr`: конфигурация секции `ocr`, движок DeepSeek OCR API, ошибки/лимиты,
  приватность логов и `strip_layout_tokens`.

### Modified Capabilities

- `gateway`: OCR в `MediaIngest` для PHOTO и откат на `auxiliary.vision`.
- `cli`: команда `prokop ocr`.
- `tools`: тулсет `ocr` и инструмент `ocr_recognize`.

## Impact

- Код: `src/prokop/ocr/{__init__,config,engine}.py`, `src/prokop/config.py`,
  `src/prokop/gateway/vision.py`, `src/prokop/cli/{main,commands}.py`,
  `src/prokop/tools/{ocr_tool,toolsets}.py`.
- Тесты: новые `test_ocr_*.py` и дополнения к `test_gateway_vision.py`,
  `test_gateway_wiring.py`.
- Зависимости не добавляются (httpx и stdlib). Версия/доки/CHANGELOG —
  следующая волна (T5).
- При `ocr.enabled=false` поведение 0.20.0 сохраняется байт-в-байт.

## Non-Goals

- Поддержка других OCR-провайдеров (кроме `deepseek`).
- Хранение ключа API в конфиге (только имя переменной окружения).
- Замена `auxiliary.vision`: OCR дополняет его и откатывается на него.
- Изменение версии, README/CHANGELOG и деплой на LXC (T5/T6).
