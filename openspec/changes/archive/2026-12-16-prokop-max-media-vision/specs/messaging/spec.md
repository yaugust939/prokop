# messaging (delta)

Волна 0.20.0 исправляет приём входящих вложений MAX: адаптер предпочитает
временный URL из Update, скачивает вложение только с хостов MAX/CDN и не
отправляет токен бота на чужой хост.

## ADDED Requirements

### Requirement: Вложение входящего сообщения MAX

При нормализации входящего сообщения MAX адаптер SHALL для каждого вложения
известного типа брать идентификатор для скачивания из `payload.url`
(временная прямая ссылка из Update) и использовать `payload.token` только
как fallback, если URL отсутствует. Существующее отображение типов вложений
(`image` → `PHOTO`, `video` → `VIDEO`, `audio` → `AUDIO`, `file` →
`DOCUMENT`, `sticker` → `STICKER`) и порядок вложений MUST сохраняться.

#### Scenario: URL и токен в одном вложении
- **WHEN** сообщение MAX содержит вложение `image` с `payload.url` и `payload.token`
- **THEN** `attachments` события содержит URL, а не токен, а тип события — `PHOTO`

#### Scenario: Только токен
- **WHEN** сообщение MAX содержит вложение `image` только с `payload.token`
- **THEN** `attachments` события содержит токен (прежнее поведение)

### Requirement: Скачивание входящего вложения MAX

`MaxAdapter.fetch_attachment(attachment)` SHALL скачивать входящее вложение по
URL из Update (`http`/`https`) и возвращать `FetchedAttachment(data, filename,
content_type)`. Запрос MUST выполняться только для хостов MAX и его CDN:
`platform-api2.max.ru`, `platform-api.max.ru`, `max.ru`, `oneme.ru`,
`okcdn.ru` и их поддоменов. Заголовок `Authorization` с токеном бота SHALL
отправляться только на эти хосты; чужой хост, похожий хост
(`max.ru.evil.example`), литеральный IP, не-HTTP(S) схема и голый токен без
URL MUST отклоняться до сетевого запроса и давать `None` с предупреждением.
Размер вложения ограничен `MAX_ATTACHMENT_BYTES = 20 MiB`: превышение MUST
определяться по заголовку `content-length` до чтения и по факту накопления
потоковых чанков. Имя файла SHALL браться из пути URL, а при пустом пути —
как `attachment.<ext>` по `content-type` (`image/jpeg` → `jpg`, `image/png` →
`png`, иначе `bin`). Любой сбой — HTTP-статус не 200, сетевая ошибка,
исключение, таймаут, превышение лимита — MUST возвращать `None` и писать
предупреждение только со статусом/типом ошибки и хостом: токен бота, query
URL и содержимое изображения MUST NOT попадать в логи. `CancelledError` MUST
пробрасываться наружу.

#### Scenario: Успешное скачивание с MAX-хоста
- **WHEN** `fetch_attachment(url)` вызван с URL на `platform-api2.max.ru` или поддомен `okcdn.ru`
- **THEN** возвращается `FetchedAttachment` с байтами, именем из пути URL и `content_type`, а запрос несёт заголовок `Authorization` с токеном

#### Scenario: Чужой хост
- **WHEN** URL вложения ведёт на чужой хост (`evil.example`) или похожий домен
- **THEN** возвращается `None`, сетевой запрос не отправляется, `Authorization` никуда не уходит, токен и query URL не попадают в лог

#### Scenario: Превышение лимита
- **WHEN** размер вложения больше `MAX_ATTACHMENT_BYTES` по `content-length` или по потоку чанков
- **THEN** возвращается `None` с предупреждением без токена и лишних байтов

#### Scenario: HTTP-ошибка или сетевой сбой
- **WHEN** платформа отвечает 403 или запрос падает сетевой ошибкой
- **THEN** возвращается `None`, в предупреждении есть статус или тип ошибки, но нет токена, query URL и тела ответа

#### Scenario: Голый токен вместо URL
- **WHEN** `fetch_attachment` вызван с opaque-токеном без схемы `http(s)`
- **THEN** возвращается `None` с предупреждением «нужен URL вложения из Update», сетевой запрос не отправляется
