# cli (delta)

Подкоманды `docs` для сборки документов и чеки `веб`/`документы` в `doctor`. Существующие команды и коды возврата не меняются.

## ADDED Requirements

### Requirement: Подкоманды `docs build|templates`

CLI SHALL предоставлять:
- `prokop docs build --input <file.md> --out <path> --format html|pdf|docx [--template report|spec|guide] [--title <строка>] [--author <строка>] [--date <строка>] [--version <строка>] [--lang ru|en] [--json]`;
- `prokop docs templates [--json]`.
`docs build` MUST читать UTF-8 Markdown из `--input`; при отсутствии `--title` заголовком MUST быть stem входного файла; пустая дата → сегодня; `--template` по умолчанию `report`, `--lang` — `ru`. Команда MUST использовать `build_document` с `restrict_to_workspace=False` (путь вывода относительно cwd), при этом политика путей профиля (`get_policy().check_path(..., mode="write")`) MUST действовать: `DENY` → код 1. `font_path` MUST браться из секции `documents` конфигурации профиля (`ctx.home`). `docs templates` MUST выводить список шаблонов `report`, `spec`, `guide` (порядок report → spec → guide). Сетевые вызовы MUST NOT выполняться. С `--json` вывод MUST быть валидным JSON в UTF-8 без `\uXXXX`-экранирования: для `build` — `{"ok": true, "path", "format", "template", "sections", "pages", "bytes"}`, для `templates` — `{"templates": [{"name", "title", "title_en"}], "count": 3}`. Коды возврата: `0` — успех; `1` — ошибка использования, неизвестный шаблон/формат/язык, отсутствующий/нечитаемый входной файл, пустой Markdown, битая таблица, несовпадение расширения, запрет политики, `ConfigError`, `DocumentError`. `prokop docs --help` MUST возвращать код 0.

#### Scenario: Сборка всех трёх форматов
- **WHEN** выполнено `prokop docs build --input in.md --out out.pdf --format pdf --title "Отчёт" --json`
- **THEN** код возврата 0, файл создан, JSON содержит `ok: true`, абсолютный `path`, `format: "pdf"`, `template`, `sections`, `pages` (целое для PDF, `null` для html/docx), `bytes`

#### Scenario: Заголовок по умолчанию
- **WHEN** `--title` не передан, входной файл называется `my-report.md`
- **THEN** заголовком документа становится `my-report`

#### Scenario: Список шаблонов
- **WHEN** выполнено `prokop docs templates --json`
- **THEN** код возврата 0, JSON содержит ровно 3 шаблона `report`, `spec`, `guide` с названиями «Отчёт», «ТЗ», «Инструкция»

#### Scenario: Ошибки использования и формата
- **WHEN** передан неизвестный шаблон/формат/язык, нет входного файла, расширение `--out` не соответствует формату, Markdown пуст или таблица битая, политика путей запрещает запись, или шрифт из профиля не найден
- **THEN** код возврата 1, понятное сообщение в stderr, файл результата не создаётся

#### Scenario: Справка `docs`
- **WHEN** выполнено `prokop docs --help`
- **THEN** код возврата 0, в справке есть подкоманды `build` и `templates`

### Requirement: Чеки `веб` и `документы` в `doctor`

`prokop doctor [--json]` SHALL содержать чеки `веб` и `документы`, не обращающиеся к сети. Чек `веб` при выключенном контуре (`web.enabled: false` или секции нет) MUST возвращать `ok: true` с текстом «выключен»; при включённом — валидировать секцию `web` (провайдер, обязательные `base_url`/`api_key_env`, диапазоны) и при `ConfigError` давать предупреждение с текстом ошибки. Чек `документы` SHALL проверять доступность extra `docs` для PDF/DOCX (наличие `reportlab`/`python-docx`) и наличие TTF-шрифта с кириллицей (автопоиск или `documents.font_path`): без extra/шрифта — предупреждение с подсказкой (`pip install 'prokop[docs]'`, `documents.font_path`), сеть MUST NOT использоваться. Ошибки конфигурации из `build_turn_tools` в `doctor`/ходе MUST давать сообщение «ошибка конфигурации» и код 1, а не тихий пустой тулбелт.

#### Scenario: Веб выключен
- **WHEN** секция `web` отсутствует или `web.enabled: false` и выполнено `prokop doctor --json`
- **THEN** в `checks` есть `{"check": "веб", "ok": true}` с текстом «выключен», сетевых запросов нет

#### Scenario: Кривая конфигурация веба
- **WHEN** `web.enabled: true`, `provider: brave` без `api_key_env`
- **THEN** чек `веб` не `ok` и содержит текст `ConfigError` (`web.api_key_env: ...`)

#### Scenario: Документы без extra или шрифта
- **WHEN** `reportlab`/`python-docx` недоступны или TTF-шрифт с кириллицей не найден
- **THEN** чек `документы` содержит предупреждение с подсказкой установить extra `docs` или задать `documents.font_path`
