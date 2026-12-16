# Design: prokop-max-media-vision

## Context

MAX присылает входящее изображение как вложение
`{"type": "image", "payload": {"photo_id", "token", "url"}}`, где `url` —
временная прямая ссылка, а `token` без URL скачать нельзя. В 0.18.1
`MaxAdapter._content` брал `token or url` (то есть предпочитал нерабочий
токен), `MaxAdapter.fetch_attachment` не был реализован (наследовал `None` из
`PlatformAdapter`), а `GatewayRuntime._process` обрабатывал только голос —
фото без подписи уходило в модель с пустым текстом и роняло ход. Основная
модель профиля текстовая, но слот `auxiliary.vision` в `Config` уже есть.

## Goals / Non-Goals

**Goals**

1. Скачивать входящие вложения MAX безопасно: только хосты MAX/CDN,
   `Authorization` только на них, лимит 20 MiB, любой сбой → `None`.
2. Превращать фото в непустой текст события до модельного хода: описание
   через OpenAI-совместимое зрение или честная заглушка.
3. Не ломать поведение 0.18.1, когда `media_ingest=None` и слот
   `auxiliary.vision` не настроен.
4. Покрыть всё тестами без сети и зафиксировать требования в OpenSpec.

**Non-Goals**

- Собственный клиент GigaChat (`/v1/files` + `attachments`): это задача
  `gigachat-proxy` в `SERV_AGENTS`; здесь только OpenAI-совместимый
  `image_url` data URL.
- Видео/документы, изменение голосового контура, версии и документации 0.20.0.

## Decisions

### D1. `payload.url` предпочтительнее `payload.token`

`MaxAdapter._content` берёт `url`, если он есть, иначе `token`. Существующий
тест «только токен → `["tok-1"]`» остаётся зелёным, а новый проверяет, что
при обоих полях в `attachments` попадает URL. Скачивание голого токена
невозможно: `fetch_attachment("tok-1")` возвращает `None` с предупреждением
«нужен URL вложения из Update» без сетевых запросов.

### D2. `fetch_attachment` — allowlist хостов MAX и лимит 20 MiB

Константы `MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024` и `MAX_TOKEN_HOSTS =
("platform-api2.max.ru", "platform-api.max.ru", "max.ru", "oneme.ru",
"okcdn.ru")`. Функция `host_allows_token(host)` разрешает точный домен и
поддомены (`host == domain or host.endswith("." + domain)`). Разбор URL:
только схемы `http`/`https`, литеральный IP отклоняется до запроса, чужой
хост отклоняется до запроса (поэтому `Authorization` на него не уходит
никогда). Скачивание — `self._http().stream("GET", url, headers={"Authorization":
token})`, проверка `content-length` до чтения и по факту накопления чанков.
Имя файла — из пути URL (`PurePosixPath(unquote(path)).name`), иначе
`attachment.<ext>` по `content-type` (`image/jpeg` → `jpg`, `image/png` →
`png`, иначе `bin`). Любой сбой/таймаут → `None` + `log.warning` только с
типом ошибки, статусом и хостом — без токена, query URL и тела;
`CancelledError` пробрасывается.

### D3. `OpenAIVisionDescriber` — OpenAI-совместимый `/chat/completions`

Запрос: `POST {base_url.rstrip('/')}/chat/completions`, тело `{"model",
"messages": [{"role": "user", "content": [{"type": "text", "text": prompt},
{"type": "image_url", "image_url": {"url": "data:<mime>;base64,<b64>"}}]}],
"max_tokens": max_tokens, "temperature": 0.2}`. Промпт русский, с просьбой
описать изображение и весь читаемый текст дословно, 2–6 предложений; при
непустом `hint` (подпись пользователя) добавляется строка
«Подпись/вопрос пользователя: ...». `Authorization: Bearer <api_key>` только
если ключ задан. Ответ — `choices[0].message.content` (строка, а также
список текстовых частей): `strip()`, пусто → `None`. Сеть/HTTP/JSON/таймаут →
`None` и `warning` без ключа, base64 и содержимого. `aclose()` закрывает
клиент, только если описатель создал его сам (инжектированный клиент остаётся
хозяину).

### D4. `MediaIngest` — шов рантайма, тип события остаётся PHOTO

`MediaIngest(describer=None, timeout=30.0).ingest(adapter, event)`:

- не `PHOTO` или нет `attachments` → вернуть событие как есть (тот же объект);
- `describer is None` → текст-заглушка
  `[Пользователь прислал изображение; просмотр изображений не настроен]`
  (вложение не скачивается: без зрения байты не нужны);
- иначе `adapter.fetch_attachment(первое вложение)`; `None`/пусто/исключение →
  `[Пользователь прислал изображение; описание получить не удалось]`;
- описание: `asyncio.wait_for(describer.describe(data, content_type or
  "image/jpeg", hint=caption), timeout=timeout)`; таймаут/исключение/пусто →
  та же заглушка;
- успех → блок `[Изображение: <описание>]`.

Текст события: `caption + "\n\n" + block`, без подписи — только `block`;
возвращается `dataclasses.replace(event, text=new_text)`, тип остаётся
`PHOTO`, исходное событие не мутируется. Все ошибки — `warning` с типом
исключения без содержимого/URL; `CancelledError` пробрасывается.

### D5. Рантайм: `media_ingest` в конце kwargs, сбой не роняет ход

`GatewayRuntime.__init__` получает `media_ingest: Optional[MediaIngest] = None`
последним параметром — позиционные вызовы не ломаются. В `_process` после
`voice_ingest` и до `bind_chat_delivery`/`gateway.handle`: если
`self.media_ingest is not None and event.message_type is MessageType.PHOTO and
event.attachments`, вызвать `ingest` в `try/except` (кроме `CancelledError`):
сбой → `warning` с `type(exc).__name__`, событие остаётся исходным; затем,
если `event.text` пуст, подставить `[Пользователь прислал изображение]`.
Если `media_ingest is None`, блок не выполняется — поведение 0.18.1.

### D6. Конфиг и проводка

`AuxiliaryModelConfig` получает `api_key_env: Optional[str] = None`. Разбор
`auxiliary` вынесен в `_parse_auxiliary`: не-словарь секции или слота,
неизвестный ключ слота, нестроковый/пустой `api_key_env`, нечисловой или
неположительный `timeout` → `ConfigError` (строгая проверка, а не молчаливый
пропуск опечатки). `Config.aux("vision")` без слота даёт пустой
`AuxiliaryModelConfig`.

В `cli/commands.py`: `_build_vision_describer(config)` возвращает `None`, если
`aux("vision").model` пуст или неизвестен провайдер без `base_url`; иначе
`base_url = aux.base_url or VISION_BASE_URLS[provider]` (`gigachat` →
`http://127.0.0.1:8787/v1`, `openai-compatible` →
`https://api.openai.com/v1`, `openrouter` → `https://openrouter.ai/api/v1`),
`api_key = os.environ.get(aux.api_key_env)` при заданном имени,
`timeout = aux.timeout or 90.0`. `_build_gateway_runtime` всегда передаёт
`media_ingest=MediaIngest(describer)` (при отсутствии зрения —
`MediaIngest(None)`). `gateway_run` в `finally` best-effort вызывает
`aclose()` у `runtime.media_ingest.describer`.

### D7. Тесты без сети

`test_gateway_vision.py`: `OpenAIVisionDescriber` на `MockTransport` (URL,
модель, data URL, `Authorization`, разбор, ошибки, отсутствие секретов в
логах); `MediaIngest` с фейковыми описателем и адаптером (подпись/без,
`describer=None`, `fetch=None`, ошибки, таймаут, не-PHOTO, `CancelledError`);
интеграция реального `MaxAdapter` + `GatewayRuntime(media_ingest=...)` на
`MockTransport` (фото в ЛС без подписи → непустой текст с описанием,
vision-запрос с data URL, ответ в `chat_id`; фото в группе без упоминания
игнорируется; с упоминанием в подписи — обрабатывается; сбой
`media_ingest` → запасной текст; без `media_ingest` — 0.18.1); проводка
`_build_gateway_runtime` с `auxiliary.vision` и без; строгий разбор конфига.
`test_max_adapter.py`: приоритет `url` над `token`, `fetch_attachment`
(`Authorization` только на MAX-хост, чужой хост и литеральный IP без
запроса, лимит по `content-length` и потоково, HTTP 403/сеть → `None`,
токен и query не в логах).

## Risks / Trade-offs

- Временный URL MAX может истечь до скачивания — тогда событие получит
  заглушку «описание получить не удалось», ход не упадёт.
- `gigachat-proxy` должен уметь принимать `image_url` data URL (отдельная
  правка в `SERV_AGENTS`); при старом прокси описание не придёт и сработает
  заглушка.
- Размер base64-тела vision-запроса больше исходного изображения примерно на
  треть — ограничено лимитом вложения 20 MiB и таймаутом описания.
- `_parse_auxiliary` стал строже: опечатка в ключе `auxiliary.<name>` теперь
  `ConfigError` вместо неявного `TypeError`/игнорирования; существующие
  конфиги с валидными полями не затронуты.

## Migration Plan

Обратно совместимое расширение: новые поля/методы/аргумент опциональны,
существующие конфиги работают; при отсутствии `auxiliary.vision` фото
получает заглушку вместо падения. Миграций и зависимостей нет. Change лежит
в `openspec/changes/prokop-max-media-vision/` и не архивируется в этой задаче;
версия/доки — отдельная волна 0.20.0 после мержа 0.19.0.

## Open Questions

Нет.
