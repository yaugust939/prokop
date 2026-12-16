# Design: prokop-max-markdown

## Context

PROKOP 0.18.0 добавил MAX-группы, каналы, команды и `send_file`. Адаптер
`MaxAdapter` (`src/prokop/gateway/max.py`) отправляет текст через
`POST /messages` с телом `{"text": part}`. Платформа MAX по умолчанию
считает текст обычным и не разбирает markdown, поэтому ответы агента
показываются с сырой разметкой (`**...**`, `` `...` ``). В документации MAX
(`POST /messages`, `body.format`: `"markdown" | "html"`) указано, что
сервер сам парсит markdown в `body.markup`; живой тест на LXC подтвердил
разметку `strong`, `monospaced`, `heading`, `quote`, `link`,
`strikethrough`, `underline` и мягкую деградацию неизвестных конструкций.

## Goals / Non-Goals

**Goals**

1. Отправлять каждую часть текста MAX с `"format": "markdown"`.
2. Сохранить разбиение по лимиту 4000 и `link`/reply только на первой части.
3. Покрыть поведение тестами адаптера и реального пути `GatewayRuntime` →
   `MaxAdapter`.
4. Зафиксировать требование в OpenSpec и отразить в версии/документации 0.18.1.

**Non-Goals**

- `format: "html"`, собственная конвертация markdown, изменение `split_text`
  и `MAX_TEXT_LENGTH`.
- Изменение `send_media` (caption), команд `/start`/`/help`/`/id`, других
  адаптеров.

## Decisions

### D1. Одна константа `TEXT_FORMAT = "markdown"`

Рядом с `MAX_TEXT_LENGTH` объявляется `TEXT_FORMAT = "markdown"`. В
`send_text` payload формируется как `{"text": part, "format": TEXT_FORMAT}`;
`link` добавляется только для первой части при наличии `reply_to`. Цикл по
`parts`, вызов `self._send("POST", "messages", ...)` и обработка ошибок не
меняются.

### D2. Мягкая деградация — свойство сервера MAX

Адаптер не валидирует и не экранирует markdown: по документации и живому
тесту MAX с `format: "markdown"` отвечает 200 даже на таблицы и незакрытую
разметку (`markup: null`, текст как есть). Ошибок на клиенте нет, поэтому
никакой дополнительной логики в адаптере не требуется.

### D3. Тесты без сети

`test_max_adapter.py` (MockTransport + `Recorder.json_bodies`) проверяет
`format == "markdown"` в успешной отправке, на всех частях длинного текста,
на частях с reply/без reply и в полном payload с `link`.
`test_gateway_max_groups.py` проверяет реальный путь `GatewayRuntime` →
`MaxAdapter.send_text`: ответ агента в группе (включая разбитый ответ) и в
канале уходит `POST /messages` с `body["format"] == "markdown"`.

### D4. Версия 0.18.1 и документация

Патч-релиз: `__version__` и `pyproject.toml` → `0.18.1`, раздел
`CHANGELOG.md` `## [0.18.1] - 2026-12-16`, абзац о форматировании в
`docs/GUIDE.md` (раздел MAX 0.18.0) и `README.md`, запись в
`docs/EVOLUTION.md`, актуальные счётчики тестов в сводках. Исторические
записи 0.18.0 с числом 3905 не переписываются.

## Risks / Trade-offs

- Маркdown в пользовательском тексте, который бот должен показать буквально,
  может быть отформатирован MAX — это ожидаемое поведение нативной разметки;
  при необходимости агент экранирует символы сам.
- `send_media` caption не получает `format` (вне задачи) — при необходимости
  отдельный change.

## Migration Plan

Обратно совместимое изменение payload `POST /messages`; миграций и
зависимостей нет. Change в `openspec/changes/prokop-max-markdown/`, не
архивируется в этой задаче.

## Open Questions

Нет.
