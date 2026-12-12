# gateway (delta)

Шов ограничений хода в ядре и удаление контракта квот. Домен доступа
(квоты, планы, промокоды) в спецификации ядра не описывается: он живёт в
пакете `prokop_access`.

## ADDED Requirements

### Requirement: Шов ограничений хода

Гейтвей SHALL подключать ограничения хода через домен-нейтральный объект
`hooks` и бюджеты через `budget_factory`; ядро MUST NOT содержать проверок
квот, планов и тарифов. Объект `hooks` MAY отсутствовать целиком, каждый его
метод опционален и вызывается через `getattr`. `before_turn(ctx)` возвращает
`TurnVerdict` или `None`: `None` MUST означать «ход разрешён без замечаний»,
`allowed=False` — ход не выполняется с исходом `LIMIT` и текстом вердикта,
заметки разрешённого вердикта MUST добавляться к ответу. Исключение из
`before_turn` MUST означать, что ход не выполняется: движок вызывает
`abort_turn` и пробрасывает ошибку (fail-closed). `after_turn(ctx, tokens_in,
tokens_out)` MAY вернуть заметку к ответу; сбои `after_turn`, `abort_turn` и
`keepalive` MUST NOT ронять ход и MUST логироваться. `keepalive` вызывается
не чаще раза в `keepalive_seconds` (значение `0` — не вызывать).
`budget_factory(user_key)` MAY вернуть `Budgets` или `None`; бюджет передаётся
в колбэк хода, если тот принимает `budgets`, а сбой фабрики MUST логироваться
и не отменять ход.

#### Scenario: Хуков нет
- **WHEN** гейтвей поднят без `hooks` и без `budget_factory`
- **THEN** ход исполняется и завершается исходом `RESPONDED`

#### Scenario: `before_turn` вернул `None`
- **WHEN** `before_turn` возвращает `None`
- **THEN** ход исполняется как при отсутствии ограничений

#### Scenario: Ход запрещён до его начала
- **WHEN** `before_turn` возвращает `allowed=False` с текстом
- **THEN** исход — `LIMIT`, пользователь получает текст вердикта, модель не вызывается, открытого резерва не остаётся

#### Scenario: Исключение в `before_turn` — fail-closed
- **WHEN** `before_turn` выбрасывает исключение
- **THEN** ход не выполняется, вызывается `abort_turn`, исходная ошибка пробрасывается наружу

#### Scenario: Заметка после хода
- **WHEN** `after_turn` возвращает текст
- **THEN** заметка добавляется к ответу, а `HandleResult.turn_note` содержит её

#### Scenario: Сбой хука после хода
- **WHEN** `after_turn` или `keepalive` выбрасывает исключение
- **THEN** ответ не теряется, ошибка попадает в лог и не подменяет исход хода

#### Scenario: Бюджет из фабрики
- **WHEN** задан `budget_factory`, возвращающий `Budgets`, и колбэк хода принимает `budgets`
- **THEN** бюджет передаётся в ход; при сбое фабрики ход исполняется без бюджета

## REMOVED Requirements

### Requirement: Контракт квот в ядре

**Reason**: домен квот и промокодов вынесен из ядра в отдельный пакет
`prokop_access`; обязательный дефолт `require_quota=True` ломал документированный
пример `Gateway(run_turn)`, а бизнес-данные кампании не являются свойством
универсального ядра. Удалены параметры `require_quota`, `plan_resolver`,
`policy`, `pricing`, `quota_cost_estimate`, `quota_heartbeat_seconds`, `audit`,
классы `QuotaRequiredError`/`QUOTA_HEARTBEAT_SECONDS`, методы квот у
`SessionGuard` и поле `HandleResult.quota_error`.

**Migration**: ограничения подключаются через шов `hooks` и `budget_factory`;
готовое подключение — `prokop_access.build_gateway(run_turn, quota=…, promo=…)`
(fail-closed без квот). Поле `quota_error` переименовано в `turn_note`.
Изменение ломающее, но выпускается как **0.1.1**: это исправление
сломанного дефолта, а не новая функциональность (для 0.x допустимо;
отмечено в CHANGELOG).
