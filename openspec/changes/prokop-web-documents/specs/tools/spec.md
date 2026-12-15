# tools (delta)

Новые наборы `web` и `documents`, их инструменты и правила сборки тулбелта. Существующие наборы (`core`, `skills`, `coding`, `gui`, `checkpoints`, `subagents`) не меняются.

## ADDED Requirements

### Requirement: Набор инструментов `web` (`web_search`/`web_fetch`)

Система SHALL предоставлять набор `web` с асинхронными инструментами:
- `web_search(query: string 1..500 required, limit: integer 1..10 default 5)` — возвращает JSON-массив `[{title, url, snippet, published_at}]` (только http/https URL) либо `{"error": "..."}`; пустая выдача → `{"error": "поиск не дал результатов: <provider>"}`; отсутствие переменной окружения ключа → `{"error": "не задана переменная окружения <ENV> для провайдера <provider>"}`;
- `web_fetch(url: string required, max_chars: integer 200..20000 default 4000)` — возвращает JSON-объект `{"title", "text", "url", "truncated"}` либо `{"error": "..."}`.
Обработчики MUST возвращать JSON-строку (контракт реестра/диспетчера) и MUST NOT выбрасывать исключения наружу. Эффективные лимиты MUST быть `min(запрошенное, config.max_results)` и `min(запрошенное, config.max_fetch_chars)`. Флаг `web.enabled: false` MUST быть авторитетным: даже прямой вызов обработчика в обход реестра возвращает `{"error": ...}` о выключенном вебе без сети. Регистрация MUST быть идемпотентной (`register_tools`) и выполняться на импорте модуля; инструменты MUST быть совместимы с `tools/registry.py` и `tools/dispatcher.py`. Логи MUST не содержать текст запроса, содержимое страниц и ключи.

#### Scenario: Схемы и регистрация
- **WHEN** модуль `prokop.web.tools` импортирован или вызвана `register_tools(registry)` повторно
- **THEN** в реестре ровно один инструмент `web_search` и один `web_fetch` набора `web` с указанными схемами и `is_async=true`

#### Scenario: Контракт через диспетчер
- **WHEN** `handle_function_call("web_search", {"query": "..."})` получает валидную выдачу провайдера
- **THEN** возвращается валидная JSON-строка-массив результатов; при ошибке провайдера — JSON-строка `{"error": ...}`

#### Scenario: Выключенный веб
- **WHEN** `web.enabled: false` и обработчик вызван напрямую
- **THEN** возвращается `{"error": "веб-инструменты выключены (web.enabled: false)"}`, сетевых вызовов нет

### Requirement: Набор инструментов `documents` (`document_create`)

Система SHALL предоставлять набор `documents` с инструментом `document_create`: `markdown` (string, required), `out_path` (string, required), `format` (enum `html|pdf|docx`, required), `template` (enum `report|spec|guide`, default `report`), `title` (string 1..200, required), `author`/`date`/`version` (string, default `""` → дата сегодня), `lang` (enum `ru|en`, default `ru`). Обработчик SHALL принимать аргументы как именованные параметры (вызов диспетчера) или словарь и возвращать JSON-строку `{"ok": true, "path": "<абс. путь>", "format", "template", "sections": N, "pages": N|null, "bytes": N}` либо `{"error": "..."}` без исключений наружу. Вызов MUST использовать `restrict_to_workspace=True` и шрифт из `documents.font_path` профиля. Модуль MUST NOT импортировать `reportlab`/`docx` на верхнем уровне. Регистрация MUST быть идемпотентной (`register_tools`) и выполняться на импорте.

#### Scenario: Создание документа в рабочем пространстве
- **WHEN** агент вызывает `document_create` с `format="html"`, `out_path="out/report.html"` и документом из 10 разделов при `PROKOP_WORKSPACE`
- **THEN** возвращается `{"ok": true, "path": "<абс. путь внутри PROKOP_WORKSPACE>", "format": "html", "template": "report", "sections": 10, "pages": null, "bytes": N}`, файл создан

#### Scenario: PDF и DOCX
- **WHEN** вызваны `document_create` с `format="pdf"` и `format="docx"`
- **THEN** PDF содержит `%PDF-` и `pages` — целое, DOCX — zip-файл с `pages: null`

#### Scenario: Выход из рабочего пространства
- **WHEN** `out_path` выходит за `PROKOP_WORKSPACE` (`../escape.html` или абсолютный путь вне корня)
- **THEN** возвращается `{"error": "..."}` о пути вне рабочего пространства, файл не создаётся

#### Scenario: Нет тяжёлых импортов на верхнем уровне
- **WHEN** в чистом процессе импортирован `prokop.documents.tool`
- **THEN** модули `reportlab` и `docx` отсутствуют в `sys.modules`

### Requirement: Тулсеты `web`/`documents` и порядок сборки тулбелта

Система SHALL зарегистрировать декларативные наборы `web` (инструменты `web_search`, `web_fetch`) и `documents` (инструмент `document_create`). Набор `documents` — обычный тулсет: включается через `toolsets.enabled` как остальные. Набор `web` MUST подчиняться авторитетному флагу `web.enabled`: при `false` он MUST принудительно вычитаться из схем (включая псевдоним `all`/`*`), при `true` — добавляться в тулбелт. Порядок схем MUST сохранять `subagents` последним, когда делегирование включено. `build_toolbelt(Config())` без явных наборов MUST возвращать реестр и схемы `["skills_list", "skill_view", "skill_manage"]` (набор `core` → `skills`, без новых инструментов). `ConfigError` из разбора секций конфигурации MUST пробрасываться из `build_turn_tools` (и `doctor`/сборки хода) как ошибка пользователя, а не глушиться в пустой список инструментов.

#### Scenario: Тулбелт по умолчанию
- **WHEN** вызван `build_toolbelt(Config())`
- **THEN** схемы равны `["skills_list", "skill_view", "skill_manage"]` (порядок как в наборе `skills`), инструменты `web`/`documents` не появляются без запроса

#### Scenario: Авторитетный `web.enabled`
- **WHEN** `toolsets.enabled: [all]`, но `web.enabled: false`
- **THEN** схемы `web_search`/`web_fetch` отсутствуют, даже если набор `web` попал через псевдоним

#### Scenario: Включение наборов
- **WHEN** `web.enabled: true` и `toolsets.enabled: [web, documents]`
- **THEN** схемы содержат `web_search`, `web_fetch`, `document_create`; при включённых субагентах `delegate` последний

#### Scenario: Ошибка конфигурации тулсета
- **WHEN** секция конфигурации инструментов некорректна (`ConfigError`)
- **THEN** `build_turn_tools` не глотает ошибку, а пробрасывает `ConfigError` (CLI код 1)
