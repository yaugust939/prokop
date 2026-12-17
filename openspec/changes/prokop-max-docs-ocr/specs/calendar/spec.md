# calendar (delta)

Волна 0.23.0 закрывает не-блокер 0.22.0: CalDAV-клиент проверяет origin
абсолютных `href`, полученных от сервера.

## ADDED Requirements

### Requirement: Origin-check абсолютных href CalDAV

`CalDavClient` SHALL принимать абсолютный `http(s)://` URL из ответа сервера
(principal, home, календарь, событие, путь создания/обновления/удаления)
только если его origin (scheme, host, port; порт по умолчанию 80/443)
совпадает с origin `calendar.base_url`. При несовпадении или некорректном
URL MUST подниматься `CalendarRuntimeError` с текстом
«CalDAV вернул URL чужого origin» до создания HTTP-клиента, получения
OAuth-токена и отправки запроса/заголовка `Authorization`; в сеть не должно
уйти ни одного запроса на чужой хост. Относительные `href` MUST
склеиваться с `base_url` как раньше. `calendars()` MUST отклонять ответ
PROPFIND, в котором `href` календаря является абсолютным URL чужого
origin, тем же исключением.

#### Scenario: Чужой абсолютный href в запросе

- **WHEN** клиент получает путь `https://evil.example/calends/1/events.ics` (или `http://caldav.example/...`, другой порт, поддомен-обманка)
- **THEN** поднимается `CalendarRuntimeError` «чужого origin», MockTransport не получает ни одного запроса, токен не используется

#### Scenario: Чужой href в списке календарей

- **WHEN** PROPFIND календарей вернул `<d:href>https://evil.example/calends/1/events-bad/</d:href>` с типом календаря
- **THEN** `calendars()` поднимает `CalendarRuntimeError`, единственный запрос ушёл на хост `calendar.base_url`, запросов на чужой хост нет

#### Scenario: Свой origin разрешён

- **WHEN** абсолютный URL совпадает по scheme/host/port с `calendar.base_url`
- **THEN** запрос выполняется с `Authorization: OAuth <token>` как для относительного пути
