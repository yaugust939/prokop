---
name: calendar
description: Яндекс.Календарь через CalDAV — список календарей, события за период, сегодня и неделя, создание, изменение и удаление событий (подтверждение confirm=true). Opt-in контур calendar с allow_write и кредами yandex_calendar.json или YANDEX_CALENDAR_CREDS.
metadata:
  prokop:
    origin: template
---

# Календарь: инструменты `cal_*` и `prokop calendar`

Навык читает и меняет события Яндекс.Календаря по CalDAV
(`https://caldav.yandex.ru`). Контур **выключен по умолчанию**
(`calendar.enabled: false`). Время событий — московское (MSK, UTC+3);
даты — `YYYY-MM-DD`, дата-время — `YYYY-MM-DD HH:MM`.

## Когда вызывать

- Пользователь спрашивает «что у меня сегодня / на неделе», «покажи
  события на дату», «найди событие про …».
- Нужно создать событие, перенести/изменить его или удалить (запись —
  только при `allow_write: true`, удаление — только с `confirm=true`).
- Нужно посмотреть подробности одного события по `uid`.

## Как вызывать

### Настройка (один раз)

```yaml
calendar:
  enabled: true
  provider: yandex              # yandex | yandex_calendar (то же самое)
  credentials_path: null        # null → YANDEX_CALENDAR_CREDS → <профиль>/secrets/yandex_calendar.json
  allow_write: false            # true нужно для create / update / delete
  base_url: https://caldav.yandex.ru
  token_url: https://oauth.yandex.ru/token
  timeout_s: 20.0
  default_days: 7
  max_events: 100
  max_description_chars: 4000
```

Путь к кредам: `calendar.credentials_path` → переменная окружения
`YANDEX_CALENDAR_CREDS` → `<профиль>/secrets/yandex_calendar.json`
(относительный путь — от профиля). Формат `yandex_calendar.json`:

```json
{
  "refresh_token": "***",
  "client_id": "***",
  "client_secret": "***",
  "access_token": "",
  "expires_at": 0,
  "home": "/calends/1/",
  "redirect_uri": "https://example.test/callback"
}
```

Токены в примере — заглушки `***`: значения живут только в файле кредов.
Access-токен обновляется автоматически через `refresh_token`; при отказе
нужна повторная авторизация в Яндекс.OAuth. При перезаписи файла прочие
ключи (`home`, `redirect_uri`) сохраняются.

### Инструменты модели (набор `calendar`, 8 штук)

| Инструмент | Аргументы | Ответ |
|---|---|---|
| `cal_calendars` | `{}` | `{calendars:[{id, name, color}], count}` |
| `cal_events` | `calendar?, date_from?, date_to?, query? ≤200, limit? 1..500, full? bool` | `{date_from, date_to, events, count, truncated, errors}` |
| `cal_event_get` | `uid` (обязателен) | `{event:{...поля, description, status, recurrence_id, href, etag}}` |
| `cal_today` | `{}` | форма `cal_events` за сегодня (все календари) |
| `cal_week` | `days?` 1..60 (по умолчанию 7) | форма `cal_events` от сегодня на `days` дней |
| `cal_create` | `calendar`, `summary`, `start` (обязательны), `end?, all_day?, description?, location?, url?, rrule?, reminders?[], uid?` | `{ok:true, event}` |
| `cal_update` | `uid` (обязателен), `summary?, start?, end?, all_day?, description?, location?, url?, rrule?, reminders?` — хотя бы одно поле | `{ok:true, event}` |
| `cal_delete` | `uid` (обязателен), `confirm?` bool (по умолчанию false) | `{ok:true, deleted:true, uid, calendar}` |

Примеры вызова:

```json
{
  "calendar": "Работа",
  "date_from": "2026-12-17",
  "date_to": "2026-12-24",
  "query": "встреча",
  "limit": 20
}
```

```json
{
  "calendar": "events-abc",
  "summary": "Встреча с клиентом",
  "start": "2026-12-18 10:00",
  "end": "2026-12-18 11:00",
  "location": "Офис",
  "reminders": [15]
}
```

```json
{
  "uid": "0123456789abcdef0123456789abcdef@prokop.local",
  "summary": "Перенесена на 11:00",
  "start": "2026-12-18 11:00",
  "end": "2026-12-18 12:00"
}
```

```json
{
  "uid": "0123456789abcdef0123456789abcdef@prokop.local",
  "confirm": true
}
```

- `full=true` добавляет `description` (обрезается до
  `max_description_chars`) и `description_truncated`.
- Напоминания `reminders` — минуты до начала (0..43200, не более 5).
- `all_day=true` — событие на весь день: `start`/`end` — даты
  `YYYY-MM-DD`, `end` — исключающая дата (по умолчанию +1 день).
- Ошибка — JSON `{"error": "cal_<…>: …"}` без исключений наружу и без
  токенов.

### Командная строка — `prokop calendar`

```bash
prokop calendar list   [--json]
prokop calendar events [--calendar C] [--from YYYY-MM-DD] [--to YYYY-MM-DD] \
                       [--query Q] [--limit N] [--full] [--json]
prokop calendar today  [--json]
prokop calendar week   [--days N] [--json]
prokop calendar create --calendar C --summary S --start DT [--end DT] \
                       [--all-day] [--description D] [--location L] [--url U] \
                       [--rrule R] [--remind MIN ...] [--uid UID] [--json]
prokop calendar update UID [--summary S] [--start DT] [--end DT] \
                       [--all-day|--no-all-day] [--description D] [--location L] \
                       [--url U] [--rrule R] [--remind MIN ...] [--json]
prokop calendar delete UID --confirm [--json]
```

- `--json` печатает машиночитаемый результат; человеческий вывод:
  `start–end · summary · [календарь]`, для записи —
  `OK · создано/обновлено · <когда> · <summary> · [<календарь>] · uid=<uid>`.
- Коды выхода: `0` — успех; `1` — выключено, неверные даты/аргументы,
  креды, календарь/событие не найдено, read-only отказ, нет `confirm`,
  `refresh_token` отклонён; `2` — сеть, таймаут, CalDAV/HTTP, 412-конфликт.

## Безопасность

- `allow_write: false` по умолчанию: `cal_create`, `cal_update`,
  `cal_delete` (и CLI-аналоги) возвращают ошибку «календарь: запись
  выключена (calendar.allow_write: true)».
- Удаление необратимо: `cal_delete` без `confirm=true` отклоняется с
  «нужен confirm=true (удаление необратимо)». Подтверждайте только по
  явной просьбе пользователя.
- Обновление использует `If-Match` с `etag`; при конфликте (HTTP 412)
  вернитесь к чтению события (`cal_event_get`) и не перетирайте правки
  другого клиента. Создание идёт с `If-None-Match: *` — существующий
  `uid` не перезаписывается.
- Секреты — только в `yandex_calendar.json` / `YANDEX_CALENDAR_CREDS`; в
  конфиге, логах, ошибках и JSON токенов нет (`mask_text` +
  `make_scrubber`). Тексты описаний событий в логи не пишутся.
- TLS проверяется (`httpx` с проверкой сертификатов, редиректы
  выключены); отключения проверки нет.
- **MAX-бот:** при `allow_all: true` и `calendar.allow_write: true` любой
  отправитель может создавать и удалять события. Оставьте
  `allow_write: false` либо задайте `allowed: ["7165150"]` /
  `allowed_chats`.
