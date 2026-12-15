# Change: prokop-browser-web

## Why

В 0.16.0 веб-контур умеет только статический HTTP: поиск идёт через
HTML/JSON-эндпоинты (`ddg|searxng|mojeek|brave|serpapi`), а `web_fetch`
читает байты ответа без исполнения JavaScript. Страницы, которые собирают
контент скриптами (SPA, ленивые списки, JS-редиректы), отдают пустой каркас
`<div id="app"></div>`, а выдача поиска зависит от антибот-фильтров
HTTP-клиентов. Нужен браузерный путь: провайдер поиска `browser`
(Playwright/Chromium, движок `bing`) и JS-рендер `web_fetch` с явным режимом
`web.fetch_render: off|fallback|always`.

Playwright — тяжёлая зависимость, поэтому она подключается как optional extra
`browser`, импортируется лениво и не скачивает Chromium автоматически. Без
новых настроек поведение 0.16.0 не меняется (`provider=ddg`,
`fetch_render=off`, `browser` не задействован).

## What Changes

- **Конфиг секции `web` (`prokop/web/config.py`):**
  - `BrowserConfig` (frozen): `engine="bing"`, `search_url=None`
    (null → `https://www.bing.com/search?q={query}`), `headless=True`,
    `timeout_s=20.0` (1..60);
  - `WebConfig.browser: BrowserConfig` и `WebConfig.fetch_render: str = "off"`
    (в конец, чтобы прежние позиционные вызовы не менялись);
  - `PROVIDERS += "browser"`, `BROWSER_ENGINES = ("bing",)`,
    `FETCH_RENDER_MODES = ("off","fallback","always")`,
    `WEB_KEYS += {"browser","fetch_render"}`, `BROWSER_KEYS`;
  - строгие ошибки с префиксами `web.browser.<key>:` и `web.fetch_render:`;
    тексты прежних ошибок `web.<key>:` остаются байт-в-байт
    (`_as_bool/_as_int/_as_float` получают `prefix="web"`);
  - `provider: browser` не требует `base_url`/`api_key_env`.
- **Новый модуль `prokop/web/browser.py`:** константы (`BING_SEARCH_URL`,
  `BING_WAIT_SELECTOR="#b_results"`, `BROWSER_LOCALE="ru-RU"`,
  `BROWSER_VIEWPORT=1366×768`, `BLOCKED_RESOURCE_TYPES`,
  `RENDER_FALLBACK_MIN_CHARS=200`, `MAX_BROWSER_HTML_CHARS=2_000_000`),
  `RenderedPage`, `BrowserDriver` (Protocol), `PlaywrightDriver`
  (ленивый импорт Playwright, один браузер+контекст на вызов, закрытие в
  `finally`, `asyncio.wait_for(timeout_s)`, маскированные ошибки),
  `BrowserGuard` (SSRF: `check_url`/`is_allowed`/route-хендлер),
  `parse_bing`, `search_browser`, `render_browser`, `fetch_page`.
- **Режим `fetch_render`:** `off` — путь 0.16.0; `fallback` — сначала
  `fetch_http`, рендер браузером только при успешном HTTP-ответе и
  `len(text.strip()) < 200`, ошибки HTTP-пути (`WebError`/`WebBlockedError`)
  пробрасываются без фолбэка; `always` — сразу браузер.
- **`doctor` (`cli/commands.py`, только `_web_check`):** при включённом вебе
  и задействованном браузере (`provider: browser` или `fetch_render != "off"`)
  проверяется наличие пакета `playwright` через `importlib.util.find_spec`
  (без импорта, браузера и сети): есть → `; браузер: playwright`
  (и `; JS-рендер: <режим>`); нет → предупреждение с `pip install
  'prokop[browser]'` и `playwright install chromium`, `ok=false`. Когда
  браузер не задействован, текст и `ok` чека не меняются.
- **OpenSpec:** дельта `web` (MODIFIED «Секция конфигурации `web`»; ADDED
  «Браузерный провайдер поиска `browser`», «JS-рендер `web_fetch`
  (`fetch_render`)», «SSRF-безопасность браузерного пути») и дельта `cli`
  (MODIFIED «Чеки `веб` и `документы` в `doctor`»).

## Capabilities

### Modified Capabilities

- `web`: новые ключи секции `web` (`browser`, `fetch_render`), провайдер
  поиска `browser` (Bing/Chromium), JS-рендер `web_fetch` с режимами
  `off|fallback|always`, SSRF-безопасность браузерного пути (старт, финал,
  route-хендлер субресурсов), маскирование ошибок Playwright.
- `cli`: чек `веб` в `doctor` проверяет наличие `playwright`, когда задействован
  браузерный провайдер или JS-рендер, и даёт подсказку по установке extra
  `browser`.

## Non-goals

- `web.fallback: browser` и пул контекстов/браузеров: провайдер `browser`
  выбирается явно; один браузер и один контекст на вызов, закрытие в `finally`.
- Другие движки (`google`, `yandex`, `duckduckgo`) и переключение локали/
  viewport/UA из конфига: движок только `bing`, локаль `ru-RU`, viewport
  1366×768, UA по умолчанию Chromium — константы кода.
- Интеграция в `providers.py`/`session.py`/`tools.py` (задача 3, следующая
  волна): схемы инструментов, кэш и логи в этой волне не меняются.
- Автоскачивание Chromium (`playwright install`) из кода и установка
  зависимостей: Playwright — optional extra `browser`, ставится человеком.
- Обход капч, авторизация на сайтах, скрапинг соцсетей, загрузка файлов.
- Сетевые тесты: только фейковый драйвер, `httpx.MockTransport` и фейковый
  резолвер.
- Изменение `docs/**`, `CHANGELOG.md`, `pyproject.toml`/версии (задача 6),
  `loop/**`, `tools/toolsets.py`, `bench/**`, `prokop_access`, `store/**`.

## Impact

- **Код:** `src/prokop/web/config.py` (новые поля/ключи/валидация),
  новый `src/prokop/web/browser.py`, `src/prokop/cli/commands.py` (только
  `_web_check`).
- **Тесты:** новые `tests/test_web_browser_config.py`,
  `tests/test_web_browser_search.py`, `tests/test_web_browser_fetch.py`;
  дополнения в `tests/test_cli_doctor_web_docs.py` (кейсы браузера/рендера);
  единственная правка существующего `tests/test_web_config.py` (`browser`
  в `PROVIDERS` и параметризации).
- **Конфигурация:** без новых ключей поведение 0.16.0 сохраняется
  (`provider=ddg`, `fetch_render=off`, `browser` по умолчанию не используется).
- **Зависимости:** новых обязательных нет. Optional extra `browser`
  (`playwright>=1.45,<2`) добавляется в `pyproject.toml` в задаче 6;
  верхний уровень `web/browser.py` Playwright не импортирует.
- **Безопасность:** браузерный путь сохраняет SSRF-запреты (стартовый и
  финальный URL, route-хендлер субресурсов), ошибки Playwright маскируются
  без query/тела страницы; секреты не логируются.
- **Бенчмарк/промпт:** `loop/system_prompt.py`, `tools/toolsets.py`,
  `bench/**` не меняются; новых инструментов в этой волне нет.
