# tools (delta)

Волна 0.21.0 добавляет opt-in тулсет `ocr` и инструмент `ocr_recognize`
для модели.

## ADDED Requirements

### Requirement: Тулсет ocr и инструмент ocr_recognize

`DEFAULT_TOOLSETS` SHALL содержать набор `ocr` с `includes=["core"]` и
`tools=["ocr_recognize"]`; набор MUST NOT входить в `DEFAULT_ENABLED`, поэтому
`build_toolbelt(Config())` MUST по-прежнему возвращать только
`["skills_list", "skill_view", "skill_manage"]`. Модуль
`prokop.tools.ocr_tool` SHALL регистрировать инструмент `ocr_recognize`
идемпотентно и входить в `TOOL_REGISTRARS` (до `subagents`); включение
`toolsets.enabled: ["core", "ocr"]` MUST давать схему `ocr_recognize`.
Инструмент `ocr_recognize(path, purpose?, max_chars?)` SHALL читать секцию
`ocr` активного профиля без глобального состояния; при `ocr.enabled: false`
MUST возвращать JSON `{"error": "OCR выключен: ocr.enabled: false"}`. Путь
MUST находиться внутри `workspace_root()` (без `..`, NUL и выхода за корень),
существовать, быть обычным файлом, не входить в denylist секретов (`.env*`,
`id_rsa*`, `id_ed25519*`, `auth.json`, `credentials`, `kubeconfig`, имена с
маркерами `secret`/`password`/`passwd`) и иметь размер не больше
`ocr.max_file_bytes`. Ключ SHALL браться из `os.environ[ocr.api_key_env]`;
при отсутствии ключа MUST возвращаться JSON с ошибкой и именем переменной.
`purpose` MAY переопределять `ocr.purpose` (`text_recognition` |
`rich_layout_recognition`), `max_chars` MAY переопределять `ocr.max_chars`
(1..200000). При успехе MUST возвращаться JSON
`{"ok": true, "purpose": ..., "page_count": ..., "text": ..., "pages": [...], "truncated": bool}`;
любая ошибка (путь, секрет, лимит, конфиг, ключ, сбой OCR) MUST
превращаться в JSON `{"error": "..."}` без исключений наружу и без секретов
в тексте ошибки.

#### Scenario: Набор выключен по умолчанию

- **WHEN** конфигурация не задаёт `toolsets.enabled` и `ocr.enabled: true`
- **THEN** `build_toolbelt(Config())` возвращает только три инструмента навыков, а `ocr_recognize` появляется лишь при включении набора `ocr` в `toolsets.enabled`

#### Scenario: OCR выключен

- **WHEN** инструмент вызван при `ocr.enabled: false`
- **THEN** возвращается JSON `{"error": "OCR выключен: ocr.enabled: false"}`, файл не отправляется

#### Scenario: Ограничения пути и секретов

- **WHEN** передан путь вне рабочей области, с `..`, NUL, несуществующий файл, каталог, секретное имя или файл больше `max_file_bytes`
- **THEN** возвращается JSON с `error`, движок OCR не вызывается

#### Scenario: Успешное распознавание

- **WHEN** OCR включён, ключ задан, файл внутри рабочей области и OCR вернул текст
- **THEN** возвращается JSON с `ok=true`, `purpose`, `page_count`, `text`, `pages`, `truncated`, а движок закрывается после вызова

#### Scenario: Ошибки не выходят наружу

- **WHEN** конфиг битый, ключа нет или движок вернул `None`/поднял исключение
- **THEN** инструмент возвращает JSON `{"error": ...}` (валидный JSON) без секретов и не поднимает исключение
