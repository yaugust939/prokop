## Context

`prokop` 0.16.0: веб-контур живёт в `src/prokop/web/` (`config.py`,
`safety.py`, `html_text.py`, `providers.py`, `session.py`, `tools.py`).
`providers.py` умеет только HTTP (`httpx`), без исполнения JavaScript;
`web.config` строго разбирает секцию `web` (`web_config_from_dict`) с
префиксами ошибок `web.<key>:`. `doctor` (`cli/commands.py::_web_check`)
валидирует секцию `web` без сети и проверяет переменные окружения
`brave`/`serpapi`. Optional extra `docs` (`reportlab`/`python-docx`)
проверяется через `_find_spec_available` (`importlib.util.find_spec`) без
импорта.

Задача 0.17.0 — добавить браузерный провайдер поиска `browser` и JS-рендер
`web_fetch` (`fetch_render`), не меняя поведение 0.16.0 без новых настроек и
не ломая ядро (обязательные зависимости — только `httpx` и `PyYAML`).

## Goals / Non-Goals

**Goals:**
- Явный провайдер `browser` (`engine: bing`, Playwright/Chromium через
  ленивый импорт) с выдачей `{title, url, snippet, published_at}` и
  раскрытием редиректов `bing.com/ck/a?...&u=a1<base64url>`.
- Режим `web.fetch_render: off|fallback|always` для `web_fetch` с порогом
  фолбэка `RENDER_FALLBACK_MIN_CHARS = 200` и без фолбэка на ошибках
  HTTP-пути.
- SSRF-безопасность браузерного пути: проверка старта и финала
  (`BrowserGuard.check_url`), route-хендлер, блокирующий навигацию и
  субресурсы на приватные адреса.
- Тесты без сети (фейковый драйвер, `MockTransport`, фейковый резолвер);
  Playwright не импортируется на верхнем уровне `web/browser.py`.
- `doctor` показывает готовность браузерного пути (наличие `playwright`) и
  даёт подсказку по установке extra `browser`.

**Non-Goals:**
- `web.fallback: browser` и пул браузеров/контекстов: один браузер и один
  контекст на вызов, закрытие в `finally`.
- Интеграция в `providers.py`/`session.py`/`tools.py` (задача 3).
- Релиз/версия/документация/extra в `pyproject.toml` (задача 6).
- Другие движки, настройка локали/viewport/UA из конфига (константы кода).
- Автоскачивание Chromium из кода.

## Decisions

### 1. Конфиг: `BrowserConfig` и `fetch_render` в конце `WebConfig`

```python
@dataclass(frozen=True)
class BrowserConfig:
    engine: str = "bing"
    search_url: Optional[str] = None
    headless: bool = True
    timeout_s: float = 20.0

@dataclass(frozen=True)
class WebConfig:
    ...
    cache_max_entries: int = 128
    browser: BrowserConfig = BrowserConfig()
    fetch_render: str = "off"
```

- `BrowserConfig` frozen — дефолт `BrowserConfig()` безопасен как значение
  поля frozen-датакласса `WebConfig`.
- Поля добавлены в конец, чтобы прежние позиционные конструкции
  `WebConfig(*args)` не сдвигались.
- `PROVIDERS = ("ddg", "searxng", "mojeek", "brave", "serpapi", "browser")`;
  `browser` не входит в `PROVIDERS_REQUIRING_BASE_URL`/`PROVIDERS_REQUIRING_KEY`.
- `BROWSER_ENGINES = ("bing",)`, `FETCH_RENDER_MODES = ("off", "fallback", "always")`,
  `BROWSER_KEYS = frozenset({"engine", "search_url", "headless", "timeout_s"})`,
  `WEB_KEYS += {"browser", "fetch_render"}`.
- `_as_bool/_as_int/_as_float` получают параметр `prefix: str = "web"`, чтобы
  старые тексты ошибок `web.<key>:` остались байт-в-байт, а вложенная секция
  давала `web.browser.headless:` и `web.browser.timeout_s:`.
- `browser` не словарь (и не `None`) → `ConfigError("web.browser: ожидается
  словарь, ...")`; неизвестный ключ → `web.browser.<key>: неизвестный ключ`.
- `engine`: `None` → `"bing"`; строка приводится к lower/strip и должна быть в
  `BROWSER_ENGINES`; иначе `web.browser.engine:`.
- `search_url`: `None` → `None` (в `search_browser` подставляется
  `BING_SEARCH_URL`); иначе строка непустая, `count("{query}") == 1`, после
  удаления `{query}` не остаётся `{`/`}`, затем `urlsplit` замены `{query}` →
  `test`: только `http/https`, непустой хост, без `user:pass@`/`@` в netloc,
  порт 1..65535. Ошибки — `web.browser.search_url:`.
- `headless`: `_as_bool(..., default=True, prefix="web.browser")` — только bool
  (строки/числа отвергаются).
- `timeout_s` браузера: `_as_float(..., default=20.0, minimum=1.0,
  maximum=60.0, prefix="web.browser")` — не bool, конечное число (NaN/inf
  отвергаются), диапазон 1..60.
- `fetch_render`: `None` → `"off"`; строка strip/lower из
  `FETCH_RENDER_MODES`; иначе `web.fetch_render:`.
- `web_config_from_dict(None)` и `{}` равны `WebConfig()`.

### 2. `web/browser.py`: константы и контракт

```python
BING_SEARCH_URL = "https://www.bing.com/search?q={query}"
BING_WAIT_SELECTOR = "#b_results"
BROWSER_LOCALE = "ru-RU"
BROWSER_VIEWPORT = {"width": 1366, "height": 768}
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
RENDER_FALLBACK_MIN_CHARS = 200
MAX_BROWSER_HTML_CHARS = 2_000_000
```

- `RenderedPage(url, html, truncated=False)` — frozen-датакласс.
- `BrowserDriver` — `Protocol` с
  `async render_page(url, *, config, wait_selector=None, resolver=resolve_host) -> RenderedPage`.
- Переиспользуются `_effective_limit`, `_valid_result_url`, `_clean_text`,
  `_fetch_max_chars` из `prokop.web.providers` и `extract_text` из
  `prokop.web.html_text`; `providers.py` не меняется.
- Модуль импортирует `httpx` только для аннотации типа `fetch_page`;
  `playwright` на верхнем уровне не импортируется.

### 3. `PlaywrightDriver`: жизненный цикл и маскирование ошибок

- `render_page`: `kind = "search" if wait_selector else "fetch"` →
  `_import_playwright(kind)` (ленивый `from playwright.async_api import
  async_playwright`; `ImportError` → `WebError` с точным текстом:
  поиск — «для браузерного провайдера нужен playwright: установите extra
  browser (pip install 'prokop[browser]') и playwright install chromium»;
  JS-рендер — «для JS-рендера нужен playwright: …»).
- До запуска браузера `BrowserGuard(resolver).check_url(url)` (повторная
  SSRF-проверка старта).
- Вся операция в `asyncio.wait_for(..., timeout=config.timeout_s)`; таймаут
  `wait_for` → `WebError("таймаут браузера (<X>с)")` (`:g` формат).
- Внутри `_render`: `await async_playwright().start()` →
  `chromium.launch(headless=config.headless)` →
  `browser.new_context(locale="ru-RU", viewport={"width":1366,"height":768})` →
  `context.new_page()` → `page.route("**/*", guard.handle_route)` →
  `page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)`.
- После навигации: при `wait_selector` —
  `wait_for_selector(selector, timeout=min(timeout_ms, 5000))`; иначе —
  `wait_for_load_state("networkidle", timeout=min(timeout_ms, 5000))`;
  ошибки ожидания подавляются (страница уже загружена).
- `page.content()` → если длина > `MAX_BROWSER_HTML_CHARS`, обрезка и
  `truncated=True`. `RenderedPage.url` = `page.url` (или исходный URL).
- Ошибки Playwright наружу не выходят: `goto` без причины блокировки →
  «браузер: не удалось открыть страницу»; запуск/контекст/`content()` →
  «браузер: ошибка рендера»; Playwright-таймаут → «таймаут браузера (<X>с)».
  Сообщения фиксированные — без query, URL-параметров и тела.
- Закрытие в `finally`: `page.close()` → `context.close()` → `browser.close()`
  → `playwright.stop()`; ошибки закрытия подавляются. Один браузер и один
  контекст на вызов; пула нет.

### 4. `BrowserGuard`: SSRF без Playwright

- `check_url(url)`: `validate_url(url)` + `check_public_host(url, resolver)` →
  `WebBlockedError` для не-http(s), `user:pass@`, порта вне 1..65535,
  приватного литерала, `localhost`, DNS→приватный/пустой/ошибка резолвера.
- `is_allowed(url)`: `False` без исключения для не-строки/пустой строки,
  не-http(s) и непубличного хоста; `True` для публичного http/https.
- `handle_route(route)` (route-хендлер Playwright):
  1. `request.resource_type in {"image","media","font"}` → `route.abort()`
     (без фиксации причины);
  2. иначе `check_url(request.url)`: успех → `route.continue_()`;
     `WebBlockedError` → `route.abort()` и первая причина в
     `guard.blocked_reason`.
- После `goto`/ожидания драйвер проверяет `guard.blocked_reason`: если
  навигация/редирект/субресурс были заблокированы — `WebBlockedError` по
  причине (в т.ч. если `goto` упал из-за аборта навигации).
- Приватный/запрещённый URL, `file://`, `javascript:`, `chrome://` на входе
  `search_browser`/`render_browser` блокируются до вызова драйвера.

### 5. `parse_bing(html)` — stdlib `HTMLParser`

- Отслеживается глубина `<li>`; элемент-результат открывается на `li`, у
  которого в `class` есть токен `b_algo` (вложенные `li` внутри него не
  создают новый результат и не ломают глубину).
- Заголовок/URL — первый `a` внутри `h2` (в пределах текущего `li.b_algo`):
  `href` и текст; последующие `h2 a` игнорируются.
- Сниппет — первый `<p>` внутри `li` (вложенные теги захватываются по
  глубине, void-теги `br/img/...` глубину не меняют).
- Пробелы схлопываются `_clean_text`; `published_at=""`.
- `href`: `//host/...` → `https:`; для `bing.com`/`*.bing.com` путь `/ck/a`:
  параметр `u` вида `a1<base64url>` декодируется (паддинг, utf-8) в target;
  пустой/битый `u` → ссылка отбрасывается. Далее `_valid_result_url`
  (`validate_url`): только абсолютные `http/https`; `javascript:`, `ftp:`,
  относительные и прочее отбрасываются.
- Результат добавляется, только если есть и непустой заголовок, и валидный
  URL. Пусто/нет `b_algo`/битый HTML → `[]`.

### 6. `search_browser`, `render_browser`, `fetch_page`

- `search_browser(query, *, config=None, driver=None, resolver=resolve_host, limit=None)`:
  - `WebConfig()` по умолчанию; пустой/нестроковый `query` →
    `WebError("поиск: пустой запрос")`; `limit` — через `_effective_limit`
    (`limit` 1..10, эффективный `min(limit, max_results)`).
  - `start_url = (browser.search_url or BING_SEARCH_URL).replace("{query}", quote_plus(query))`;
  - `BrowserGuard(resolver).check_url(start_url)` до драйвера;
  - драйвер по умолчанию `PlaywrightDriver()`;
    `render_page(start_url, config=cfg.browser, wait_selector="#b_results",
    resolver=resolver)` в `asyncio.wait_for(timeout=browser.timeout_s)`;
    таймаут → `WebError("таймаут браузера (<X>с)")`; `WebError`/`WebBlockedError`
    драйвера пробрасываются; прочие исключения → `WebError("поиск: ошибка
    браузера")`;
  - `guard.check_url(page.url or start_url)` после рендера;
  - `parse_bing(page.html)`; пусто → `WebError("поиск: пустой результат")`;
  - возврат `results[:effective_limit]`.
- `render_browser(url, *, config=None, driver=None, resolver=resolve_host, max_chars=None)`:
  - `max_chars` — через `_fetch_max_chars` (ошибки «fetch: max_chars …»,
    потолок `web.max_fetch_chars`);
  - `guard.check_url(url)` до драйвера; `render_page(checked, config=cfg.browser,
    resolver=resolver)` (без `wait_selector`) в `wait_for`;
  - пост-проверка `guard.check_url(page.url or checked)`;
  - `extract_text(html, max_chars=effective)`;
  - `{"url": final_url, "title": extracted.title, "text": extracted.text,
    "truncated": extracted.truncated or page.truncated}`.
- `fetch_page(url, *, config=None, client=None, resolver=resolve_host, driver=None, max_chars=None)`:
  - `off` → `fetch_http` (путь 0.16.0 байт-в-байт);
  - `always` → `render_browser` (HTTP не вызывается);
  - `fallback` → `fetch_http`; `WebError`/`WebBlockedError` пробрасываются без
    фолбэка; если `len(text.strip()) >= RENDER_FALLBACK_MIN_CHARS` → HTTP-результат,
    иначе → `render_browser`;
  - неизвестный режим в собранном вручную `WebConfig` →
    `WebError("fetch: неизвестный режим fetch_render")`.

### 7. `doctor`: playwright только когда браузер задействован

- В `_web_check` после строгого разбора и проверок `brave`/`serpapi`:
  `browser_needed = web_cfg.provider == "browser" or web_cfg.fetch_render != "off"`.
- Если `web_cfg.enabled` и `browser_needed`:
  `_find_spec_available("playwright")` (без импорта, без запуска браузера, без
  сети). Есть → `summary += "; браузер: playwright"`; если
  `fetch_render != "off"` → `summary += f"; JS-рендер: {fetch_render}"`.
  Нет → в `problems` предупреждение «…нужен playwright — установите extra
  browser: pip install 'prokop[browser]' и playwright install chromium», чек
  `ok=false`.
- Если браузер не задействован или веб выключен — `_find_spec_available`
  для `playwright` не вызывается, текст и `ok` чека прежние.

### 8. Проводка в `WebSession` и `tools.py`

- `WebSession.__init__` получает `browser_driver: Optional[Any] = None`;
  `search_func`/`fetch_func` — только явные переопределения (по умолчанию
  `None`, диспетчеризация внутри сессии):
  - `_call_search`: `search_func` задан → как в 0.16.0; иначе
    `provider == "browser"` → `search_browser(query, config=cfg,
    limit=effective_limit, driver=browser_driver?, resolver=resolver?)`;
    иначе → `search_http(...)`. `env`/`client` в браузерную ветку не
    передаются; `driver`/`resolver` передаются только если заданы (иначе
    дефолты `PlaywrightDriver()`/`resolve_host`).
  - `_call_fetch`: `fetch_func` задан → как в 0.16.0; иначе
    `fetch_render == "off"` → `fetch_http(...)` (без `driver`); иначе →
    `fetch_page(url, config=cfg, max_chars=effective, client?, resolver?,
    driver?)`.
- Ключ кэша поиска: для `provider == "browser"` —
  `(owner, "search", "browser", browser.search_url or BING_SEARCH_URL,
  query.casefold().strip(), limit)`, для остальных провайдеров —
  `(owner, "search", provider, base_url or "", query.casefold().strip(), limit)`
  (0.16.0 без изменений). Ключ чтения `(owner, "fetch", url, max_chars)` — без
  изменений. `enabled=false`, счётчик K (включая кэш-хиты), TTL/потолки,
  scope хода, логи `web_search provider=browser ...` / `web_fetch host=...
  chars=...` (без query/содержимого) не меняются. Пустая выдача
  `search_browser` («поиск: пустой результат») в `WebSession.search`
  превращается в «поиск не дал результатов: browser» (как у других
  провайдеров).
- `tools.py`: в `_RUNTIME` добавлен ключ `"browser_driver": None`;
  `configure_web_tools(..., browser_driver=None)` записывает его;
  `reset_web_tools()` сбрасывает все ключи `_RUNTIME` (включая драйвер) и
  кэш; `_make_session` прокидывает `browser_driver=_RUNTIME.get(
  "browser_driver")`. Имена `web_search`/`web_fetch`, `TOOLSET="web"`,
  `SEARCH_SCHEMA`/`FETCH_SCHEMA`, `register_tools` и обработчики
  `handle_web_search`/`handle_web_fetch` не меняются: `WebError` уже
  превращается в `{"error": ...}`, JSON-контракт тот же.
- `prokop/web/providers.py` не меняется.

### 9. Тесты без сети

- `tests/test_web_browser_config.py`: умолчания/константы, полный разбор,
  `provider: browser` без обязательных полей, все ошибки `web.browser.*` и
  `web.fetch_render:`, неизменность старых текстов `web.<key>:`.
- `tests/test_web_browser_search.py`: `parse_bing` (прямые и `ck/a`,
  `javascript:`/`ftp:`/`//`, пусто), `search_browser` с `FakeBrowserDriver`
  (результаты, лимиты, `search_url`, пустая выдача, таймаут, блокировки
  старта и финала, схемы, точная подсказка без playwright), `PlaywrightDriver`
  с фейковым модулем Playwright (контекст/локаль/viewport, ожидания,
  обрезка, таймаут, маскирование ошибок, блокировка навигации/субресурсов,
  закрытие в `finally`).
- `tests/test_web_browser_fetch.py`: `fetch_page` (off/fallback <200/≥200,
  ошибки HTTP без фолбэка, always без HTTP, обрезка, таймаут, приватный
  финальный URL, `file://`/`javascript:`/`chrome://`, отсутствие playwright),
  `BrowserGuard` (литералы/DNS/схемы, `is_allowed`, route-хендлер:
  приватный субресурс абортится с причиной, публичные продолжаются,
  `image/media/font` абортируются без причины).
- `tests/test_web_browser_tools.py`: `handle_web_search`/`handle_web_fetch` с
  `provider: browser` и `fetch_render` через фейковый `browser_driver`
  (`configure_web_tools`): JSON-контракт, `{"error"}` без исключений,
  `enabled=false` без вызова драйвера, кэш-хит (один вызов драйвера) и ключ
  с `search_url`, K с кэш-хитами и сброс на новом ходе, эффективные лимиты,
  схемы 0.16.0 без изменений, логи без утечек, отсутствие playwright
  (monkeypatch `_import_playwright`) → `{"error": "... prokop[browser] ..."}`,
  режимы `always/fallback/off`, YAML-загрузка секции.
- `tests/test_cli_doctor_web_docs.py` (дополнение): кейсы `doctor` с
  monkeypatch `_find_spec_available` для `provider: browser` и `fetch_render`
  при наличии/отсутствии playwright, неизменность чека без браузера,
  выключенный веб, кривая секция `web.browser`.

## Risks / Trade-offs

- **Блокировка субресурса роняет рендер.** Любой запрещённый/неразрешимый
  субресурс (скрипт/шрифт и т.п. на приватный адрес или сбойный DNS)
  фиксирует причину → `WebBlockedError`. Это осознанный fail-closed выбор
  для SSRF-безопасности; реальные страницы с внешними трекерами могут не
  отрисоваться, пока домен трекера не резолвится в публичный IP.
- **Двойной таймаут.** Драйвер и обёртки `search_browser`/`render_browser`
  используют `asyncio.wait_for` с `browser.timeout_s`; внутренний таймаут
  Playwright (`goto`) при совпадении с дедлайном тоже даёт «таймаут браузера».
- **`ck/a` без валидного `u` отбрасывается** целиком (не остаётся ссылкой на
  `bing.com/ck/a`), чтобы в выдачу не попадали трекинговые редиректы.
- **Playwright реально установлен в окружении разработки**, поэтому тесты
  всегда подменяют `_find_spec_available`/`_import_playwright`/драйвер и не
  зависят от наличия пакета и Chromium; сеть и браузер не запускаются.
- **`WebSession` импортирует `prokop.web.browser`** (`BING_SEARCH_URL`,
  `search_browser`, `fetch_page`), но не `playwright` — ленивость импорта
  Playwright сохраняется; цикла импортов нет (`browser.py` не импортирует
  `session`/`tools`). `providers.py` не изменяется.
- **`fetch_render: fallback` делает два сетевых действия** (HTTP + браузер)
  для «пустых» SPA-страниц; это цена за совместимость с 0.16.0 и явный
  порог 200 символов.
