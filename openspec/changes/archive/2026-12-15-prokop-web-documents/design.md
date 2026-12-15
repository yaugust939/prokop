## Context

`prokop` 0.15.0: ядро с инструментами через `prokop.tools.registry` и
`toolsets.py` (`TOOL_REGISTRARS`, `build_toolbelt`), ход — `AgentTurn` в
`loop/turn.py`, CLI — `cli/main.py` + `cli/commands.py`/`tasks_cmd.py`.
Зависимости ядра — только `httpx` и `PyYAML`; `prokop_access` ядру запрещён
(`test_core_isolation.py`). Секции конфигурации разбираются строго, ошибки —
`ConfigError` (код CLI 1). Промпт (`loop/system_prompt.py`) байт-стабилен:
схемы инструментов идут в запрос отдельно.

Нужны два контура: веб-поиск/чтение страниц и сборка документов. Решения
владельца: PDF/DOCX — optional extra `docs` (reportlab, python-docx), ленивый
импорт; провайдер поиска по умолчанию — `ddg` без ключа; `web.enabled: false`
авторитетен; `documents` — обычный тулсет; инструмент `document_create` в
тулсете `documents`, CLI `prokop docs build|templates`.

## Goals / Non-Goals

**Goals:**
- Веб-поиск со ссылками и чтение очищенного текста страницы без новых
  зависимостей ядра, с SSRF-защитой и без утечек секретов/содержимого.
- Управляемые лимиты: таймаут, байты/символы, число результатов, вызовов на
  ход (K), TTL и размер кэша.
- Документы из Markdown в HTML/PDF/DOCX с единым оформлением, кириллицей,
  нумерацией, оглавлением и реальными номерами страниц PDF; атомарная запись
  и ограничение рабочего пространства/политики.
- Opt-in и обратная совместимость: `web.enabled=false` по умолчанию,
  `system_prompt.py` не меняется, версия 0.15.0 без новых секций ведёт себя
  как прежде.

**Non-Goals:**
- Playwright/JS-рендер, авторизация/капча/соцсети, платные API по умолчанию,
  история поиска на диск.
- Диаграммы/ЭЦП/совместное редактирование, DOCX→PDF/LibreOffice.
- WeasyPrint/Jinja2/trafilatura/bs4/markdown как зависимости; `allow_private`;
  сетевые тесты.
- Тяжёлые библиотеки в импорте ядра/CLI: reportlab/docx только внутри рендера.

## Decisions

### D1. Extra `docs` и ленивые импорты
PDF — ReportLab, DOCX — python-docx; оба только в
`pyproject.toml [project.optional-dependencies] docs` (`reportlab>=4,<6`,
`python-docx>=1.1,<2`). В `render_pdf.py`/`render_docx.py` импорт выполняется
внутри функции; без библиотеки — `DocumentError` с текстом «для PDF/DOCX
требуется …: установите extra docs (pip install 'prokop[docs]')». Модули
`documents/tool.py`, `cli/docs_cmd.py` и ядро на верхнем уровне тяжёлые
библиотеки не импортируют (проверяется тестом в отдельном процессе).

### D2. Секция `web` (opt-in, строгий разбор)
`WebConfig` + `web_config_from_dict` (как `voice.config`/`providers.config`):
- `enabled=false` — авторитетен: выключенный контур возвращает ошибку без
  сети, даже при прямом вызове обработчика в обход реестра;
- `provider=ddg` (`ddg|searxng|mojeek|brave|serpapi`); `searxng` требует
  `base_url` (http/https, без user:pass); `brave`/`serpapi` требуют
  `api_key_env` — имя переменной `[A-Z_][A-Z0-9_]*`; ключ `api_key` в YAML
  отвергается как неизвестный;
- диапазоны: `timeout_s 1..30` (10), `max_results 1..10` (5),
  `max_fetch_chars 200..20000` (4000), `max_fetch_bytes 1024..10000000`
  (2 000 000), `max_calls_per_turn 1..50` (8), `cache_ttl_s 0..3600` (300),
  `cache_max_entries 1..1000` (128). Неизвестный ключ/тип/диапазон →
  `ConfigError` с префиксом `web.<key>:`.

### D3. SSRF-безопасность (`web/safety.py`, `web/providers.py`)
- `validate_url`: только `http`/`https`, запрет `user:pass@`, порт 1..65535,
  непустой хост без пробелов/управляющих символов.
- `resolve_host` (`socket.getaddrinfo`, инъектируемый), `is_public_ip`:
  флаги `ipaddress` (`is_private/is_loopback/is_link_local/is_multicast/
  is_reserved/is_unspecified`) + явные сети (0.0.0.0/8, 10/8, 100.64/10,
  127/8, 169.254/16, 172.16/12, 192.0.0.0/24, 192.0.2.0/24, 192.168/16,
  198.18/15, 198.51.100/24, 203.0.113/24, 224/4, 240/4, ::1, ::, fc00::/7,
  fe80::/10, ff00::/8, 2001:db8::/32); IPv4-mapped IPv6 проверяется как IPv4.
- `check_public_host`: все разрешённые IP публичные, любой приватный —
  `WebBlockedError`; `localhost`/`.localhost` и приватные IP-литералы
  блокируются без DNS; ошибка/пустой ответ резолвера — блок.
- `fetch_http`: `follow_redirects=False` (и на своём, и на инъектированном
  клиенте), `trust_env=False` на своём клиенте, ручные редиректы ≤3 с
  повторным `validate_url` + `check_public_host` на каждом хопе. Pinned IP
  реализован: резолвер вызывается один раз на хоп (обёртка вокруг
  `check_public_host`), подключение идёт на закреплённый проверенный IP
  (URL с IP, заголовок `Host` исходного хоста, extension `sni_hostname` для
  HTTPS); в тестовом `httpx.MockTransport` запрос сохраняет исходный
  hostname (совместимость тестов), проверка та же.
- Whitelist content-type: `text/html`, `text/xhtml`,
  `application/xhtml+xml`, `text/plain`; иначе `WebError` с типом (например
  `application/pdf`) без тела ответа. Общий дедлайн `timeout_s` действует на
  весь вызов `fetch_http` (все хопы и чтение потока) через `asyncio.wait_for`;
  ответ поиска читается потоково с потолком `min(max_fetch_bytes, 2 000 000)`
  (превышение — ошибка без тела). Потоковое чтение до `max_fetch_bytes`
  с обрывом и `truncated`, декодирование header → meta-sniff → utf-8
  (`errors="replace"`), очистка HTML (удаление script/style/nav/header/
  footer/aside/form/svg/template/iframe), обрезка до `max_fetch_chars`.
- Ошибки: `HTTP <code> для <host>`, `таймаут чтения (<X>с)`, «редиректов» —
  без query/тела/ключей; сообщения прогоняются через `mask_text`/скраббер.

### D4. Провайдеры поиска и `web.enabled`
- `ddg` (по умолчанию): `https://html.duckduckgo.com/html/?q=...`, разбор
  `a.result__a`/`.result__snippet`, раскрытие `/l/?uddg=`;
- `mojeek`: HTML-выдача `a.ob`/`p.s`;
- `searxng`: `{base_url}/search?q=...&format=json`, JSON `results`;
- `brave`: `api.search.brave.com/res/v1/web/search`, ключ в заголовке
  `X-Subscription-Token` из `os.environ[api_key_env]`;
- `serpapi`: `serpapi.com/search.json`, ключ в параметре `api_key` из env.
Результат — `[{title, url, snippet, published_at}]`, только http/https URL.
Пустая выдача → `поиск не дал результатов: <provider>`; нет переменной
окружения → `не задана переменная окружения <ENV> для провайдера <provider>`;
ошибки не содержат ключ/запрос/тело. Провайдер без ключа по умолчанию не
вызывается.

### D5. Кэш, лимит K и область хода (`web/session.py`, `tools/scope.py`)
- Кэш — `OrderedDict` в памяти процесса (на диск не пишется). Ключ поиска:
  `(owner, "search", provider, base_url, query.casefold().strip(), limit)`;
  чтения: `(owner, "fetch", url, max_chars)`. `owner` — `session_id`
  (стабилен в chat/gateway) или `turn_id` (без сессии кэш в пределах хода).
  TTL `cache_ttl_s` (0 выключает), размер ≤ `cache_max_entries`, глобально
  ≤ 512 записей, вытеснение самых старых.
- `tools/scope.py`: `TurnScope(turn_id, session_id, calls)` в `ContextVar`,
  `bind_turn_scope`/`reset_turn_scope`/`current_turn_scope`. `AgentTurn.run`
  и `resume` привязывают scope в `try` и сбрасывают в `finally` (в том числе
  при исключении); после хода `current_turn_scope() is None`.
- K (`max_calls_per_turn`) считается до кэш-поиска, включая кэш-хиты; при
  `calls >= K` — ошибка «лимит вызовов веб-инструментов на ход исчерпан
  (K=...)» без сети; новый ход начинает счётчик с нуля. `enabled=false` —
  ошибка «веб-инструменты выключены (web.enabled: false)».
- Эффективные лимиты инструмента: `min(limit, max_results)` и
  `min(max_chars, max_fetch_chars)`; вне привязанного хода K не накапливается.

### D6. Форма документа (`documents/`)
- `Document(blocks)` из блоков `Heading(level 1..3)`, `Paragraph`,
  `ListBlock(ordered, items)`, `TableBlock(headers, rows)`, `CodeBlock`.
  Инлайн `**bold**`/`*italic*`/`` `code` `` хранится в тексте и рендерится
  рендерами; в оглавлении маркеры снимаются.
- `parse_markdown`: pipe-таблица распознаётся только при строке-разделителе
  `|---|`; иначе — абзац. Несовпадение колонок → `DocumentError("таблица:
  строка N содержит M колонок, ожидалось K")`; пустой текст → `DocumentError
  ("пустой документ")`.
- `number_sections`: номера `1`, `1.1`, `1.1.1`, якоря `sec-1`, `sec-1-1`;
  пропуск уровня нормализуется вверх (стек исходных уровней: `#`→`###` — это
  уровень 2; десять `##` без `#` — соседи `1..10`).
- Шаблоны `report` («Отчёт»), `spec` («ТЗ»), `guide` («Инструкция») с
  подписями `labels["ru"|"en"]` и CSS (`@page A4`, поля, шрифты, цвета,
  титульный лист, оглавление, таблицы, код). Неизвестный шаблон/язык —
  `DocumentError`.
- HTML: полный HTML5, `<meta charset="utf-8">`, инлайн CSS,
  `<section class="title-page">`, `<nav class="toc">` со ссылками `#sec-…`,
  нумерованные заголовки, `html.escape` всего пользовательского текста;
  номеров страниц в HTML нет.
- PDF: `TTFont` regular+bold (встраивание, `/FontFile2`), A4, титул,
  `TableOfContents` + `multiBuild` (реальные номера страниц), колонтитул
  «Стр. N из M» двухпроходным подсчётом, таблицы/списки/код; возвращает
  `(bytes, pages)`. Поиск шрифта: явный `font_path` → `documents.font_path`
  профиля → Windows DejaVu (+Bold) → arial → Linux DejaVu → Liberation →
  macOS Arial; ничего нет → `DocumentError("не найден TTF-шрифт с
  кириллицей: задайте documents.font_path")`.
- DOCX: титул + разрыв, `Heading 1..3` с явными номерами, `List Bullet`/
  `List Number`, `Table Grid`, код `Courier New`, поле `TOC \o "1-3" \h
  \z \u` + подсказка «обновите в Word», колонтитул `PAGE`/`NUMPAGES`,
  core properties title/author, Calibri; `pages=None`.
- `build_document(markdown, *, fmt, template, title, author, date, version,
  lang, out_path, font_path=None, restrict_to_workspace=True)`: `fmt` ∈
  `html|pdf|docx`, `lang` ∈ `ru|en`, шаблон из реестра, непустые
  markdown/title, расширение `out_path` = `.html/.pdf/.docx`. Относительный
  путь — от `workspace_root()` (`PROKOP_WORKSPACE` или cwd); при
  `restrict_to_workspace=True` выход за корень (в т.ч. `..`) запрещён;
  при `False` (CLI) путь разрешён, но `get_policy().check_path(..., mode=
  "write")` с `DENY` → `DocumentError`. Пустая дата → сегодня `YYYY-MM-DD`.
  Запись атомарная: temp в целевом каталоге + `paths.replace_file`,
  перезапись разрешена, `.tmp` не остаётся. Наружу — только `DocumentError`.
  `BuildResult(path, format, template, sections, pages, bytes)`.

### D7. Инструмент и CLI
- `documents/tool.py`: `TOOLSET="documents"`, `TOOL_NAME="document_create"`,
  схема `markdown` (required), `out_path` (required), `format` (enum
  `html|pdf|docx`, required), `template` (enum, default `report`), `title`
  (1..200, required), `author`/`date`/`version` (string, default `""`), `lang`
  (enum, default `ru`). Обработчик принимает и словарь, и kwargs диспетчера;
  возвращает `{"ok": true, "path", "format", "template", "sections", "pages",
  "bytes"}` или `{"error": "..."}` без исключений; `restrict_to_workspace=
  True`; `font_path` из `documents.font_path` профиля.
- `web/tools.py`: `TOOLSET="web"`, `web_search(query 1..500, limit 1..10
  default 5)` → JSON-массив результатов; `web_fetch(url, max_chars 200..20000
  default 4000)` → `{title, text, url, truncated}`; ошибки — `{"error"}`;
  `register_tools` идемпотентно + регистрация на импорте; логи
  `web_search provider=... results=N cached=... ms=...` и `web_fetch
  host=...` без запроса/содержимого/ключей.
- CLI `prokop docs build --input <file.md> --out <path> --format html|pdf|docx
  [--template report|spec|guide] [--title …] [--author …] [--date …]
  [--version …] [--lang ru|en] [--json]` (`--title` по умолчанию — stem
  файла) и `prokop docs templates [--json]` → `report`/`spec`/`guide`; коды
  `0` успех, `1` ошибка использования/формата/пути/конфигурации/
  `DocumentError`; сеть не используется; `restrict_to_workspace=False`.
- Интеграция (задача 7): секции `web`/`documents` в `Config`, тулсеты
  `web`/`documents` в `toolsets.py` (`web` включается по `web.enabled`,
  `documents` — обычный набор; `subagents` последним), проброс `ConfigError`
  из `build_turn_tools`, чеки `веб`/`документы` в `doctor`, `TOOL_REGISTRARS`
  пополняется `web.tools`/`documents.tool` (явный `register_tools` после
  пересоздания реестра).

### D8. Наблюдаемость и приватность
Логи `web.tools`/`documents.tool` пишут только метаданные (провайдер, число
результатов, host, символы, cached, ms, формат/размер) — без текста запроса,
содержимого страниц, ключей и путей секретов. Ошибки инструментов
возвращаются JSON-объектом `{"error": ...}` и маскируются `mask_text`.

## Risks / Trade-offs

- **DNS rebinding (TOCTOU)**: закрыт pinned-IP подключением (URL с проверенным
  IP, `Host` и `sni_hostname` исходного хоста, один резолв на хоп); тестовый
  `MockTransport` оставляет hostname в URL запроса для совместимости тестов.
- **HTML-провайдеры (ddg/mojeek) хрупки к смене разметки**: при пустой
  выдаче — понятная ошибка `поиск не дал результатов`, а не падение;
  предусмотрен `searxng` как заменяемый JSON-провайдер.
- **Шрифты**: PDF требует TTF с кириллицей; на нестандартной машине нужен
  `documents.font_path`, иначе понятная `DocumentError`.
- **DOCX без пересчёта полей**: поле `TOC` заполняется Word по F9; в файле
  есть подсказка и поля `PAGE`/`NUMPAGES`.
- **Кэш в памяти процесса**: теряется между запусками (осознанно, чтобы не
  хранить запросы на диске); глобальный потолок 512 записей.
- **Промпт**: новые схемы добавляются отдельно от `system_prompt.py`;
  байт-стабильность промпта сохраняется.
