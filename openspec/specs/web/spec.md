# web Specification

## Purpose
TBD - created by archiving change prokop-web-documents. Update Purpose after archive.
## Requirements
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

### Requirement: SSRF-защита и валидация URL

Система SHALL проверять каждый URL чтения страницы: разрешены только схемы `http` и `https`; учётные данные `user:pass@` в адресе MUST быть запрещены; порт MUST быть в диапазоне 1..65535; хост MUST быть непустым и без пробелов/управляющих символов. Хост MUST разрешаться (инъектируемый резолвер, по умолчанию `socket.getaddrinfo`), и **все** полученные IP-адреса MUST быть публичными; любой приватный или служебный адрес — `WebBlockedError`. Блокироваться MUST: флаги `ipaddress` (`is_private`, `is_loopback`, `is_link_local`, `is_multicast`, `is_reserved`, `is_unspecified`) и сети `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `127.0.0.0/8`, `169.254.0.0/16`, `172.16.0.0/12`, `192.0.0.0/24`, `192.0.2.0/24`, `192.168.0.0/16`, `198.18.0.0/15`, `198.51.100.0/24`, `203.0.113.0/24`, `224.0.0.0/4`, `240.0.0.0/4`, `::1/128`, `::/128`, `fc00::/7`, `fe80::/10`, `ff00::/8`, `2001:db8::/32`; IPv4-mapped IPv6 (`::ffff:127.0.0.1`) MUST проверяться как IPv4. `localhost`/`.localhost`, приватные IP-литералы, ошибка или пустой ответ резолвера MUST блокироваться без сетевого запроса. При чтении страницы MUST использоваться `follow_redirects=False`, `trust_env=False`, не более 3 ручных редиректов с повторными `validate_url` и `check_public_host` на каждом хопе; подключение MUST использовать проверенный (pinned) IP-адрес, а не повторный DNS-резолв. Флага `allow_private` или иного отключения блокировки MUST NOT существовать.

#### Scenario: Приватные адреса и недопустимые схемы
- **WHEN** запрошены `http://127.0.0.1/`, `http://10.0.0.1/`, `http://192.168.1.1/`, `http://[::1]/`, `http://169.254.169.254/latest/meta-data`, `http://100.64.0.1/`, `file:///etc/passwd`, `ftp://example.com/file` или `http://user:pass@example.com/`
- **THEN** возвращается `WebBlockedError` (в инструменте — JSON `{"error": ...}`), сетевой запрос не выполняется

#### Scenario: DNS разрешается в приватный адрес
- **WHEN** хост `evil.example` разрешается в `10.0.0.5` или в смесь публичного и `192.168.1.10`
- **THEN** запрос блокируется `WebBlockedError` до HTTP-вызова

#### Scenario: Редирект на приватный адрес
- **WHEN** публичный URL отвечает `302 Location: http://127.0.0.1/admin` или редиректом на домен, резолвящийся в приватный IP
- **THEN** второй хоп блокируется `WebBlockedError`, запрос к приватному адресу не уходит

#### Scenario: Цепочка публичных редиректов и лимит хопов
- **WHEN** публичный URL делает до 3 редиректов (включая относительный `Location`) на публичные адреса
- **THEN** чтение следует цепочке и возвращает итоговый URL; при 4-м редиректе возвращается ошибка о слишком большом числе редиректов

### Requirement: Ограничения чтения страницы

Система SHALL принимать при чтении только типы содержимого `text/html`, `text/xhtml`, `application/xhtml+xml`, `text/plain` (параметры `charset` допустимы); иной тип (например `application/pdf`) MUST давать `WebError` с указанием типа без тела ответа. Тело MUST читаться потоково до `max_fetch_bytes` (обрыв чтения и флаг `truncated=true`), декодироваться в порядке: charset из заголовка `Content-Type` → meta-sniff (`<meta charset>`/`content`/`<?xml encoding>`) → `utf-8`, с `errors="replace"`. HTML MUST очищаться от `script/style/noscript/nav/header/footer/aside/form/svg/template/iframe`, блочные теги MUST давать переводы строк, пробелы схлопываться, HTML-сущности декодироваться, `<title>` извлекаться; текст MUST обрезаться до `max_fetch_chars` (флаг `truncated`). Таймаут MUST быть общим дедлайном `timeout_s` на весь вызов `fetch_http` (все редиректы и потоковое чтение) и давать ошибку «таймаут чтения (<X>с)»; ответ HTTP ≥ 400 MUST давать ошибку «HTTP <code> для <host>». Сообщения ошибок MUST NOT содержать текст запроса, тело страницы, URL с секретами или значения ключей.

#### Scenario: Успешное чтение HTML
- **WHEN** страница `text/html; charset=utf-8` содержит заголовок, текст, `<script>` и `<nav>`
- **THEN** результат содержит `title`, очищенный `text` без скриптов и навигации, `url`, `truncated=false`

#### Scenario: Кодировка из заголовка и meta-sniff
- **WHEN** страница в `windows-1251` объявлена charset в `Content-Type` или в `<meta charset="windows-1251">`
- **THEN** кириллица декодируется корректно; при невалидном charset используется meta-sniff или `utf-8` с заменой символов

#### Scenario: Неподдерживаемый тип содержимого
- **WHEN** сервер отвечает `application/pdf`
- **THEN** возвращается ошибка «неподдерживаемый тип содержимого application/pdf», тело в ошибку не попадает

#### Scenario: Обрезка по байтам и символам
- **WHEN** ответ превышает `max_fetch_bytes` или очищенный текст превышает `max_fetch_chars`
- **THEN** чтение обрывается, результат содержит `truncated=true` и не превышает лимит

#### Scenario: Таймаут и HTTP-ошибка
- **WHEN** сервер не ответил за `timeout_s` или вернул 500/429
- **THEN** возвращается ошибка «таймаут чтения (<X>с)» или «HTTP <code> для <host>» без утечки query/тела

### Requirement: Провайдеры поиска

Система SHALL поддерживать HTTP-провайдеры поиска: `ddg` (по умолчанию, HTML `https://html.duckduckgo.com/html/?q=...`, раскрытие редиректов `uddg`), `mojeek` (HTML-выдача), `searxng` (`{base_url}/search?q=...&format=json`), `brave` (JSON API, ключ в заголовке `X-Subscription-Token` из `os.environ[api_key_env]`) и `serpapi` (JSON API, ключ в параметре `api_key` из `os.environ[api_key_env]`). Провайдеры `brave`/`serpapi` MUST использоваться только при явном выборе и наличии переменной окружения; ключ MUST NOT попадать в URL `brave`, ошибки, логи или результат. Выдача MUST парситься в список объектов `{title, url, snippet, published_at}`; в результаты MUST попадать только абсолютные `http/https` URL. Число результатов MUST ограничиваться эффективным лимитом `min(limit, max_results)`, а размер HTTP-ответа поиска — потоковым лимитом `min(max_fetch_bytes, 2 000 000)` (превышение — ошибка «поиск: ответ провайдера превышает лимит N байт» без тела). Пустая выдача или битый HTML/JSON MUST давать понятную ошибку (`поиск не дал результатов: <provider>`, «некорректный JSON/ответ»), отсутствие переменной окружения — «не задана переменная окружения <ENV> для провайдера <provider>» без сетевого запроса. Таймаут поиска MUST давать «таймаут поиска (<X>с)»; HTTP ≥ 300 MUST давать «HTTP <code> для <host>».

#### Scenario: Поиск по умолчанию через DuckDuckGo
- **WHEN** `provider=ddg` и запрос непустой
- **THEN** выполняется GET к `html.duckduckgo.com/html/` с параметром `q`, результаты содержат `title/url/snippet/published_at`, редирект `//duckduckgo.com/l/?uddg=...` раскрыт в целевой URL

#### Scenario: Ключ из переменной окружения
- **WHEN** выбран `provider=brave`/`serpapi` и `api_key_env` задан в окружении
- **THEN** ключ передаётся из окружения (заголовок/параметр) и отсутствует в URL `brave`, ошибках и логах

#### Scenario: Переменная окружения не задана
- **WHEN** `api_key_env` не задана или пуста
- **THEN** возвращается ошибка «не задана переменная окружения <ENV> для провайдера <provider>», HTTP-запрос не выполняется

#### Scenario: Пустая выдача и битый ответ
- **WHEN** провайдер вернул пустую выдачу, битый HTML или невалидный JSON
- **THEN** возвращается ошибка «поиск не дал результатов: <provider>» или «некорректный JSON/ответ», исключение низкого уровня не выходит наружу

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

### Requirement: Лимит вызовов K и область хода

Система SHALL вести область текущего хода в `ContextVar`: `turn_id`, `session_id` и счётчик вызовов `calls`, с функциями привязки/сброса/чтения (`bind_turn_scope`/`reset_turn_scope`/`current_turn_scope`). `AgentTurn.run` и `AgentTurn.resume` MUST привязывать область хода и MUST сбрасывать её в `finally` (в том числе при исключении); после хода область MUST быть пустой. Число вызовов веб-инструментов на ход MUST ограничиваться `max_calls_per_turn` (K); счётчик MUST увеличиваться до обращения к кэшу (кэш-хиты тоже считаются); при `calls >= K` MUST возвращаться ошибка «лимит вызовов веб-инструментов на ход исчерпан (K=...)» без сетевого запроса и без расхода лимита. Новый ход MUST начинать счётчик с нуля. Вне привязанного хода лимит хода MUST NOT накапливаться между независимыми вызовами.

#### Scenario: K исчерпан с учётом кэш-хитов
- **WHEN** `max_calls_per_turn=2`, первый вызов сходил в сеть, второй попал в кэш, выполнен третий вызов
- **THEN** третий возвращает ошибку «лимит вызовов веб-инструментов на ход исчерпан (K=2)», новых HTTP-запросов нет

#### Scenario: Новый ход сбрасывает счётчик
- **WHEN** в ходе 1 лимит K исчерпан, затем привязана область нового хода
- **THEN** в ходе 2 вызов снова разрешён, счётчик начинается с нуля

#### Scenario: Сброс области хода после исключения
- **WHEN** `AgentTurn.run` или `resume` завершается исключением
- **THEN** `current_turn_scope()` возвращает `None`, предыдущая область не «протекает» в следующие вызовы

### Requirement: Приватность ошибок и логов веб-инструментов

Система SHALL возвращать ошибки инструментов `web_search`/`web_fetch` как JSON-объект `{"error": "..."}` без исключений наружу. Ключи API, текст поискового запроса, содержимое страниц и тела ответов MUST NOT попадать в сообщения ошибок и логи. Сообщения MUST маскироваться `mask_text`/скраббером известных секретов. Успешный вызов SHALL писать `log.info("web_search provider=... results=N cached=... ms=...")` и `log.info("web_fetch host=... chars=... truncated=... cached=... ms=...")`; ошибка — `log.warning` без содержимого.

#### Scenario: Ошибка провайдера без утечек
- **WHEN** `web_search` с `provider=brave` получает HTTP 500 при заданном ключе и запросе
- **THEN** результат — `{"error": "HTTP 500 для api.search.brave.com"}`, ключ и текст запроса отсутствуют в ответе и логах

#### Scenario: Лог чтения страницы
- **WHEN** `web_fetch` успешно прочитал страницу
- **THEN** в логе есть строка с хостом, числом символов, `truncated`, `cached` и временем, без заголовка/текста страницы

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

