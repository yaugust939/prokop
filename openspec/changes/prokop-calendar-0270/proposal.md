## Why

`CalendarService.update()` передаёт в `update_event_ics` все поля события, включая `reminders`. Поэтому правка только заголовка или времени перегенерирует `VALARM`: теряются нестандартные напоминания (`ACTION:EMAIL`, `REPEAT`, `X-*`, параметры `TRIGGER`), а при явном списке напоминаний — все исходные свойства будильников.

## What Changes

- Сервис передаёт в CalDAV только явно переданные поля; отсутствие `reminders` в аргументах сохраняет существующие `VALARM` дословно.
- При изменении дат пересчитываются только `DTSTART`/`DTEND` (и `all_day`, если передан); остальные свойства, включая `VALARM` и `X-*`, сохраняются.
- Явный `reminders` по-прежнему заменяет будильники простыми `DISPLAY`-напоминаниями.

## Capabilities

### Modified Capabilities
- `calendar`: сервис обновляет только запрошенные поля, не перегенерируя `VALARM` и не переписывая неизменённые свойства.

## Impact

`src/prokop/calendar/service.py`, тесты `test_calendar_service.py`, `test_calendar_ics.py`, `test_calendar_caldav.py`; документация (`GUIDE`, `PRODUCT_SPEC`, `CHANGELOG`, `PARITY`, `FAQ`, `EVOLUTION`, `ROADMAP`).
