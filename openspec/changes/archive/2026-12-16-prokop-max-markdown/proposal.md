# Change: prokop-max-markdown

## Why

В MAX ответы бота приходили с сырой markdown-разметкой: владелец прислал
скриншот с `**1. Контекст...**`, `` `<memory-context>` `` и
`` `memory_save(key, value)` ``. Причина — `MaxAdapter.send_text` отправлял
`POST /messages` с телом `{"text": part}` **без** `"format": "markdown"`.
По документации MAX (`POST /messages`, поле `body.format`, enum
`"markdown" | "html"`, раздел «Форматирование текста») сервер сам разбирает
markdown в `body.markup`: `*italic*`, `**bold**`, `~~strike~~`,
`++underline++`, `` `code` ``, `[text](url)`, `# heading`, `> quote`.
Живой тест на LXC подтвердил: с `"format": "markdown"` MAX отдаёт
`body.markup` (`strong`, `monospaced`, `heading`, `quote`, `link`,
`strikethrough`, `underline`), блок ``` ``` тоже парсится как `monospaced`,
а неизвестные конструкции, таблицы и незакрытая разметка не дают ошибку
(200, `markup: null`, текст как есть). У Hermes-адаптера MAX отправка уже
идёт как `{"text": ..., "format": "markdown"}`.

## What Changes

- **`MaxAdapter.send_text`.** Каждая часть отправляется с payload
  `{"text": part, "format": "markdown"}` (включая первую часть с `link`/reply);
  введена константа `TEXT_FORMAT = "markdown"`. Разбиение по лимиту 4000,
  `link` только на первой части и `send_media`/команды не меняются.
- **Тесты.** `test_max_adapter.py` проверяет `format == "markdown"` в обычной
  отправке, на всех частях длинного текста, на частях с reply/без reply и в
  полном payload; `test_gateway_max_groups.py` — что реальный путь
  `GatewayRuntime` → `MaxAdapter.send_text` шлёт `POST /messages` с
  `body["format"] == "markdown"` в группе (включая разбитый ответ) и в канале.
- **Документация и версия.** Версия 0.18.1 в `src/prokop/__init__.py` и
  `src/pyproject.toml`, раздел `CHANGELOG.md`, абзац о форматировании в
  `docs/GUIDE.md` и `README.md`, запись в `docs/EVOLUTION.md`, актуальные
  счётчики тестов.

## Capabilities

### New Capabilities

Нет: capability не создаётся, меняется поведение существующего `gateway`.

### Modified Capabilities

- `gateway`: доставка ответа MAX — исходящий текст `MaxAdapter.send_text`
  уходит с полем `format: "markdown"`, разбиение длинного сообщения сохраняет
  `format` на всех частях, неизвестные конструкции MAX деградируют в обычный
  текст без ошибки.

## Impact

- **Код:** `src/prokop/gateway/max.py` (`TEXT_FORMAT`, payload `send_text`,
  docstring модуля и метода).
- **Тесты:** `src/tests/test_max_adapter.py`, `src/tests/test_gateway_max_groups.py`.
- **Документация:** `CHANGELOG.md`, `README.md`, `docs/GUIDE.md`,
  `docs/EVOLUTION.md`, актуальные счётчики тестов в `README.md`,
  `docs/GUIDE.md`, `docs/PRODUCT_SPEC.md`, `docs/FAQ.md`, `docs/PARITY.md`.
- **Контракты не ломаются:** сигнатура `send_text`, лимит 4000, `reply_to`
  только на первой части, `send_media` и команды `/start`/`/help`/`/id` не
  меняются.
- **Секреты/сеть:** без сети, токены не логируются.

## Non-Goals

- `format: "html"` и собственная конвертация markdown → HTML.
- Изменение `split_text`, лимита 4000 и `send_media` (caption остаётся как есть).
- Правка команд `/start`, `/help`, `/id` и других платформ (Telegram, VK).
- Архивирование change и установка тега в этой задаче.
