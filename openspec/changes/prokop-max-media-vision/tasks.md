# Tasks — prokop-max-media-vision (0.20.0)

- [x] T1. **Код (M).** `src/prokop/gateway/max.py`: `_content` предпочитает
  `payload.url` (fallback `token`); `MAX_ATTACHMENT_BYTES = 20 MiB`,
  `MAX_TOKEN_HOSTS`, `host_allows_token`, `fetch_attachment` (только
  http/https, хосты MAX/CDN, литеральный IP и чужой хост отклоняются до
  запроса, `Authorization` только на MAX-хосты, лимит по `content-length` и
  потоково, `filename` из пути URL или `attachment.<ext>` по `content-type`,
  сбой → `None` + warning без токена/query, `CancelledError` пробрасывается).
  Новый `src/prokop/gateway/vision.py`: `VisionDescriber`,
  `OpenAIVisionDescriber` (`/chat/completions`, data URL, `api_key`,
  `max_tokens`, `timeout`, `aclose`, ошибки → `None` без секретов),
  `MediaIngest` (PHOTO + attachments, подпись сохраняется, заглушки при
  отсутствии зрения/сбое, `dataclasses.replace`).
  `src/prokop/gateway/runtime.py`: `media_ingest=None` последним kwarg,
  вызов в `_process` после голоса с `try/except` и запасным текстом
  `[Пользователь прислал изображение]`. `src/prokop/config.py`:
  `AuxiliaryModelConfig.api_key_env`, строгий `_parse_auxiliary` с
  `ConfigError`. `src/prokop/cli/commands.py`: `VISION_BASE_URLS`,
  `_build_vision_describer`, `_close_vision_describer`, передача
  `media_ingest=MediaIngest(describer)` в `GatewayRuntime`, закрытие
  describer в `gateway_run`.

- [x] T2. **Тесты (M).** Новый `src/tests/test_gateway_vision.py`:
  `OpenAIVisionDescriber` на `MockTransport` (URL, модель, `image_url`
  data URL, `Authorization` при ключе и без, разбор `choices[0]`,
  HTTP/сеть/JSON/пустой ответ → `None`, ключ и base64 не в логах, `aclose`);
  `MediaIngest` (фото с подписью и без, `describer=None`, `fetch=None`,
  ошибки/таймаут/пустое описание, не-PHOTO и фото без вложений,
  `CancelledError`); интеграция `MaxAdapter` + `GatewayRuntime(
  media_ingest=...)` на `MockTransport` (фото в ЛС без подписи → непустой
  текст с описанием, vision-запрос с data URL, ответ в `chat_id`; фото в
  группе без упоминания — игнор; с упоминанием в подписи — обработано;
  сбой `media_ingest` → запасной текст; без `media_ingest` — 0.18.1);
  проводка `_build_gateway_runtime` с `auxiliary.vision` / без, дефолтные
  `base_url` по провайдеру, `_close_vision_describer`; разбор
  `auxiliary.vision` и `ConfigError`. Дополнен
  `src/tests/test_max_adapter.py`: приоритет URL над токеном,
  `fetch_attachment` (скачивание с `Authorization` на MAX-хост и поддомен
  CDN, имя из пути и по `content-type`, чужой/похожий хост, не-HTTP(S),
  литеральный IP, голый токен, HTTP 403, сеть, лимит по `content-length` и
  потоково, токен и query не в логах). Проверка:
  `python -m pytest tests/test_max_adapter.py tests/test_gateway_vision.py
  tests/test_gateway_max_groups.py tests/test_gateway_runtime.py
  tests/test_gateway_wiring.py tests/test_home_config.py -q`,
  `python -m pytest tests -q`, `python -m compileall -q prokop`.

- [x] T3. **OpenSpec change (S).** `openspec/changes/prokop-max-media-vision/`:
  `.openspec.yaml`, `proposal.md`, `design.md`, `tasks.md`,
  `specs/gateway/spec.md` и `specs/messaging/spec.md` — только
  `## ADDED Requirements` (зрение/медиа в гейтвее; входящие вложения MAX и
  `fetch_attachment`). Проверка: `openspec validate --all --strict`.

- [x] T4. **Версия и доки 0.20.0 (M, после мержа 0.19.0).**
  Ребейз `feat/media-vision` на `gitverse/main` 0.19.0 (конфликты
  `config.py`, `gateway/runtime.py`, `cli/commands.py`, `gateway/max.py`
  разрешены с сохранением обеих сторон); `src/prokop/__init__.py` и
  `src/pyproject.toml` → `0.20.0`; раздел `CHANGELOG.md` (`[0.20.0]`);
  подраздел «MAX: входящие фото и зрение (0.20.0)» и `auxiliary.vision` в
  `docs/GUIDE.md`, `README.md`; `docs/PRODUCT_SPEC.md` (версия, 3.2,
  ограничения, роадмап 0.20), `docs/EVOLUTION.md` (строка 20 и абзац),
  `docs/ROADMAP.md`, `docs/PARITY.md`, `docs/FAQ.md`, `BACKLOG.md`;
  актуальные счётчики — **4164 passed, 3 skipped** (собрано 4167).
  Проверка: `python -m pytest tests -q`, `python -m compileall -q prokop`,
  `python -m prokop.cli.main --version`, `openspec validate --all --strict`.
- [ ] T5. **Интегратор (M).** `gigachat-proxy` в `SERV_AGENTS` (приём
  `image_url` data URL → `/v1/files` → `attachments`); деплой на LXC и
  лайв-проверка фото в MAX; мерж, архивирование change и тег `v0.20.0`.
