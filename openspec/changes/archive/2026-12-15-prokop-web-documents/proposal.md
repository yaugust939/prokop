# Change: prokop-web-documents

## Why

В 0.15.0 у PROKOP нет доступа к актуальной информации из интернета и нет
воспроизводимого способа собрать документ (отчёт, ТЗ, инструкцию) из текста:
помощник не может найти источник со ссылкой, прочитать страницу без
HTML-мусора и выгрузить результат в единообразно оформленный HTML/PDF/DOCX с
оглавлением и нумерацией страниц.

Контур `web` даёт поиск и чтение страниц с жёсткими ограничениями
безопасности (SSRF, лимиты, кэш, лимит вызовов на ход), контур `documents` —
единый конвейер Markdown → шаблон → HTML/PDF/DOCX и инструмент
`document_create` + CLI `prokop docs`. Оба контура выключены/пассивны по
умолчанию: сеть требует `web.enabled: true`, тяжёлые библиотеки PDF/DOCX —
явного extra `docs`, поведение 0.15.0 без новых секций не меняется.

## What Changes

- **Новый пакет `src/prokop/web/`**:
  - `config.py` — строгий разбор секции `web` (`WebConfig`, `web_config_from_dict`):
    `enabled=false`, `provider=ddg` (`ddg|searxng|mojeek|brave|serpapi`),
    `base_url`, `api_key_env` (имя переменной, без значений ключа), диапазоны
    таймаута/лимитов/кэша/K;
  - `safety.py` — SSRF-защита (`WebError`, `WebBlockedError`, `validate_url`,
    `resolve_host`, `is_public_ip`, `check_public_host`);
  - `html_text.py` — декодирование байтов (header → meta-sniff → utf-8) и
    очистка HTML в текст с `<title>` и обрезкой;
  - `providers.py` — HTTP-провайдеры поиска (`parse_ddg/mojeek/searxng/brave/serpapi`,
    `search_http`, `fetch_http`): ручные редиректы ≤3, whitelist content-type,
    потоковое чтение до лимита байт, ошибки без утечек;
  - `session.py` — `WebSession`: in-process кэш (`OrderedDict`, TTL, лимит
    записей, глобально ≤512), лимит K вызовов на ход с учётом кэш-хитов,
    гейт `enabled=false`;
  - `tools.py` — инструменты `web_search`/`web_fetch` (набор `web`), JSON-схемы,
    JSON-ответы `{"error": ...}` без исключений наружу, логи без содержимого.
- **Новый пакет `src/prokop/documents/`**:
  - `model.py` — `DocumentError`, `Title`, блоки (`Heading`, `Paragraph`,
    `ListBlock`, `TableBlock`, `CodeBlock`), `Document`, `TOCEntry`, `BuildResult`;
  - `parser.py` — `parse_markdown` (заголовки 1–3, абзацы, списки, pipe-таблицы,
    код, инлайн `**bold**`/`*italic*`/`` `code` ``), `number_sections`
    (нумерация `1`/`1.1`/`1.1.1`, нормализация пропуска уровня, якоря `sec-…`);
  - `templates.py` — шаблоны `report|spec|guide` (RU/EN подписи, CSS A4);
  - `render_html.py` — HTML5 с инлайн-CSS, титульный лист, оглавление, экранирование;
  - `fonts.py`, `render_pdf.py`, `render_docx.py` — PDF (ReportLab, встраивание
    TTF, TOC с реальными страницами, колонтитул «Стр. N из M») и DOCX
    (python-docx, `Heading 1..3`, `TOC`-поле, `PAGE`/`NUMPAGES`) через
    ленивый импорт и extra `docs`;
  - `build.py` — `build_document` (валидация, workspace/политика путей,
    дата по умолчанию, атомарная запись, `DocumentError`);
  - `tool.py` — инструмент `document_create` (набор `documents`).
- **Область хода:** `src/prokop/tools/scope.py` (`ContextVar` текущего хода:
  `turn_id`/`session_id`/счётчик K) и привязка/сброс scope в
  `AgentTurn.run`/`resume` (`loop/turn.py`).
- **CLI:** `src/prokop/cli/docs_cmd.py` + парсер/диспетчер `docs` в
  `cli/main.py`: `prokop docs build|templates [--json]`; коды 0/1.
- **OpenSpec:** новая capability `web` и `documents`, дельты `tools` и `cli`.
- **Релиз 0.16.0 (задачи 7–9):** секции `web`/`documents` в ядре конфигурации
  и тулсетах, чек `веб`/`документы` в `doctor`, extra `docs` в
  `pyproject.toml`, версия/CHANGELOG/документация, шаблон навыка.

## Capabilities

### New Capabilities

- `web`: веб-поиск и чтение страниц — секция `web`, SSRF-защита, провайдеры
  поиска, очистка HTML, кэш, лимит K на ход, ошибки без утечек.
- `documents`: документы из Markdown — парсер и нумерация, шаблоны
  `report|spec|guide` (RU/EN), HTML/PDF/DOCX, шрифт с кириллицей,
  extra `docs` и ленивые импорты, `build_document` с атомарной записью.

### Modified Capabilities

- `tools`: новые наборы `web` (`web_search`/`web_fetch`, авторитетный флаг
  `web.enabled`) и `documents` (`document_create`); порядок наборов
  (`subagents` последним); `build_toolbelt(Config())`; проброс `ConfigError`.
- `cli`: подкоманды `prokop docs build|templates`, коды 0/1, `--json`;
  чеки `веб`/`документы` в `doctor`.

## Non-goals

- Playwright и рендер JavaScript/SPA: `web_fetch` читает только статический
  HTML/текст по HTTP.
- Авторизация на сайтах, обход капч, скрапинг соцсетей.
- История поиска на диске и межпроцессный кэш: кэш только в памяти процесса.
- Платные API по умолчанию: `brave`/`serpapi` только при явном выборе
  провайдера и ключе из переменной окружения; по умолчанию `ddg` без ключа.
- Диаграммы/графики, электронные подписи, совместное редактирование.
- Конвертация DOCX→PDF и вызов LibreOffice из кода.
- Новые зависимости ядра: WeasyPrint, Jinja2, trafilatura, bs4, markdown
  не добавляются; PDF/DOCX — optional extra `docs` (reportlab, python-docx).
- Флаг `allow_private` и доступ к приватным адресам: SSRF-блокировка
  безусловна, отключения нет.
- Сетевые тесты: приёмка идёт только на `httpx.MockTransport` и фейковых
  резолверах.

## Impact

- Код: новые пакеты `prokop/web/`, `prokop/documents/`, модуль
  `prokop/tools/scope.py`, `prokop/cli/docs_cmd.py`; правки
  `loop/turn.py`, `cli/main.py`; в задачах 7–9 — `config.py`,
  `tools/toolsets.py`, `cli/commands.py`, `pyproject.toml`, `__init__.py`,
  `CHANGELOG.md`, документация.
- Конфигурация: новые секции `web` (выключена по умолчанию) и `documents`
  (`font_path`); без них поведение 0.15.0 сохраняется.
- Зависимости: ядро — по-прежнему только `httpx` и `PyYAML`; extra `docs`
  (`reportlab>=4,<6`, `python-docx>=1.1,<2`) нужен только для PDF/DOCX и
  подключается лениво с понятной ошибкой без extra.
- Безопасность: SSRF-фильтр и whitelist content-type для чтения страниц;
  ключи API только из окружения; секреты не попадают в ошибки и логи.
- Бенчмарк/промпт: `system_prompt.py` не меняется, схемы инструментов
  подключаются отдельно; `web.enabled: false` по умолчанию не меняет
  behavior baseline, пока наборы не включены.
