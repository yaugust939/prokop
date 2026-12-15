# cli (delta)

Чек `веб` в `doctor` проверяет готовность браузерного пути (наличие пакета `playwright`), когда задействован провайдер `browser` или JS-рендер `web.fetch_render`. Остальные чеки и коды возврата не меняются.

## MODIFIED Requirements

### Requirement: Чеки `веб` и `документы` в `doctor`

`prokop doctor [--json]` SHALL содержать чеки `веб` и `документы`, не обращающиеся к сети. Чек `веб` при выключенном контуре (`web.enabled: false` или секции нет) MUST возвращать `ok: true` с текстом «выключен»; при включённом — валидировать секцию `web` (провайдер, обязательные `base_url`/`api_key_env`, диапазоны) и при `ConfigError` давать предупреждение с текстом ошибки. Для `brave`/`serpapi` чек MUST проверять переменную окружения ключа (имя из `api_key_env`) в окружении команды. Если `web.enabled: true` и задействован браузер (`provider == "browser"` или `fetch_render != "off"`), чек MUST проверять наличие пакета `playwright` через `importlib.util.find_spec` (без импорта пакета, запуска браузера и сетевых запросов): при наличии — добавлять в summary `; браузер: playwright` (и `; JS-рендер: <режим>`, если `fetch_render != "off"`) с `ok: true`; при отсутствии — предупреждение с подсказкой `pip install 'prokop[browser]'` и `playwright install chromium` и `ok: false`. Когда браузер не задействован (`provider != "browser"` и `fetch_render == "off"`) или веб выключен, текст и `ok` чека MUST NOT меняться, а проверка `playwright` MUST NOT выполняться. Чек `документы` SHALL проверять доступность extra `docs` для PDF/DOCX (наличие `reportlab`/`python-docx`) и наличие TTF-шрифта с кириллицей (автопоиск или `documents.font_path`): без extra/шрифта — предупреждение с подсказкой (`pip install 'prokop[docs]'`, `documents.font_path`), сеть MUST NOT использоваться. Ошибки конфигурации из `build_turn_tools` в `doctor`/ходе MUST давать сообщение «ошибка конфигурации» и код 1, а не тихий пустой тулбелт. Код возврата `doctor` при предупреждении чека `веб`/`документы` остаётся `0`.

#### Scenario: Веб выключен
- **WHEN** секция `web` отсутствует или `web.enabled: false` (в том числе с `provider: browser`/`fetch_render: always`) и выполнено `prokop doctor --json`
- **THEN** в `checks` есть `{"check": "веб", "ok": true}` с текстом «выключен (web.enabled: false)», `playwright` не проверяется, сетевых запросов нет

#### Scenario: Кривая конфигурация веба
- **WHEN** `web.enabled: true`, `provider: brave` без `api_key_env` или `provider: browser` с `browser.engine: google`
- **THEN** чек `веб` не `ok` и содержит текст `ConfigError` (`web.api_key_env: ...` / `web.browser.engine: ...`), проверка `playwright` не выполняется

#### Scenario: Браузерный провайдер с playwright
- **WHEN** `web.enabled: true`, `provider: browser` (или `provider: ddg` с `fetch_render: fallback|always`), пакет `playwright` доступен
- **THEN** чек `веб` `ok: true`, detail содержит `; браузер: playwright` (для `fetch_render != "off"` — `; JS-рендер: <режим>`), команда возвращает код 0

#### Scenario: Браузерный путь без playwright
- **WHEN** `web.enabled: true`, `provider: browser` или `fetch_render != "off"`, пакет `playwright` недоступен
- **THEN** чек `веб` `ok: false`, detail — предупреждение с `pip install 'prokop[browser]'` и `playwright install chromium` и сводкой конфигурации, в текстовом выводе строка `-- веб: предупреждение: ...`, код возврата 0

#### Scenario: Браузер не задействован
- **WHEN** `web.enabled: true`, `provider: ddg`, `fetch_render: off` (включая `playwright` отсутствующий)
- **THEN** чек `веб` `ok: true` и его detail совпадает с текстом 0.16.0 (без `браузер: playwright` и `JS-рендер`), проверка `playwright` не вызывается

#### Scenario: Документы без extra или шрифта
- **WHEN** `reportlab`/`python-docx` недоступны или TTF-шрифт с кириллицей не найден
- **THEN** чек `документы` содержит предупреждение с подсказкой установить extra `docs` или задать `documents.font_path`
