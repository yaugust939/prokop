# web (delta)

Браузерный провайдер поиска `browser` (Bing/Chromium, Playwright как optional extra) и JS-рендер `web_fetch` (`web.fetch_render: off|fallback|always`). Без новых ключей поведение 0.16.0 не меняется.

## MODIFIED Requirements

### Requirement: Секция конфигурации `web`

Система SHALL поддерживать секцию `web` профиля: `enabled` (логическое, по умолчанию `false`), `provider` (`ddg|searxng|mojeek|brave|serpapi|browser`, по умолчанию `ddg`), `base_url` (http/https URL, обязателен для `searxng`, без учётных данных, порт 1..65535), `api_key_env` (имя переменной окружения по шаблону `[A-Z_][A-Z0-9_]*`, обязательно для `brave`/`serpapi`), `timeout_s` (1..30, по умолчанию 10.0), `max_results` (1..10, 5), `max_fetch_chars` (200..20000, 4000), `max_fetch_bytes` (1024..10000000, 2000000), `max_calls_per_turn` (1..50, 8), `cache_ttl_s` (0..3600, 300), `cache_max_entries` (1..1000, 128), `browser` (вложенная секция браузерного провайдера: `engine` — только `bing`, по умолчанию `bing`; `search_url` — http/https URL-шаблон ровно с одним `{query}`, без `user:pass@`, с непустым хостом и портом 1..65535, без лишних `{`/`}`, по умолчанию `null` → `https://www.bing.com/search?q={query}`; `headless` — логическое, по умолчанию `true`; `timeout_s` — 1..60, по умолчанию 20.0), `fetch_render` (`off|fallback|always`, по умолчанию `off`). Провайдер `browser` MUST NOT требовать `base_url`/`api_key_env`. Разбор MUST быть строгим: неизвестный ключ любого уровня (включая `api_key` и ключи `web.browser`), неверный тип, значение вне диапазона, отсутствие обязательного `base_url`/`api_key_env`, `engine` не `bing`, невалидный `search_url`, не булев `headless`, `timeout_s` браузера не число/NaN/вне 1..60, `fetch_render` не из значений MUST давать `ConfigError` с префиксом `web.<key>:` (для вложенной секции — `web.browser.<key>:`, для режима — `web.fetch_render:`). Значения ключей API в конфиге MUST NOT храниться — только имя переменной окружения. Отсутствие секции MUST давать выключенный контур с умолчаниями (`browser=BrowserConfig(engine="bing", search_url=null, headless=true, timeout_s=20.0)`, `fetch_render="off"`). Флаг `web.enabled: false` MUST быть авторитетным: прямой вызов инструмента в обход реестра MUST возвращать ошибку о выключенном контуре без сетевых запросов.

#### Scenario: Секция отсутствует
- **WHEN** в профиле нет секции `web`
- **THEN** действует `WebConfig(enabled=false, provider="ddg", timeout_s=10.0, max_results=5, max_fetch_chars=4000, max_fetch_bytes=2000000, max_calls_per_turn=8, cache_ttl_s=300, cache_max_entries=128, browser=BrowserConfig(engine="bing", search_url=null, headless=true, timeout_s=20.0), fetch_render="off")`

#### Scenario: Неизвестный ключ или ключ API в YAML
- **WHEN** секция `web` содержит неизвестный ключ или `api_key: sk-...`
- **THEN** возвращается `ConfigError` с текстом `web.<key>: ...`, значение ключа не попадает в сообщение

#### Scenario: Обязательные поля провайдера
- **WHEN** выбран `provider: searxng` без `base_url` или `provider: brave|serpapi` без `api_key_env`
- **THEN** возвращается `ConfigError` с именем обязательного поля (`web.base_url:` / `web.api_key_env:`)

#### Scenario: Типы и диапазоны
- **WHEN** `timeout_s` вне 1..30, `max_results` вне 1..10, `max_fetch_chars` вне 200..20000, `max_fetch_bytes` вне 1024..10000000, `max_calls_per_turn` вне 1..50, `cache_ttl_s` вне 0..3600, `cache_max_entries` вне 1..1000 или тип неверен (булево вместо числа, строка вместо флага)
- **THEN** возвращается `ConfigError` с префиксом `web.<key>:` (тексты прежних ошибок не меняются)

#### Scenario: Веб выключен по умолчанию
- **WHEN** `web.enabled: false` (или секции нет) и инструмент `web_search`/`web_fetch` вызван напрямую в обход реестра
- **THEN** возвращается JSON `{"error": "веб-инструменты выключены (web.enabled: false)"}`, HTTP-запросов и DNS-резолва нет

#### Scenario: Провайдер browser не требует обязательных полей
- **WHEN** задано `web.enabled: true`, `web.provider: browser` без `base_url` и `api_key_env`
- **THEN** `web_config_from_dict` возвращает `WebConfig` с `provider="browser"`, `base_url=None`, `api_key_env=None`; `browser` в `PROVIDERS`

#### Scenario: Полная валидная секция browser и fetch_render
- **WHEN** задано `browser: {engine: bing, search_url: "https://search.example.org/find?q={query}", headless: false, timeout_s: 45.5}` и `fetch_render: fallback`
- **THEN** разбор даёт `BrowserConfig(engine="bing", search_url="https://search.example.org/find?q={query}", headless=false, timeout_s=45.5)` и `fetch_render="fallback"`

#### Scenario: Ошибки вложенной секции web.browser
- **WHEN** `browser` не словарь (строка/число/список), содержит неизвестный ключ, `engine` ≠ `bing`, `headless` не булев, `timeout_s` вне 1..60 / не число / NaN, или `search_url` не строка / не http(s) / с `user:pass@` / без хоста / с портом вне 1..65535 / без ровно одного `{query}` / с лишними `{` или `}` / с `{other}`
- **THEN** возвращается `ConfigError` с префиксом `web.browser:`, `web.browser.<key>:` или `web.browser.search_url:`; значения ключей и секреты в сообщение не попадают

#### Scenario: Ошибка режима fetch_render
- **WHEN** `web.fetch_render` не из `off|fallback|always` (например `on`, пустая строка, число)
- **THEN** возвращается `ConfigError` с префиксом `web.fetch_render:`

### Requirement: Кэш веб-инструментов

Система SHALL кэшировать успешные вызовы поиска и чтения в памяти процесса (`OrderedDict`), не записывая кэш на диск. Ключ поиска MUST включать `(owner, "search", provider, base_url, query.casefold().strip(), limit)`, где для провайдера `browser` вместо `base_url` MUST использоваться `web.browser.search_url` или Bing-шаблон `https://www.bing.com/search?q={query}` (ключи остальных провайдеров MUST NOT меняться). Ключ чтения MUST быть `(owner, "fetch", url, max_chars)` независимо от `fetch_render`, где `owner` — `session_id` (стабилен в chat/gateway) или `turn_id` (без `session_id` кэш действует только в пределах хода). TTL MUST задаваться `cache_ttl_s`; значение `0` MUST полностью выключать кэш. Размер кэша MUST быть не больше `cache_max_entries` и глобально не больше 512 записей с вытеснением самых старых; просроченные записи MUST удаляться. Повторный одинаковый запрос в одной области MUST возвращать кэшированный результат без HTTP-вызова и без вызова браузерного драйвера (признак `cached=true` в логе).

#### Scenario: Два одинаковых запроса в одной сессии
- **WHEN** в одной области (`session_id` или `turn_id`) выполнены два одинаковых `web_search` или `web_fetch`
- **THEN** выполняется ровно один HTTP-запрос, второй ответ берётся из кэша с `cached=true`

#### Scenario: TTL выключен
- **WHEN** `cache_ttl_s=0`
- **THEN** повторный одинаковый запрос снова выполняет HTTP-вызов

#### Scenario: Вытеснение и предел размера
- **WHEN** число записей превышает `cache_max_entries` (и глобальный потолок 512)
- **THEN** самые старые записи вытесняются, размер кэша остаётся в пределах лимита

#### Scenario: Область кэша по сессии и ходу
- **WHEN** два хода имеют один `session_id`
- **THEN** кэш переживает новый ход; без `session_id` новый ход с другим `turn_id` даёт новый HTTP-вызов

#### Scenario: Ключ кэша браузерного провайдера
- **WHEN** `provider: browser` и в одной области (`session_id`) выполнены два одинаковых поисковых запроса, а затем тот же запрос с другим `browser.search_url`
- **THEN** драйвер вызывается один раз на запрос (повтор — из кэша, `cached=true`); смена `browser.search_url` даёт новый вызов драйвера; повторное чтение страницы `fetch` (в т.ч. при `fetch_render: always`) тоже берётся из кэша без вызова драйвера

## ADDED Requirements

### Requirement: Браузерный провайдер поиска `browser`

Система SHALL поддерживать явный провайдер поиска `browser` (движок только `bing`): один браузер Playwright/Chromium и один контекст на вызов (локаль `ru-RU`, viewport 1366×768, UA по умолчанию Chromium — константы кода), закрытие в `finally`; пул контекстов/браузеров и `web.fallback: browser` MUST NOT делаться. Playwright MUST быть optional extra `browser` и импортироваться лениво (верхний уровень `web/browser.py` MUST NOT импортировать `playwright`), без автоскачивания Chromium; при отсутствии пакета MUST возвращаться `WebError` с текстом «для браузерного провайдера нужен playwright: установите extra browser (pip install 'prokop[browser]') и playwright install chromium». Стартовый URL MUST собираться подстановкой `quote_plus(query)` в `web.browser.search_url` (или `https://www.bing.com/search?q={query}`) и MUST проверяться `BrowserGuard` до вызова драйвера; после рендера финальный `page.url` MUST проверяться повторно. Навигация SHALL ждать `domcontentloaded`, затем селектор `#b_results` (таймаут `min(timeout_ms, 5000)`, ошибки ожидания подавляются). Выдача SHALL разбираться в список `{title, url, snippet, published_at}`: элементы `li` с классом-токеном `b_algo`, заголовок/URL — первый `h2 a`, сниппет — первый `p` внутри `li`, `published_at=""`, пробелы схлопываются; редиректы `bing.com/ck/a?...&u=a1<base64url>` MUST раскрываться в целевой URL (битый/пустой `u` → результат отбрасывается); в результаты MUST попадать только валидные `http/https` URL (через `validate_url`), остальные отбрасываются. Пустой запрос/некорректный `limit` MUST давать ошибки как у `search_http` («поиск: пустой запрос», «поиск: limit должен …»); пустая выдача MUST давать `WebError("поиск: пустой результат")`; число результатов MUST ограничиваться `min(limit, max_results)`. Вся операция MUST быть ограничена `asyncio.wait_for(..., timeout=web.browser.timeout_s)`; таймаут MUST давать `WebError("таймаут браузера (<X>с)")`. Ошибки Playwright MUST выходить наружу только маскированными, без query и тела страницы («браузер: не удалось открыть страницу», «браузер: ошибка рендера»); прочие исключения драйвера — «поиск: ошибка браузера». HTML из браузера MUST обрезаться до `MAX_BROWSER_HTML_CHARS = 2 000 000` символов с флагом `truncated=true`. Провайдер MUST быть подключён к `WebSession`/инструменту `web_search` без изменения имён инструментов, `TOOLSET="web"` и схем: при `provider == "browser"` `WebSession.search` вызывает `search_browser` (если `search_func` не задан явно), `browser_driver` инъектируется через `configure_web_tools(..., browser_driver=...)`, а `WebError` превращается в JSON `{"error": ...}` без исключений наружу; `web.enabled: false` MUST возвращать ошибку и MUST NOT вызывать драйвер.

#### Scenario: Поиск через браузер и разбор выдачи Bing
- **WHEN** `provider: browser` и запрос непустой, драйвер вернул HTML с `li.b_algo` (прямые ссылки и `bing.com/ck/a?...&u=a1...`)
- **THEN** драйвер вызван с URL `https://www.bing.com/search?q=<quote_plus(query)>` и `wait_selector="#b_results"`, результат — список `{title, url, snippet, published_at}`, `ck/a` раскрыт в целевой URL

#### Scenario: Невалидные ссылки и пустая выдача
- **WHEN** в выдаче Bing только `javascript:`, `ftp:`, невалидные `ck/a` или нет `li.b_algo`
- **THEN** такие ссылки отброшены; если валидных результатов нет — `WebError("поиск: пустой результат")`

#### Scenario: Лимит результатов
- **WHEN** `max_results=3`, драйвер вернул 4 результата; запрошены `limit=None`, `limit=2`, `limit=10`
- **THEN** возвращается 3, 2 и 3 результата соответственно; `limit` вне 1..10 / не целое → ошибка «поиск: limit должен …» без вызова драйвера

#### Scenario: Кастомный шаблон поиска
- **WHEN** `web.browser.search_url: "https://search.example.org/find?q={query}"`
- **THEN** драйвер вызывается с `https://search.example.org/find?q=<quote_plus(query)>`

#### Scenario: Таймаут браузера
- **WHEN** рендер не завершился за `web.browser.timeout_s`
- **THEN** возвращается `WebError("таймаут браузера (<X>с)")`, браузер и контекст закрываются в `finally`

#### Scenario: Playwright не установлен
- **WHEN** `provider: browser`, пакет `playwright` недоступен (ленивый импорт даёт `ImportError`)
- **THEN** возвращается `WebError` «для браузерного провайдера нужен playwright: установите extra browser (pip install 'prokop[browser]') и playwright install chromium», текст запроса в сообщение не попадает

#### Scenario: Вызов через инструмент web_search
- **WHEN** `web.enabled: true`, `provider: browser`, драйвер передан через `configure_web_tools`, вызван `handle_web_search("запрос", limit)`
- **THEN** ответ — JSON-массив `[{title, url, snippet, published_at}]` (эффективный лимит `min(limit, max_results)`), драйвер вызван с `wait_selector="#b_results"` и `config=web.browser`; при ошибке драйвера/пустой выдаче — JSON `{"error": ...}`; при `web.enabled: false` — ошибка «веб-инструменты выключены (web.enabled: false)» без вызова драйвера

### Requirement: JS-рендер `web_fetch` (`fetch_render`)

Система SHALL поддерживать режим `web.fetch_render` (`off|fallback|always`, по умолчанию `off`): `off` — `web_fetch` использует только HTTP-путь `fetch_http` (поведение 0.16.0 без изменений); `always` — сразу браузерный рендер `render_browser` без HTTP-вызова; `fallback` — сначала `fetch_http`, и только если HTTP-ответ успешен и `len(text.strip()) < RENDER_FALLBACK_MIN_CHARS (200)`, выполняется рендер браузером, иначе возвращается HTTP-результат. В режиме `fallback` ошибки HTTP-пути (`WebError`/`WebBlockedError`: SSRF, HTTP 4xx/5xx, таймаут, неподдерживаемый content-type) MUST пробрасываться без фолбэка. `render_browser` SHALL проверять стартовый и финальный URL через `BrowserGuard`, ждать `domcontentloaded` + `networkidle` (таймаут `min(timeout_ms, 5000)`, ошибки подавляются), очищать HTML через `extract_text` до `max_chars` (потолок `web.max_fetch_chars`, ошибки «fetch: max_chars …») и возвращать `{"url", "title", "text", "truncated"}`, где `truncated = extracted.truncated OR page.truncated`. При отсутствии Playwright в браузерном пути MUST возвращаться `WebError` с текстом «для JS-рендера нужен playwright: установите extra browser (pip install 'prokop[browser]') и playwright install chromium». Неизвестный режим `fetch_render` в собранной вручную конфигурации MUST давать `WebError("fetch: неизвестный режим fetch_render")`. Ошибки драйвера MUST маскироваться («fetch: ошибка браузера»), таймаут — «таймаут браузера (<X>с)». Инструмент `web_fetch` (`WebSession.fetch`) MUST при `fetch_render == "off"` использовать `fetch_http`, а при `fallback`/`always` — `fetch_page` (если `fetch_func` не задан явно), возвращая тот же JSON-контракт `{"title", "text", "url", "truncated"}` или `{"error": ...}`; эффективный `max_chars` — `min(max_chars, web.max_fetch_chars)`.

#### Scenario: Режим off
- **WHEN** `fetch_render: off` и страница отдаёт короткий HTML
- **THEN** результат совпадает с `fetch_http`, драйвер браузера не вызывается

#### Scenario: Fallback при коротком HTTP-ответе
- **WHEN** `fetch_render: fallback`, HTTP вернул страницу с очищенным текстом короче 200 символов
- **THEN** HTTP-запрос выполняется, затем вызывается рендер браузером (`wait_selector=None`), результат берётся из `render_browser` (итоговый URL, title, text, truncated)

#### Scenario: Fallback при достаточном тексте
- **WHEN** `fetch_render: fallback`, HTTP вернул страницу с очищенным текстом 200 и более символов
- **THEN** возвращается HTTP-результат, браузер не вызывается

#### Scenario: Ошибка HTTP-пути без фолбэка
- **WHEN** `fetch_render: fallback`, а `fetch_http` дал ошибку (HTTP 500, `application/pdf`, таймаут чтения, SSRF-блокировка литерала или DNS→приватный)
- **THEN** ошибка `WebError`/`WebBlockedError` пробрасывается, рендер браузером не запускается

#### Scenario: Режим always
- **WHEN** `fetch_render: always`
- **THEN** HTTP-запрос не выполняется, сразу вызывается `render_browser`; результат — `{"url", "title", "text", "truncated"}`

#### Scenario: Обрезка и флаг truncated
- **WHEN** очищенный текст длиннее `max_chars` (или `web.max_fetch_chars`), либо драйвер вернул `truncated=true`
- **THEN** `text` не длиннее лимита, `truncated=true`

#### Scenario: Playwright не установлен для JS-рендера
- **WHEN** `fetch_render: always` (или `fallback` после короткого HTTP-ответа), пакет `playwright` недоступен
- **THEN** возвращается `WebError` «для JS-рендера нужен playwright: установите extra browser (pip install 'prokop[browser]') и playwright install chromium»; в `fallback` с длинным HTTP-ответом playwright не требуется

#### Scenario: Вызов через инструмент web_fetch
- **WHEN** `fetch_render: always` (или `fallback`), драйвер передан через `configure_web_tools`, вызван `handle_web_fetch(url, max_chars)`
- **THEN** ответ — JSON `{"title", "text", "url", "truncated"}` с финальным URL рендера; при `always` HTTP-запрос не выполняется; при `off` драйвер не вызывается; при ошибке — JSON `{"error": ...}` без исключений наружу; при `web.enabled: false` — ошибка без вызова драйвера

### Requirement: SSRF-безопасность браузерного пути

Система SHALL распространять SSRF-правила на браузерный путь. `BrowserGuard.check_url(url)` MUST выполнять `validate_url` и `check_public_host` с инъектируемым резолвером (только `http/https`, без `user:pass@`, порт 1..65535, публичные IP литерала/DNS, `localhost`/`.localhost`, ошибка или пустой резолвер — `WebBlockedError`); `BrowserGuard.is_allowed(url)` MUST возвращать `False` без исключения для не-строки, не-http(s) схемы и непубличного хоста. Стартовый URL `search_browser`/`render_browser` (включая `file://`, `javascript:`, `ftp:`, `chrome://`, `127.0.0.1`, DNS→приватный) MUST блокироваться `WebBlockedError` до вызова драйвера (HTTP-запрос и драйвер не вызываются). Финальный `page.url` после рендера MUST проверяться повторно; приватный финальный URL — `WebBlockedError`. Каждый запрос страницы (навигация, редиректы, субресурсы) SHALL проходить route-хендлер `page.route("**/*", guard.handle_route)`: ресурсы типов `image`, `media`, `font` MUST абортироваться без загрузки (без фиксации причины); для остальных `is_allowed` → `continue_()`, иначе `abort()` и фиксация первой причины в `blocked_reason`. Блокировка навигации или субресурса на приватный/неразрешённый адрес MUST давать `WebBlockedError` по зафиксированной причине (в том числе если `goto` упал из-за аборта навигации). Флага отключения блокировок MUST NOT существовать.

#### Scenario: Приватный стартовый URL и схемы
- **WHEN** стартовый URL — `http://127.0.0.1/...`, хост резолвится в `10.0.0.5`, `file:///etc/passwd`, `javascript:alert(1)` или `chrome://settings`
- **THEN** возвращается `WebBlockedError`, драйвер браузера не вызывается (браузер не запускается)

#### Scenario: Финальный URL стал приватным
- **WHEN** драйвер вернул `page.url` = `http://127.0.0.1/admin` или хост, резолвящийся в приватный IP
- **THEN** возвращается `WebBlockedError`, результаты не возвращаются

#### Scenario: Приватный субресурс в route-хендлере
- **WHEN** страница запрашивает скрипт/xhr/document с `http://10.0.0.1/...` или с хоста, резолвящегося в приватный адрес
- **THEN** запрос абортируется (`route.abort()`), причина фиксируется, рендер завершается `WebBlockedError`

#### Scenario: Публичные субресурсы и блокируемые типы
- **WHEN** страница запрашивает публичные document/script/xhr/stylesheet, а также `image`/`media`/`font` (в т.ч. с публичного или приватного адреса)
- **THEN** публичные запросы продолжаются (`route.continue_()`), `image`/`media`/`font` абортируются без фиксации причины и без `WebBlockedError`

#### Scenario: Ошибки Playwright без утечек
- **WHEN** `goto`/запуск/получение контента завершились ошибкой Playwright
- **THEN** наружу выходит `WebError` с фиксированным текстом («браузер: не удалось открыть страницу» / «браузер: ошибка рендера») без query, URL-параметров и тела страницы
