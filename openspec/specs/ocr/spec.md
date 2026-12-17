# ocr Specification

## Purpose
TBD - created by archiving change prokop-ocr. Update Purpose after archive.
## Requirements
### Requirement: Конфигурация OCR (секция `ocr`)

`Config` SHALL иметь поле `ocr: dict[str, Any]` (по умолчанию `{}`) и
`Config.from_dict` MUST сохранять `data.get("ocr")`; отсутствующая или пустая
секция даёт `{}`, а не-словарь MUST давать `ConfigError`. Функция
`ocr_config_from_dict(data)` SHALL строго разбирать секцию в frozen dataclass
`OcrConfig`: не-словарь, неизвестный ключ (включая `api_key`), неверный тип
или значение вне диапазона MUST давать `ConfigError` с префиксом
`ocr.<key>:`; `None` даёт значения по умолчанию. Поля и значения по
умолчанию: `enabled=false`, `provider="deepseek"` (иной провайдер →
`ConfigError`), `api_key_env="DEEPSEEK_API_KEY"` (непустая строка без
пробелов), `base_url="https://api.deepseek.com/v1"` (http/https, без
учётных данных), `timeout_s=180.0` (10..3600), `max_chars=12000`
(200..200000), `purpose="text_recognition"` (`text_recognition` |
`rich_layout_recognition`), `fallback_vision=true`, `min_text_chars=20`
(0..100000), `max_file_bytes=104857600` (1 MiB..100 MiB). Ключ API в конфиге
не хранится; `OcrConfig.to_dict()` SHALL возвращать словарь полей.

#### Scenario: Секция отсутствует

- **WHEN** в конфигурации нет секции `ocr`
- **THEN** `Config.ocr == {}`, а `ocr_config_from_dict` возвращает дефолты с `enabled=false` и `fallback_vision=true`

#### Scenario: Неизвестный ключ или ключ API

- **WHEN** в секции `ocr` задан неизвестный ключ или `api_key`
- **THEN** разбор даёт `ConfigError` с именем `ocr.<key>` (для `api_key` — указание задать `ocr.api_key_env`)

#### Scenario: Полный разбор и границы

- **WHEN** заданы все поля секции `ocr` в допустимых диапазонах
- **THEN** `OcrConfig` содержит эти значения, а выход за диапазон/неверный тип даёт `ConfigError`

### Requirement: Движок DeepSeek OCR API

Движок `DeepSeekOcrEngine` SHALL отправлять `POST {base_url}/tools/ocr` с
`multipart/form-data` (параметры `base_url`, `api_key`, `api_key_env`,
`timeout`, `purpose`, `max_chars`, `max_file_bytes`, `client`, `retries`,
`sleep`): поле `file` (безопасное
имя файла, данные, content-type из аргумента или по расширению) и `purpose`
(оба обязательны), заголовок `Authorization: Bearer <key>`, где ключ берётся
из аргумента или переменной окружения `api_key_env`. Ответ 200 SHALL
разбираться из JSON (допускаются ведущие переводы строк): `pages[].text`
склеиваются через `\n\n`, `page_count` берётся из ответа (иначе число
страниц), `id` — из ответа; при `purpose == "rich_layout_recognition"` к
страницам и итогу MUST применяться `strip_layout_tokens`. Пустой текст MUST
давать `None`. Если длина текста больше `max_chars`, результат MUST
обрезаться до `max_chars` с `…` в конце и флагом `truncated=true`. Пустые
данные или размер больше `max_file_bytes`, отсутствие ключа или неизвестный
`purpose` MUST давать `None` без HTTP-запроса.

#### Scenario: Успешное распознавание

- **WHEN** API вернул 200 с ведущими `\n` и страницами `["Первая", "Вторая"]`
- **THEN** результат содержит `text="Первая\n\nВторая"`, `page_count=2`, `purpose`, `id`, а запрос содержит `file` и `purpose` и `Authorization: Bearer <key>`

#### Scenario: Лимиты файла и ключа

- **WHEN** данные пусты, файл больше `max_file_bytes` или ключ не задан
- **THEN** движок возвращает `None`, пишет предупреждение без содержимого и не делает HTTP-запрос

#### Scenario: Обрезка по `max_chars`

- **WHEN** распознанный текст длиннее `max_chars`
- **THEN** `OcrResult.text` имеет длину не больше `max_chars`, оканчивается на `…`, а `truncated=true`

### Requirement: Ошибки, ретраи и приватность OCR

Движок SHALL повторять запрос только при транзиентных сбоях: HTTP
429/500/503/504, сетевые ошибки/таймаут и транзиентные сообщения `error` в
теле 200 (`The OCR service is temporarily unavailable`, `Internal Server
Error`, `gateway_timeout_error`), с backoff (по умолчанию 1.0, 3.0 с через
инжектируемый `sleep`). HTTP 400/402/408/413 и прочие нетранзиентные ответы,
а также сообщения `OCR did not finish in time/within` MUST НЕ повторяться.
После исчерпания попыток или при нетранзиентной ошибке движок MUST вернуть
`None` с предупреждением; `CancelledError` MUST пробрасываться. В логи MUST
попадать только статус/код/тип/класс ошибки и безопасное сообщение (ключ
маскируется, длина ограничена); ключ API, байты файла, сырое тело ответа и
текст страниц MUST NOT логироваться. `strip_layout_tokens` SHALL удалять
`<|ref|>…<|/ref|>` (оставляя текст), блоки `<|box|>…<|/box|>` и оставшиеся
`<|...|>`-теги, не затрагивая обычный текст с угловыми скобками и строки
таблиц. `aclose()` SHALL закрывать HTTP-клиент только если движок создал его
сам.

#### Scenario: Транзиентная ошибка и повтор

- **WHEN** API ответил 503 или 429, а следующая попытка успешна
- **THEN** движок повторяет запрос и возвращает результат

#### Scenario: Нетранзиентная ошибка без повтора

- **WHEN** API вернул 400/402/408/413 или 200 с `error` про формат/баланс/незавершённое распознавание
- **THEN** движок делает один запрос и возвращает `None`

#### Scenario: Ошибка внутри 200

- **WHEN** API вернул 200 с полем `error` и сообщением `temporarily unavailable`
- **THEN** движок повторяет запрос; при нерешаемом сообщении — не повторяет и возвращает `None`

#### Scenario: Ключ и содержимое не в логах

- **WHEN** запрос завершился HTTP-ошибкой, сетевым сбоем или `error` в теле 200, а ключ и файл заданы
- **THEN** в логе есть статус/класс/код ошибки, но нет ключа, байтов файла и текста страниц

#### Scenario: Отмена и закрытие клиента

- **WHEN** запрос отменён (`CancelledError`) или вызван `aclose()`
- **THEN** отмена пробрасывается без ретрая, а `aclose()` закрывает только собственный клиент движка

#### Scenario: Очистка разметки rich_layout

- **WHEN** текст содержит `<|ref|>Заголовок<|/ref|><|box|>[[52, 40, 948, 96]]<|/box|>`
- **THEN** `strip_layout_tokens` возвращает `Заголовок` без тегов и координат, сохраняя обычные угловые скобки и таблицы

### Requirement: Усечение страниц по max_chars

`DeepSeekOcrEngine` SHALL усекать не только `OcrResult.text`, но и
`OcrResult.pages` при длине распознанного текста больше `max_chars`: склейка
страниц через `\n\n` MUST иметь длину не больше `max_chars`, полные
страницы сохраняются, пока хватает места, следующая обрезается с `…`,
оставшиеся отбрасываются; `truncated` MUST быть `true`. Функция
`truncate_pages(pages, limit)` SHALL быть доступна из `prokop.ocr`.
Инструмент `ocr_recognize` для усечённого результата MUST применять то же
ограничение к `pages`, если их склейка длиннее запрошенного `max_chars`
(страницы реального движка уже усечены).

#### Scenario: Многостраничный ответ не влезает в лимит

- **WHEN** API вернул страницы `["а"*80, "б"*80, "в"*80]`, а `max_chars=200`
- **THEN** `truncated=true`, `text` не длиннее 200, `pages` содержит три элементы, последний оканчивается на `…`, склейка `pages` через `\n\n` не длиннее 200

#### Scenario: Инструмент ограничивает pages

- **WHEN** `ocr_recognize` получил `truncated=true`, а склейка `pages` длиннее `max_chars` аргумента
- **THEN** в JSON-ответе `pages` усечены так, что склейка не длиннее `max_chars`, последняя страница оканчивается на `…`

