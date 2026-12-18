# prokop — FAQ

Частые вопросы о проекте **prokop** (универсальное ядро агента).

## Общие

**Что такое prokop?**
Открытое универсальное ядро для построения автономных агентов: цикл исполнения,
инструменты, память, планировщик, делегирование и исполнение команд — плюс интеграция
с opencode. Поставляется как Python-пакет, Docker-образ и MCP-сервер.

**Чем отличается от других агентных фреймворков?**
Даёт ядро **и обвес** сразу (цикл, инструменты, память, планировщик, субагенты,
бэкенды, гейтвей), не привязан к модели (провайдер меняется настройкой), проверен
5094 passed (3 skipped) и чистой установкой в контейнере, открыт под MIT.

**Это бесплатно? Какая лицензия?**
Да, открытый код под лицензией **MIT** — используйте, меняйте, включайте в свои проекты.

**Это «ещё одна обёртка над чатом»?**
Нет. Это ядро агента, которое реально исполняет: вызывает инструменты, хранит память,
планирует задания, делегирует подзадачи и выполняет команды — а не только генерирует текст.

## Установка и запуск

**Какой нужен Python?**
Python **3.11+**.

**Как установить?**
```bash
git clone https://github.com/yaugust939/prokop.git
cd prokop
pip install -e src
```
Или контейнером: `docker build -t prokop:clean .`.

**Нужен ли API-ключ?**
Для живых ходов — да, ключ модельного провайдера (по умолчанию DeepSeek). Задайте
`DEEPSEEK_API_KEY` или положите в `src/.env`. Без ключа работают тесты и «сухие» сценарии.

**Как проверить, что установка рабочая?**
```bash
python -c "import prokop; print(prokop.__version__)"
cd src && python -m pytest tests -q      # 5094 passed, 3 skipped
```

**Как включить веб-поиск и документы?**
Веб выключен по умолчанию (`web.enabled: false` авторитетен): включите секцию
`web` в профиле (`provider: ddg` — без ключа; `brave`/`serpapi` — только явно и
с ключом в `api_key_env`; `browser` — браузерный провайдер Bing/Chromium) и
набор `web` появится в схемах. Документы — обычный
набор `documents` (`toolsets.enabled: [core, documents]`) + CLI
`prokop docs build|templates`; PDF/DOCX требуют optional extra `docs`
(`pip install -e "src[docs]"`), HTML работает без него. Кэш веба — только в
памяти процесса, история поиска не пишется.

**Как включить браузерный провайдер и JS-рендер?**
Это opt-in extra `browser`: `pip install -e "src[browser]"` и
`playwright install chromium` (Playwright импортируется лениво, Chromium из
кода не скачивается). Затем явно выберите `web.provider: browser` (движок
`bing`, свой `browser.search_url` допустим) и/или `web.fetch_render:
off|fallback|always` (`fallback` рендерит браузером, только если HTTP-ответ
успешен и текста меньше 200 символов; на ошибках HTTP-пути и SSRF фолбэка
нет, `always` — сразу браузер). `prokop doctor` подскажет, если `playwright`
не установлен. Ограничения: капчи/anti-bot не обходятся, пула контекстов и
движков кроме Bing нет, Chromium занимает 200–500 МБ памяти (один браузер на
вызов), остаточный DNS-TOCTOU внутри Chromium. Без новых ключей поведение
0.16.0 (`ddg` + статический HTML/текст) не меняется.

**Как бот работает в группах и каналах MAX?**
В ЛС сообщение адресовано всегда; в группе и канале при `require_mention: true`
бот отвечает на `@username`, команду `/cmd@username` и ответ на своё
сообщение (`require_mention: false` снимает требование — глобально или у
платформы). `allowed` — белый список `user_id`; `allowed_chats` — белый список
чатов/каналов: чат вне непустого списка запрещён даже при `allow_all: true`.
Команды `/start`, `/help`, `/id` обрабатываются без вызова модели; `/id`
показывает `platform`, `chat_type`, `chat_id`, `user_id` (в MAX у ЛС они
различаются). Ответ в группу/канал уходит в `chat_id` с цитированием
исходного сообщения в первой части (callback и `bot_started` — без ссылки).
Для канала бот должен быть администратором с правом публикации. В 0.20.0
входящие фото MAX скачиваются и описываются через `auxiliary.vision` (см.
вопрос «Почему бот не видит фото в MAX?»); документы/видео/аудио MAX в
зрение не идут, webhook/pairing нет.
Как отправить файл из чата: тулсет `chat` (`toolsets.enabled: [core, chat]`)
+ инструмент `send_file(path, caption)` — файл внутри рабочей области, не
секретное имя, ≤50 МБ, подпись ≤1024; вне чата инструмент недоступен. В MAX
загрузка идёт `POST /uploads` → multipart с boundary → `/messages?chat_id=…`,
при `attachment.not.ready` отправка повторяется с паузами 5/15/45/90 с.
Навык `max-community` ставится копированием `docs/skills/max-community/SKILL.md`
в `<профиль>/skills/max-community/`.

**Почему бот не видит фото в MAX?**
В 0.20.0 входящие фото MAX поддержаны: адаптер берёт временный `payload.url`
из Update, скачивает вложение только с хостов MAX/CDN (лимит 20 MiB) и
передаёт его vision-провайдеру; в текст хода дописывается
`[Изображение: <описание>]` с сохранением подписи. Нужна секция
`auxiliary.vision` в профиле — например, `provider: gigachat`,
`model: GigaChat-2-Max`, `base_url: http://127.0.0.1:8787/v1`, `timeout: 90`
(опционально `api_key_env` — только имя переменной окружения). Для
`gigachat` должен быть поднят `gigachat-proxy` (`SERV_AGENTS`, слушает
`127.0.0.1:8787`, принимает `image_url` data URL → `/v1/files` →
`attachments`, сертификаты НУЦ Минцифры в `certs/*.crt`, ключ
`GIGACHAT_API_PERS`; проверка — `python proxy.py --check`). Без
`auxiliary.vision` бот не падает, а получает заглушку
`[Пользователь прислал изображение; просмотр изображений не настроен]`;
если описание не получено — `[Пользователь прислал изображение; описание
получить не удалось]`. Проверить: `auxiliary.vision` в конфиге, запущен ли
прокси и его `--check`, ключ в окружении и лог гейтвея (warning без токена и
URL). Только `PHOTO`, одно изображение на сообщение; документы/видео/аудио
MAX и голос MAX не поддерживаются.

**Как Прокопий распознаёт текст на фото и в документах?**
С 0.21.0 — через **DeepSeek OCR API** (опция **opt-in**, по умолчанию
`ocr.enabled: false` — без неё поведение 0.20.0 байт-в-байт). Включите
секцию `ocr` в профиле (`enabled: true`, `provider: deepseek`,
`api_key_env: DEEPSEEK_API_KEY`, `base_url: https://api.deepseek.com/v1`,
`timeout_s: 180`, `max_chars: 12000`, `purpose: text_recognition |
rich_layout_recognition`, `fallback_vision: true`, `min_text_chars: 20`,
`max_file_bytes: 104857600`) и задайте ключ в переменной окружения. Тогда
входящее фото MAX (`PHOTO`) распознаётся: при тексте ≥ `min_text_chars` к
ходу добавляется `[Текст на изображении: …]` (подпись сохраняется, vision
не вызывается), иначе при `fallback_vision` — прежний
`[Изображение: …]`. С 0.23.0 так же обрабатываются **входящие документы
MAX** (`DOCUMENT`: PDF/DOC/DOCX/PPT/PPTX и изображения) → `[Текст из файла:
…]`; без OCR/для неподдерживаемого формата/при сбое — заглушки
`[Пользователь прислал файл «имя»; …]`, ход не падает. Подсказка
«таблица»/`table` (по границе слова) включает `rich_layout_recognition`,
при коротком результате — один повтор `text_recognition`. Вручную:
`prokop ocr photo.webp --json`, `prokop ocr doc.pdf --json`,
`prokop ocr table.png --layout`; `--max-chars` — 200..200000; агенту —
инструмент `ocr_recognize` (тулсет `ocr`, `toolsets.enabled: [core, ocr]`).
Форматы PDF/DOC/DOCX/PPT/PPTX и PNG/JPEG/WebP/GIF/BMP/TIFF — по
возможностям DeepSeek OCR API; лимиты 100 MiB / 1000 страниц / 180 с,
тариф провайдера $0.225/1000 страниц. **Файлы уходят в DeepSeek (вне РФ)** —
для РФ-контура оставляйте vision GigaChat/локальные варианты. Ограничения:
один движок, без кэша; `rich_layout_recognition` на скриншотах может
вернуть только image-бокс; у документа обрабатывается только первое
вложение; голос/видео/аудио MAX в OCR не идут; `auxiliary.vision` не
менялся.

**Как попросить Прокопия проверить почту / отправить письмо?**
С 0.22.0 есть опция **`mail`** (по умолчанию выключена:
`mail.enabled: false`). Включите секцию `mail` в профиле
(`enabled: true`, `allow_write` — только если нужно отправлять/менять
флаги, по умолчанию `false`), положите `mail.json` (`default` + `accounts`
с `login`, `password`, опционально `imap_host`/`imap_port`,
`smtp_host`/`smtp_port`, `smtp_starttls`, `from_name`) в
`<профиль>/secrets/mail.json` (`chmod 600`) или укажите путь/`MAIL_CREDS`,
и добавьте `mail` в `toolsets.enabled` (`[core, mail]`). Агенту доступны
9 инструментов `mail_*` (`mail_accounts`, `mail_folders`, `mail_list`,
`mail_search`, `mail_read`, `mail_attachments`, `mail_flag`, `mail_move`,
`mail_send`); вручную — `prokop mail accounts|folders|list|search|read|flag|send`
(`--json`), `prokop doctor` (чек «почта»). Чтение не ставит `\Seen`,
вложения — только внутри рабочей области. Ограничения: без OAuth/XOAUTH2
(логин/пароль или пароль приложения), без IDLE/push, черновиков и правил;
CLI `mail move`/`mail attachments` нет (только инструменты). Пароли не
логируются. **MAX-бот:** при `gateway.platforms.max.allow_all: true` не
включайте `allow_write: true` без `allowed`/`allowed_chats` — иначе любой
отправитель сможет слать письма.

**Что с Яндекс.Календарём?**
С 0.22.0 есть опция **`calendar`** (по умолчанию `calendar.enabled: false`):
работает с Яндекс.Календарём по CalDAV. Включите секцию `calendar`
(`enabled: true`, `provider: yandex`, `allow_write: false` по умолчанию,
опционально `credentials_path`), положите `yandex_calendar.json`
(`refresh_token`, `client_id`, `client_secret`, `access_token`,
`expires_at`; `home`/`redirect_uri` сохраняются) в
`<профиль>/secrets/yandex_calendar.json` (`chmod 600`) или укажите env
`YANDEX_CALENDAR_CREDS`, добавьте `calendar` в `toolsets.enabled`.
Агенту доступны 8 инструментов `cal_*` (`cal_calendars`, `cal_events`,
`cal_event_get`, `cal_today`, `cal_week`, `cal_create`, `cal_update`,
`cal_delete`); вручную — `prokop calendar list|events|today|week|create|update|delete`
(`--json`), `prokop doctor` (чек «календарь»). Запись — только при
`allow_write: true`, удаление — ещё и `--confirm`/`confirm: true`.
Токены обновляются автоматически (OAuth refresh, атомарная запись под
блокировкой); при отказе refresh_token — «нужна повторная авторизация».
Ограничения: только `provider: yandex`, без Я.Диска/материалов, импорта
ICS, MKCALENDAR, приглашений (`ATTENDEE`), воркера напоминаний и
развёртывания RRULE-серий; произвольные TZ не поддерживаются (MSK + карта
11 зон при чтении); повторяющиеся события показываются мастером. **MAX:**
при `allow_all: true` не включайте `allow_write: true` без
`allowed`/`allowed_chats`.

**Почему бот не помнит прошлые сессии / что делал 3 дня назад?**
Память 3.0 в 0.19.0 по умолчанию **выключена** (opt-in): включите
`memory.sessions.enabled: true` в профиле — тогда ходы CLI/chat/TUI/gateway/
`tasks` пишутся в журнал `state.db` (`message_meta` + `session_summaries` без
LLM), а recall понимает «сегодня/вчера/3 дня назад/неделю назад» и
подставляет блок «Из прошлых сессий:» в контекст. Для памяти чатов/каналов
включите ещё `memory.sources.enabled: true` (данные в `sources.db`, текст
сообщений не хранится; инструменты `source_note`/`source_read`). Проверить:
`prokop sessions recall "что делал 3 дня назад" --json`, `prokop sessions
summary <id>`, `prokop memory sources list`, `prokop doctor` (чек «память
3.0»). Выключено — поведение 0.18.1 байт-в-байт. Без LLM-саммаризации,
embeddings и web-UI; `graph`-ходы через `GraphRunner` журнал не пишут.

**Что исправлено в 0.24.0 по независимому аудиту?**
Шесть групп: (1) `mail move` больше не удаляет чужие письма — `UID MOVE`
или `UIDPLUS` + `UID EXPUNGE <uid>`, иначе отказ без мутаций; (2) `calendar
update` патчит исходный ICS и сохраняет `ATTENDEE`/`EXDATE`/`RECURRENCE-ID`/
`X-*`/VALARM, поиск идёт через REPORT UID по фактическому href; (3) cron не
перезаписывает повреждённый/недоступный `jobs.json` (есть `jobs.json.bak` и
`store_error`), хранит состояние запуска и outbox доставки, отклоняет
prompt-only без `opencode…` и неподдерживаемые цели; (4) журнал задач читает
`OSError` без падения; (5) в зависимостях `tzdata`, неизвестная зона recall
логирует warning; (6) CI ставит `src[dev,docs]`, hygiene не ловит тесты,
Dockerfile разделён на test/runtime. Ограничения: cron остаётся at-least-once
(при падении виден `interrupted`), outbox без TTL/лимита попыток (добавлены в
0.26.0), legacy prompt-задания остаются в очереди с предупреждением. Проверка:
`prokop cron tick --json`, `prokop doctor`, `python -m pytest tests -q` (5019
passed, 3 skipped).

**Что изменилось в 0.26.0 (планировщик и доставка)?**
Второй `cron tick` больше не прерывает живой запуск: владелец продлевает
аренду, а после её истечения запуск помечается `failed`/`interrupted` без
повторного эффекта. Устаревший исполнитель не перезаписывает результат и не
создаёт доставку (`stale_completions`). Outbox хранит число попыток и время
следующей отправки: backoff от 30 с с удвоением до 3600 с, не более 5 попыток
и 24 ч; после исчерпания запись остаётся `dead` с причиной
(`max_attempts`/`ttl_expired`), а ID задания виден в `delivery_exhausted`.
После перезапуска расписание повторов сохраняется. Для `local` повтор
перезаписывает тот же файл по `run_id`; для неидемпотентного получателя
падение после отправки до подтверждения может дать дубликат
(`duplicate_possible`). Перед обновлением остановите старый тикер.

**Что изменилось в 0.27.0 (правка события календаря)?**
`prokop calendar update` (и инструмент `cal_update`) передаёт в CalDAV только
явно изменённые поля. Правка заголовка, описания, места или времени больше
не перегенерирует будильники: `VALARM` с `ACTION:EMAIL`, `REPEAT`,
`DURATION`, параметрами `TRIGGER` и `X-*`, а также `ATTENDEE`, `EXDATE`,
`CATEGORIES` и неизвестные `X-*` сохраняются дословно. Если передать
`reminders` явно (включая пустой список), набор напоминаний заменяется
простыми `DISPLAY`-будильниками, как раньше. Проверка: `prokop calendar
update <uid> --summary "..."` и повторное чтение события.

**Как включить режим размышления (reasoning_effort)?**
С 0.25.0 задайте `model.reasoning_effort: low|medium|high` в профиле (или
`router.models.<name>.reasoning_effort` — он перекрывает глобальное значение
на маршруте; при `null` остаётся глобальное). Для вспомогательной модели
зрения есть `auxiliary.vision.reasoning_effort`. Допустимы только `low`,
`medium`, `high` (иное значение — `ConfigError`); `null`/пусто — поле не
отправляется. Поддерживают OpenAI-совместимое поле `openai-compatible`,
`openrouter`, `deepseek`, `gigachat`; `anthropic-messages`, `ollama` и
плагины без `supports_reasoning: true` поле не получают (warning в лог).
Reasoning из ответа не уходит в журнал/API; в трассе `full` маскируются
секреты, `metadata` вырезает reasoning, `redacted` усекает текст. Проверка:
`prokop --json turn "..."` (параметр уходит в запрос), `python -m pytest
tests/test_loop.py tests/test_providers.py tests/test_gateway_vision.py -q`.
Ограничения: форматы Anthropic `thinking` не реализованы, показ/стриминг
мыслей оператору и оценка стоимости reasoning — вне 0.25.0.

## Модели и провайдеры

**Какие модели поддерживаются?**
Любые через слой провайдеров. По умолчанию — DeepSeek (`deepseek-chat`). Профиль
провайдера задаёт режим API, базовый URL и переменные ключа.

**Можно ли сменить модель без правки кода?**
Да — это одно из ключевых свойств: модель/провайдер переключаются настройкой,
код не меняется.

**Можно ли подключить локальную модель (например, Ollama)?**
Архитектура провайдеров это позволяет (встроенный профиль `ollama`); укажите
`base_url` локального сервера и модель.

**Как подключить GigaChat?**
С 0.23.0 в ядре есть встроенный профиль `gigachat` (алиасы
`gigachat-proxy`, `giga`): OpenAI-совместимый `base_url:
http://127.0.0.1:8787/v1`, ключ из `GIGACHAT_PROXY_KEY`, `supports_vision:
true`. Нужен запущенный `gigachat-proxy` (`SERV_AGENTS`, `127.0.0.1:8787`);
в конфиге профиля укажите `model.provider: gigachat`, `model.model:
GigaChat-2-Max`, `model.api_key_env: GIGACHAT_PROXY_KEY` (или передайте
`--provider gigachat --model GigaChat-2-Max`). Ручной entry-point плагин
больше не нужен.

## Использование

**Как пользоваться через opencode?**
MCP-сервер `prokop` даёт инструменты `prokop_agent_turn`, `prokop_agent_schedule_job`,
`prokop_agent_list_jobs`, `prokop_agent_run_ticker`, `prokop_agent_run_command`.
В переключателе агентов есть агент **prokop**. После правки конфига перезапустите opencode.

**Что такое `SOUL.md`?**
Каноническая личность агента `prokop` (характер, ценности, стиль, границы). Источник
идентичности; технические правила исполнения — в конфиге агента.

**Можно ли добавить свои инструменты?**
Да — инструменты регистрируются декларативно через `prokop.tools.register(...)`.

**Где хранятся данные (сессии, задания)?**
В домашнем каталоге профиля — по умолчанию `~/.prokop` (переопределяется `PROKOP_HOME`).

## Безопасность

**Куда кладутся секреты?**
Только в переменные окружения или `.env` (он в `.gitignore`). Секреты не пишутся в код,
логи и артефакты.

**Есть ли защита от опасных команд?**
Да: у инструментов есть разрешения и **жёсткий блок-лист** опасных команд
(рекурсивное удаление корня, `mkfs`, `dd` на блочные устройства, fork-бомба и т.п.),
не выполняемых даже в «свободном» режиме.

**Можно ли использовать в продакшене?**
Ядро проверено тестами и контейнерной установкой. Для продакшена добавьте свои практики
(управление секретами, мониторинг, лимиты). Статус версий — в `CHANGELOG.md`.

## Разработка и вклад

**Где спецификация?**
Поведенческая спецификация — в `openspec/`, продуктовая — `docs/PRODUCT_SPEC.md`.

**Как прогнать тесты?**
```bash
cd src && python -m pytest tests -q
```

**Куда сообщать об ошибках и предлагать изменения?**
Через issues / pull requests репозитория `github.com/yaugust939/prokop`.

**Дорожная карта?**
`docs/PRODUCT_SPEC.md`, раздел «Роадмап»: Docker- и SSH-бэкенды уже есть
(**opt-in**: уровни изоляции у Docker, удалённый хост у SSH), впереди —
серверлесс, внешняя память, TUI/CLI, стабильный 1.0.
