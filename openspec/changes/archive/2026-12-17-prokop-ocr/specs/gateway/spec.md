# gateway (delta)

Волна 0.21.0 добавляет в `MediaIngest` опциональный OCR для входящих PHOTO:
текст с изображения имеет приоритет над описанием вспомогательной модели, а
при пустом результате или сбое сохраняется прежний откат на
`auxiliary.vision`.

## ADDED Requirements

### Requirement: OCR входящих фото в MediaIngest

`MediaIngest(describer=None, *, timeout=30.0, ocr=None, ocr_config=None)` SHALL
сохранять обратную совместимость: при `ocr=None` поведение MUST совпадать с
0.20.0 байт-в-байт (включая заглушку `просмотр изображений не настроен` при
`describer=None` без скачивания вложения). При заданном `ocr` и событии
`MessageType.PHOTO` с вложениями `MediaIngest` SHALL скачать первое вложение
через `adapter.fetch_attachment`; при сбое скачивания текст события MUST быть
`[Пользователь прислал изображение; описание получить не удалось]`, а OCR и
describer MUST NOT вызываться. После скачивания `MediaIngest` SHALL вызвать
`ocr.recognize(data, filename=..., content_type=..., purpose=...)` с таймаутом
`ocr_config.timeout_s + 5` секунд; `purpose` MUST браться из
`ocr_config.purpose`, а при наличии в подписи пользователя слов
«таблиц/table/разметк/структур» (без учёта регистра) MUST выбираться
`rich_layout_recognition`. Если OCR вернул непустой текст длиной не меньше
`ocr_config.min_text_chars`, текст события MUST быть
`caption + "\n\n[Текст на изображении: <text>]"` либо
`[Текст на изображении: <text>]` без подписи, а describer MUST NOT
вызываться. Если OCR вернул `None`/пустой/короткий текст, завершился
ошибкой или таймаутом, то при `ocr_config.fallback_vision` и заданном
describer MUST использоваться прежний путь `[Изображение: <описание>]` с
подписью; в противном случае текст события MUST быть заглушкой
`[Пользователь прислал изображение; описание получить не удалось]`. Тип
события MAY оставаться `PHOTO`; исходное событие MUST NOT мутироваться.
Ошибки OCR MUST превращаться в предупреждение с классом ошибки без ключа,
содержимого файла и текста. Строгий разбор секции `ocr` при сборке гейтвея
MUST давать `ConfigError`; при `ocr.enabled: true` `_build_gateway_runtime`
SHALL создавать `DeepSeekOcrEngine` из конфигурации и передавать его в
`MediaIngest`, при `ocr.enabled: false` — вызывать `MediaIngest(describer)`
как в 0.20.0; `gateway_run` MUST закрывать OCR-движок и describer
best-effort.

#### Scenario: OCR успешен и заменяет зрение

- **WHEN** пользователь прислал фото без подписи, OCR включён и вернул текст «Счёт № 42»
- **THEN** текст события равен `[Текст на изображении: Счёт № 42]`, describer не вызывается, а OCR получил данные, filename, content_type и purpose

#### Scenario: Подпись сохраняется при OCR

- **WHEN** фото с подписью «Что тут написано?» и OCR вернул непустой текст не короче `min_text_chars`
- **THEN** текст события равен `Что тут написано?\n\n[Текст на изображении: <text>]`

#### Scenario: Откат на auxiliary.vision

- **WHEN** OCR вернул `None`, пустой или короткий текст либо завершился ошибкой/таймаутом, `fallback_vision=true` и describer задан
- **THEN** событие получает прежний текст `[Изображение: <описание>]`, а в логе есть предупреждение без секретов и содержимого

#### Scenario: Fallback выключен

- **WHEN** OCR не дал достаточно текста, а `fallback_vision=false`
- **THEN** describer не вызывается, событие получает заглушку `[Пользователь прислал изображение; описание получить не удалось]`

#### Scenario: Фото-таблица включает разметку

- **WHEN** в подписи пользователя есть слово «таблица» или «table»
- **THEN** OCR вызывается с `purpose="rich_layout_recognition"`, текст события остаётся `[Текст на изображении: ...]` без тегов разметки

#### Scenario: Совместимость с 0.20.0

- **WHEN** `ocr=None` (OCR выключен или не передан)
- **THEN** `MediaIngest` ведёт себя как в 0.20.0: без describer — заглушка без скачивания, с describer — `[Изображение: ...]` или заглушка при сбое

#### Scenario: Сборка рантайма с OCR

- **WHEN** в профиле `ocr.enabled: true`
- **THEN** `_build_gateway_runtime` создаёт `MediaIngest` с `DeepSeekOcrEngine` по полям секции `ocr`, а при `ocr.enabled: false` — `MediaIngest` без OCR
