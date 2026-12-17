# tools (delta)

Волна 0.22.0 добавляет opt-in тулсеты `mail` (9 инструментов) и
`calendar` (8 инструментов) с авторитетными флагами `mail.enabled` и
`calendar.enabled`; дефолтный тулбелт не меняется.

## ADDED Requirements

### Requirement: Тулсеты `mail`/`calendar` и авторитетные флаги

`DEFAULT_TOOLSETS` SHALL содержать набор `mail` с именами `mail_accounts`,
`mail_folders`, `mail_list`, `mail_search`, `mail_read`,
`mail_attachments`, `mail_flag`, `mail_move`, `mail_send` и набор
`calendar` с именами `cal_calendars`, `cal_events`, `cal_event_get`,
`cal_today`, `cal_week`, `cal_create`, `cal_update`, `cal_delete`; оба
набора MUST NOT задавать `includes` и MUST NOT входить в
`DEFAULT_ENABLED`. `TOOL_REGISTRARS` SHALL содержать
`("prokop.mail.tools", "register_tools")` и `("prokop.calendar.tools",
"register_tools")` перед `("prokop.subagents.tool", "register_tools")`
(после `ocr`). Поэтому `build_toolbelt(Config())` MUST по-прежнему
возвращать только `["skills_list", "skill_view", "skill_manage"]`.
`build_toolbelt(config)` MUST строго разбирать секции
`mail_config_from_dict(getattr(config, "mail", None))` и
`calendar_config_from_dict(getattr(config, "calendar", None))` и
пробрасывать `ConfigError`. После блока `web`, до `subagents`: при
`mail.enabled: true` набор `mail` добавляется в конец `enabled` (если не
в `disabled`, не уже в `enabled` и среди `enabled` нет `all`/`*`), при
`mail.enabled: false` — принудительно вычитается через `disabled` (даже
при `all`/`*` и явном `enabled: [mail]`); аналогично `calendar` по
`calendar.enabled`. Итоговый порядок хвоста MUST быть `web → ocr → mail
→ calendar → subagents`, при включённом делегировании `delegate`
последний. Включение `mail.enabled: true` без `toolsets.enabled: [mail]`
добавляет 9 схем `mail_*`; `calendar.enabled: true` добавляет 8 схем
`cal_*`.

#### Scenario: Дефолтный тулбелт прежний

- **WHEN** вызван `build_toolbelt(Config())` без секций `mail` и `calendar`
- **THEN** схемы равны `["skills_list", "skill_view", "skill_manage"]`, инструментов `mail_*`/`cal_*` нет

#### Scenario: Выключенные флаги сильнее `all` и явного списка

- **WHEN** `toolsets.enabled: [all]` или `[core, mail, calendar]`, а `mail.enabled: false` и `calendar.enabled: false`
- **THEN** схем `mail_*` и `cal_*` нет

#### Scenario: Включённые флаги добавляют наборы

- **WHEN** `mail.enabled: true` и `calendar.enabled: true` при дефолтных наборах
- **THEN** схемы содержат 9 инструментов `mail_*` и 8 инструментов `cal_*`; при включённых `web`, `ocr` и `subagents` порядок хвоста `web → ocr → mail → calendar → subagents` с `delegate` последним

#### Scenario: Ошибка секции пробрасывается

- **WHEN** секция `mail` или `calendar` задана не-словарём или с неизвестным ключом
- **THEN** `build_toolbelt` поднимает `ConfigError`, а не возвращает молча пустой тулбелт

#### Scenario: Идемпотентность регистрации

- **WHEN** `discover_tools()` вызывается повторно
- **THEN** в реестре ровно по одному инструменту с каждым именем `mail_*`/`cal_*`, принадлежащих наборам `mail`/`calendar`
