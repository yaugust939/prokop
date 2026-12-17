# cli (delta)

Волна 0.21.0 добавляет команду `prokop ocr` для распознавания текста с
изображения или документа через DeepSeek OCR API.

## ADDED Requirements

### Requirement: Команда prokop ocr

CLI SHALL поддерживать команду
`prokop ocr <file> [--layout] [--purpose text_recognition|rich_layout_recognition] [--max-chars N] [--json]`.
Команда MUST требовать `ocr.enabled: true`, иначе завершаться кодом 1 с
сообщением `OCR выключен: ocr.enabled: false`. Битый разбор секции `ocr`
MUST давать ошибку конфигурации и код 1. Ключ OCR SHALL браться из
переменной окружения `ocr.api_key_env`; при отсутствии ключа команда MUST
завершаться кодом 1 с именем переменной. Файл MUST существовать, быть
обычным файлом и иметь размер не больше `ocr.max_file_bytes`; иначе — код 1.
`content_type` SHALL определяться по расширению файла (`.webp` →
`image/webp`, `.jpg`/`.jpeg` → `image/jpeg`, `.png` → `image/png`, `.pdf` →
`application/pdf`, `.docx` → OOXML Word, иначе `application/octet-stream`).
`--layout` MUST быть синонимом `--purpose rich_layout_recognition`;
`--purpose` MAY переопределять `ocr.purpose`; `--max-chars N` MUST
переопределять `ocr.max_chars` для вызова. При успехе команда SHALL
выводить извлечённый текст без `--json`; с `--json` — объект
`{"ok": true, "purpose": ..., "page_count": ..., "text": ..., "pages": [...], "truncated": bool}` и код 0. Если движок вернул `None` или сбой,
команда MUST завершаться кодом 1, а с `--json` выводить
`{"ok": false, "error": ...}`. Ключ API и содержимое файла MUST NOT
попадать в вывод ошибок.

#### Scenario: Успешное распознавание в текст

- **WHEN** OCR включён, ключ задан, файл существует и движок вернул текст «Привет»
- **THEN** команда печатает `Привет` и возвращает код 0; OCR получает `filename`, `content_type` по расширению и `purpose`

#### Scenario: JSON-вывод

- **WHEN** команда запущена с `--json` и OCR вернул две страницы
- **THEN** stdout содержит JSON с `ok=true`, `purpose`, `page_count=2`, `text`, `pages` из двух строк и `truncated`, код возврата 0

#### Scenario: OCR выключен или нет ключа

- **WHEN** `ocr.enabled: false` либо переменная `api_key_env` пуста
- **THEN** команда завершается кодом 1 с понятным сообщением (включая имя переменной для ключа) и не делает сетевой запрос

#### Scenario: Ошибка файла или движка

- **WHEN** файл отсутствует, является каталогом, больше `max_file_bytes` или движок вернул `None`
- **THEN** команда завершается кодом 1; с `--json` выводится `{"ok": false, "error": ...}`, ключ не печатается

#### Scenario: Режим разметки

- **WHEN** указан флаг `--layout` или `--purpose rich_layout_recognition`
- **THEN** OCR вызывается с `purpose="rich_layout_recognition"`, а результат очищен от тегов разметки
