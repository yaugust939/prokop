# prokop — руководство

Практическое руководство: установка, быстрый старт, конфигурация, использование
(как библиотека и через opencode), примеры и устранение неполадок.

---

## 1. Установка

Требуется **Python 3.11+**.

### Из репозитория (для разработки)
```bash
git clone https://github.com/yaugust939/prokop.git
cd prokop
pip install -e src
```

### Проверка установки
```bash
python -c "import prokop; print(prokop.__version__)"   # 0.32.0
```

### Документы PDF/DOCX (optional extra `docs`)
```bash
pip install -e "src[docs]"   # reportlab>=4,<6 + python-docx>=1.1,<2
```
Без extra `docs` работает HTML, а PDF/DOCX возвращают понятную ошибку с
подсказкой установить extra; ядро зависит только от `httpx` и `PyYAML`.

### Контейнер (чистая установка)
```bash
docker build -t prokop:clean .     # клонирует репо, ставит пакет, гоняет тесты
docker run --rm prokop:clean       # сообщает установленную версию
```

## 2. Быстрый старт

### Ключ модели
Для живых ходов нужен ключ провайдера (по умолчанию — DeepSeek):
```bash
export DEEPSEEK_API_KEY=sk-...
```
или положите его в `src/.env` (файл в `.gitignore`, в git не попадает):
```
DEEPSEEK_API_KEY=sk-...
```

### Первый ход
```bash
python src/smoke_live.py
```

Программно:
```python
import asyncio
from prokop.providers.registry import ProviderRegistry
from prokop.transport.http_transport import ChatCompletionsTransport
from prokop.loop.turn import AgentTurn

async def main():
    reg = ProviderRegistry(); reg.discover()
    transport = ChatCompletionsTransport(reg.get("deepseek"), api_key="sk-...")
    turn = AgentTurn(transport=transport, model="deepseek-chat",
                     provider="deepseek", identity="Полезный ассистент.")
    print((await turn.run("Привет!")).final_response)

asyncio.run(main())
```

### Ход с инструментом
См. `src/e2e_live.py` — регистрирует инструмент `multiply` и проверяет,
что агент сам его вызывает (полный цикл «модель → тул → модель»).

## 3. Конфигурация

- **Провайдер/модель** — через слой провайдеров (`prokop.providers`). Профиль
  задаёт имя, режим API, базовый URL, переменные ключа. Смена модели — без правки кода.
- **Домашний каталог** — по умолчанию `~/.prokop`; переопределяется `PROKOP_HOME`.
- **Имя профиля** (`PROKOP_PROFILE`, по умолчанию `default`; пустое значение — тоже `default`) — один безопасный сегмент каталога: буквы (включая кириллицу), цифры, `_`, `-`, `.` до 64 символов; не `.`/`..`, без разделителей пути, пробелов, NUL и имён устройств Windows (`CON`, `NUL`, `COM1`…). Недопустимое имя — ошибка пользователя без создания каталогов. С 0.30.0 политика путей и инструменты `send_file`/`ocr_recognize` отказывают в доступе к каталогу другого профиля в том же `PROKOP_HOME` (включая ещё не созданный); исключение — существующий общий файл верхнего уровня вроде `tasks.md`. Сессии, память, гейты, cron и состояние шлюза хранятся раздельно по профилям. `paths.resolve_home(absolute_path)` — внутренний контракт для готового каталога профиля, не для имени из окружения.
- **Секреты** — только через переменные окружения / `.env`.

### Субагенты

Делегирование выключено по умолчанию; включение — одна строка в профиле:

```yaml
subagents:
  enabled: true
  max_depth: 2                 # 1..5, глубже — отказ
  orchestration_enabled: true  # ребёнок-оркестратор может делегировать дальше
```

Все поля (значения по умолчанию сохраняют текущее поведение агента):

| Поле | По умолчанию | Смысл |
|---|---|---|
| `enabled` | `false` | подключает инструмент `delegate` (набор `subagents`) |
| `max_depth` | `1` | глубина вложенности 1..5 (приводится к границам) |
| `orchestration_enabled` | `false` | роль «оркестратор» получает `delegate` обратно |
| `max_children` | `4` | потолок одновременных детей у одного родителя |
| `child_model` | `null` | модель ребёнка; `null` — наследовать модель родителя |
| `child_memory` | `"off"` | `off` — своей памяти нет; `inherit` — read-only память родителя |
| `child_iteration_budget` | `null` | итерации одного ребёнка (`null` — без лимита) |
| `child_wall_seconds` | `null` | время одного ребёнка, секунды |
| `child_cost_budget` | `null` | потолок стоимости одного ребёнка |
| `tree_iteration_budget` | `null` | итерации всего дерева порождений |
| `tree_wall_seconds` | `null` | время всего дерева |
| `tree_cost_budget` | `null` | стоимость всего дерева |
| `tree_max_children` | `null` | потолок порождений дерева |
| `delivery_max_turns` | `3` | ходов-доставок сводки за проход |
| `verify` | `"off"` | режим проверки сводки: `off`, `self` или `reviewer` |
| `verify_model` | `null` | модель проверяющего; `null` — модель ребёнка/родителя |

Что происходит при включении: `delegate` появляется в схемах последним; ребёнок
исполняется изолированным ходом (своя история, транспорт и системный промпт,
тулсеты родителя без заблокированных, память по умолчанию своя); бюджеты ребёнка
и дерева списываются в исполнении (тарифы — из обвязки доступа); сводка приходит
отдельным ходом как user-сообщение, в `--json` — блок `usage.subagents` (включая
`delivered`/`lost`). При `enabled: false` набор `subagents` выключен даже при
явном `toolsets.enabled`.

### Модельный роутер (opt-in)

Роутер выбирает модель и провайдера по виду задачи, переключает fallback при
ошибках и считает стоимость по `usage`. По умолчанию выключен
(`enabled: false`): без секции `router` поведение 0.10.0 не меняется. Явные
`--model`/`--provider` и TUI идут по явному выбору (без роутера).

```yaml
router:
  enabled: false                  # opt-in: поведение 0.10.0 и gate baseline не меняются
  long_context_tokens: 24000      # порог оценки контекста (целое > 0)
  fallback_on: [transient, billing]  # значения ErrorKind; local запрещён
  models:                         # каталог: имя -> описание
    deepseek-chat:
      provider: deepseek          # имя/алиас из реестра провайдеров
      context_length: 128000      # опц., нужно для long_context
      vision: false               # опц., по умолчанию false
      input_per_1k: 0.3           # опц. пара; нет обоих — цена НЕИЗВЕСТНА (не 0)
      output_per_1k: 1.2
      max_tokens: 4096            # опц.
      temperature: null           # опц.
      reasoning_effort: null      # опц.
  routes:                         # task_kind -> упорядоченная цепочка (fallback)
    text: [deepseek-chat]
    code: [deepseek-reasoner, deepseek-chat]
    long_context: [deepseek-chat]
    tools: [deepseek-chat]
    vision: [deepseek-vl]
    subagent: [deepseek-chat]
  budget:
    session_limit: null           # float > 0 или null (единицы тарифа, без валюты)
    daily_limit: null
    on_exhausted: refuse          # refuse (по умолчанию) | downgrade
```

Правила:

- разбор строгий: неизвестный ключ любого уровня, неизвестный `task_kind` в
  `routes`, модель в `routes` не из `models`, неизвестный провайдер (при
  переданном реестре), неполная/отрицательная пара цен, `local` в
  `fallback_on`, `on_exhausted` вне `refuse|downgrade`, `long_context_tokens <= 0`
  → `ConfigError` (код CLI 1); `enabled: true` требует непустые `models` и
  `routes.text`;
- классификатор локальный (без сети/LLM/эмбеддингов): `TaskRequest(text,
  has_tools, has_vision, is_subagent, context_chars)`;
  `estimate_tokens(chars) = max(1, chars // 3)`; приоритет `vision >
  long_context > subagent > tools > code > text`, маркеры кода RU/EN. В
  реальном ходе `has_tools` выставляется по наличию схем инструментов
  (`bool(schemas)`): ход с инструментами классифицируется как `tools`
  (приоритет `tools` выше `code`/`text`), без инструментов — `code`/`text`;
  у субагента `is_subagent=True` (приоритет выше `tools`);
- выбор: `routes[kind]`, иначе `routes.text` (`route:default-text:<kind>#N`);
  кандидат отбрасывается с причиной `no_key:<provider>`,
  `unsupported_api:<mode>`, `no_vision`, `no_context_length`,
  `context_length`, `no_price` (активен бюджет); нет кандидатов —
  `RoutingError` с причинами;
- fallback: ошибка классифицируется (`transient`, `billing`, ...); вид из
  `fallback_on` переключает на следующий кандидат в том же вызове и пишет
  `fallback {from, to, error_kind}`, отказавший кандидат не возвращается до
  конца хода; `local` и прочие не переключают; цепочка исчерпана — последняя
  ошибка; системный промпт при fallback не пересобирается;
- стоимость: `tokens_in * input_per_1k / 1000 + tokens_out * output_per_1k /
  1000` в единицах тарифа профиля; нет пары цен — `cost: null`/`cost_known:
  false`, не `0`; списывается только известная цена;
- бюджет: `session_limit` (память сессии) и `daily_limit` (ledger
  `<home>/usage/cost.json`: `{"date": "YYYY-MM-DD", "spent": float}`, при
  использованном даунгрейде добавляется `"downgrade_used": true`; атомарная
  запись под `FileLock`, дата по часовому поясу профиля). При исчерпании до
  вызова модели: `refuse` — `BudgetExhaustedError`/код 2 и текст «бюджет
  исчерпан» (транспорт не вызывается), `downgrade` — самая дешёвая допустимая
  модель маршрута (без цены не кандидат) и **один** разрешённый вызов на ней
  (включая переход между ходами CLI/чата), затем при том же исчерпании отказ;
  дороже cheapest под даунгрейдом не вызывается; `models route` — предпросмотр
  без применения ledger и без списаний;
- субагенты: без явного `child_model`/`verify_model` ребёнок идёт по маршруту
  `subagent`; явная модель важнее роутера;
- при включённом роутере `turn --json` добавляет `usage.cost`,
  `usage.cost_known`, `usage.models`, `usage.fallbacks` и верхний
  `route{task_kind, model, provider, reason}`; `usage.tokens_in/out` — сумма по
  моделям; без секции `router` JSON идентичен 0.10.0; в журнале прогонов —
  события `model.route`, `model.fallback`.

Команды (локальные, без сети и ключа):

```bash
prokop models list [--json]                      # каталог моделей и маршрутов
prokop models route "напиши функцию на python" --json  # task_kind/model/provider/reason/chain
prokop models route "привет" --tools --json      # флаги: --tools/--vision/--subagent/--tokens N
prokop usage [--json]                            # дневной расход из ledger
prokop doctor --json                             # чек router: выключен / включён / предупреждение
```

Границы 0.11.0: LLM-классификатор, автообновление прайса, роутинг TUI и явных
`--model`/`--provider` не входят; прайс задаёт профиль.

### Терминальный бэкенд (Docker, opt-in)

Команды инструмента `run_command` и условие `until_bash` исполняет бэкенд,
выбранный секцией `backends` профиля. По умолчанию — `local` (подпроцесс на
хосте). Контейнер включается только явно; тихого отката на `local` нет: если
Docker выбран, но выключен или недоступен, команда возвращает
`{ok: false, error, hint}`, а не исполняется на хосте.

```yaml
backends:
  type: docker          # local (по умолчанию) | docker | ssh
  enabled: true         # false у выбранного docker — ошибка, а не откат
  docker:
    image: python:3.12-slim       # допускается закрепление @sha256:…
    level: workspace              # restricted | workspace | privileged
    network: none                 # none | bridge (host — только privileged)
    user: "1000:1000"             # обязателен на уровне restricted
    pids_limit: 256
    cpus: "2"
    memory: 1g
    mounts:                       # дополнительные bind-монтирования
      - source: /host/data
        target: /data             # путь внутри контейнера; /workspace занят
        read_only: true
```

| Уровень | Сеть | Рабочая копия | Корень | Capabilities | `user` |
|---|---|---|---|---|---|
| `restricted` | `none` | только чтение | только чтение | сброшены (`--cap-drop ALL`, `no-new-privileges`) | обязателен |
| `workspace` | `none` (`bridge` по запросу) | чтение-запись | только чтение + `tmpfs` | сброшены | по желанию |
| `privileged` | `bridge` (`host` допустим) | чтение-запись | запись | не сбрасываются | по желанию |

Уточняющие поля сужают уровень, но не расширяют его: `network: host` вне
`privileged` и `read_only: false` вне `privileged` — ошибка конфигурации.

Что происходит при включении:

- рабочая копия (`PROKOP_WORKSPACE` или текущий каталог) монтируется в
  `/workspace`, а `cwd` команды отображается в `/workspace/<путь>`; выход за
  корень — инфраструктурная ошибка, контейнер не запускается;
- окружение задаётся именами (`-e NAME`): значения и `os.environ` в контейнер
  не попадают, секретов в argv нет;
- вывод декодируется как UTF-8 и обрезается как у локального бэкенда (полный
  текст — в файле-свалке с правами `0600`);
- код `125` (сбой docker CLI/демона) — инфраструктурная ошибка, `126`/`127` —
  обычный код команды; таймаут снимает контейнер (`docker rm -f`);
- в ответе `run_command` появляется поле `backend: "docker"` (для `local` поля
  нет), поэтому старые потребители ответа не меняются;
- команда стоит ≈0.3–1 с дороже локальной (запуск контейнера), образ
  `python:3.12-slim` при первом запуске может скачиваться.

Диагностика:

```bash
prokop doctor    # чек «docker»: бэкенд, CLI, ответ демона (проба ≤ 3 с), уровень, образ
```

Недоступный Docker в `doctor` — предупреждение (`-- docker: предупреждение: …`),
а не сбой: код возврата остаётся `0`.

Предупреждения:

- **`until_bash` на уровне `restricted` может падать.** Рабочая копия там
  смонтирована только на чтение (`:ro`), поэтому условие, которому нужно писать
  в неё (маркер, временный файл), вернёт ненулевой код. Условия держите
  читающими или выбирайте уровень `workspace`.
- **Windows и bind mount.** Путь идёт через Docker Desktop: запятая или кавычка
  в пути и UNC-путь (`\\server\share`) отклоняются валидацией, права файлов
  внутри контейнера отличаются от хостовых, на больших деревьях медленнее, чем
  на Linux.
- **Изоляция ≠ песочница.** Уровни ограничивают сеть, файловую систему и
  capabilities контейнера, но `privileged` не ограничен по записи и сети; слой
  `security` фильтрует команды, а не изолирует процессы.

### Терминальный бэкенд (SSH, opt-in)

Третий тип рядом с `local` и `docker`: команды `run_command` и условие
`until_bash` исполняются на удалённом хосте системным клиентом `ssh` через
`subprocess` (paramiko и новые зависимости не нужны). Включение только явное;
тихого отката на `local` нет: если ssh выбран, но выключен, не настроен или
клиент недоступен, команда возвращает `{ok: false, error, hint}`.

```yaml
backends:
  type: ssh                 # local (по умолчанию) | docker | ssh
  enabled: true             # false у выбранного ssh — ошибка, а не откат
  ssh:
    host: srv.example.com   # обязателен: имя, IP или [IPv6]; не с «-», без «@»
    port: 22                # 1..65535 (-p)
    user: deploy            # необязателен (-l); без него — пользователь ssh
    identity_file: "~/.ssh/id_ed25519"   # файл должен существовать; в argv — только путь
    remote_workdir: /srv/w  # обязателен: абсолютный POSIX-путь на сервере
    known_hosts: "~/.ssh/known_hosts"    # необязателен; каталог должен существовать
    strict_host_key_checking: yes      # yes (по умолчанию) | accept-new | no
    connect_timeout: 10     # 1..60 секунд (-o ConnectTimeout)
    ssh_bin: [ssh]          # клиент; в тестах — [python, fake_ssh.py]
    ssh_options:            # белый список -o: ProxyJump, ServerAliveInterval,
      ProxyJump: bastion    # ServerAliveCountMax, TCPKeepAlive, ConnectionAttempts
```

Что происходит при включении:

- каждая команда — новый процесс `ssh -T -o BatchMode=yes -o
  StrictHostKeyChecking=<режим> …` (без TTY, без интерактивных запросов
  пароля и парольной фразы, stdin закрыт); после хоста в argv ровно один
  элемент — собранная удалённая команда;
- удалённая команда: `cd '<remote_workdir>/<rel>' || { echo
  prokop:remote-workdir-missing >&2 ; exit 1 ; } && exec '<argv0>' …`, каждый
  элемент цитируется отдельно (`shlex.quote`), поэтому `;`, `&&`, `$(…)`,
  кавычки и пробелы остаются одним словом и не исполняются оболочкой;
  удалённой стороне нужна POSIX-оболочка (`sh`, `bash`, `dash`); если
  каталога на сервере нет, ветка `||` печатает маркер и выходит с кодом `1` —
  по маркеру бэкенд отличает «каталога нет» от кода удалённой команды;
- `cwd` команды (локальный путь внутри рабочей копии) отображается
  относительным путём в `remote_workdir`; `cd <путь>` меняет только
  отслеживаемый каталог и соединения не открывает; выход за корень рабочей
  копии — инфраструктурная ошибка. **Файлы не синхронизируются**: код и данные
  должны уже лежать на сервере;
- окружение не форвардится: непустой `env` — инфраструктурная ошибка;
  `os.environ` клиенту целиком не передаётся (только `PATH`, `HOME`,
  `SSH_AUTH_SOCK` и т. п. + UTF-8-режим вывода), секретов в argv нет; файл
  ключа передаётся только путём `-i`, его содержимое не читается и не
  попадает в ошибки;
- `ssh_options` — белый список: `ProxyCommand`, `LocalCommand`,
  `PermitLocalCommand`, `KnownHostsCommand`, `Match`, `Hostname` отклоняются
  ошибкой с именем ключа (это локальное исполнение кода из конфигурации),
  опция вне списка — с перечнем допустимого;
- вывод декодируется как UTF-8 и обрезается как у локального бэкенда (полный
  текст — в файле-свалке с правами `0600`); таймаут убивает дерево процессов
  клиента (`timed_out`, код `-1`);
- в ответе `run_command` появляется поле `backend: "ssh"` (для `local` поля
  нет).

Коды и категории ошибок (`255` зарезервирован клиентом под сбой соединения и
разбирается по stderr):

| Код / признак stderr | Что значит | Что делать |
|---|---|---|
| `0..254` | код удалённой команды | — |
| `255` + `network` | хост недоступен, DNS, таймаут/отказ соединения | проверить `host`, `port`, сеть |
| `255` + `auth` | `Permission denied` и т. п. | проверить `user` и ключ на сервере |
| `255` + `host_key` | ключ хоста не подтверждён | `ssh-keyscan` (ниже) или `accept-new` |
| `255` + `identity` | ключ не прочитан (`Load key`, права) | проверить `identity_file` и права |
| `255` + `config` | клиент не принял конфигурацию | проверить `~/.ssh/config` |
| `255` без признака | причина не распознана | результат команды с кодом `255` |
| маркер `prokop:remote-workdir-missing` (код `1`, любой код) | каталога нет на сервере | синхронизировать воркспейс |

`OSError` при запуске клиента — инфраструктурная ошибка «не удалось запустить
ssh»; в `run_command` любая `InfrastructureError` отдаётся как
`{ok: false, error, hint}` с подсказкой по `backends.ssh`. Политика
(`DENY`/`ASK`) по-прежнему применяется до бэкенда.

Первые шаги:

```bash
# 1) положить ключ хоста в known_hosts: strict_host_key_checking: yes по умолчанию
ssh-keyscan -p 22 srv.example.com >> ~/.ssh/known_hosts
#    для нового стенда можно явно strict_host_key_checking: accept-new

# 2) проверить настройки без сети: клиент и разбор его конфигурации (ssh -G)
prokop doctor
# OK ssh: deploy@srv.example.com:22, ключ /home/deploy/.ssh/id_ed25519, known_hosts yes, remote_workdir /srv/w
```

Диагностика и ограничения:

- чек `ssh` в `doctor` не открывает соединение: ищет клиент из `ssh_bin` по
  `PATH` окружения команды и опрашивает `ssh -G <host>` (потолок 3 с; окружение
  пробы — тот же белый список, что у бэкенда, а не всё `os.environ`), ключ не
  читается; не выбран — `OK ssh: не выбран (backends.type: <тип>)`;
  недоступный клиент, выключенный бэкенд, битая секция и ненулевой код —
  предупреждение (`-- ssh: предупреждение: …`), код возврата остаётся `0`;
- **синхронизации воркспейса нет** — код должен быть на удалённом хосте,
  иначе префикс `cd` напечатает маркер `prokop:remote-workdir-missing` и
  бэкенд поднимет ошибку «воркспейс не синхронизирован» (код оболочки `1`);
- **нужна `sh`/`bash`/`dash`** на удалённой стороне; `csh`/`fish` не
  поддерживаются;
- **env не передаётся** (SSH не форвардит переменные без `SendEnv`/`AcceptEnv`);
- **один процесс `ssh` на команду** (`ControlMaster`/мультиплексирования нет):
  каждая команда устанавливает новое соединение;
- **`level` и `command_timeout` не поддерживаются**: изоляцию даёт машина и
  учётная запись, таймаут — общий `backends.timeout` плюс `ConnectTimeout`;
- парольный вход, agent-форвардинг (`-A`) и проброс портов не поддерживаются
  (`BatchMode=yes`); флага `--backend` в CLI нет — выбор только секцией
  профиля.

### Верификация сводки

`subagents.verify` включает проверку результата ребёнка. По умолчанию `off` —
поведение не меняется. `self` — второй ход того же ребёнка (`SELF_CHECK_PROMPT`):
сводка остаётся от первого хода, `api_calls` суммируются. Расход проверки идёт
в общие счётчики ребёнка (`api_calls`/`tokens`/`cost`), а `usage.verify`
показывает `spawned=0` — проверка не бесплатна. `reviewer` — отдельный
`leaf`-ребёнок без инструментов (`max_iterations=1`, глубина как у проверяемого):
получает ЗАДАЧУ, МАТЕРИАЛ и СВОДКУ и возвращает JSON `{"ok", "issues",
"corrected"}`. Рекурсии нет, проверка идёт в границах бюджета дерева.

Отказ не блокирует доставку и не меняет `status`: к сводке добавляется блок
«Проверка: не пройдена (N замечаний)» с пунктами и «Предлагаемая правка: …»; в
графе тот же блок попадает в контекст зависимого шага. В `--json` при
включённой проверке появляется `usage.subagents.verify` (`mode`, `spawned`,
`api_calls`, `tokens_*`, `cost`, `ok`, `rejected`, `skipped`,
`skipped_reasons`). Пропуск проверки (предфильтр, бюджет, неразобранный
вердикт) пишется в журнал `prokop.subagents.verify` с причиной.

```yaml
subagents:
  enabled: true
  verify: reviewer          # off | self | reviewer
  verify_model: deepseek/deepseek-chat   # null — модель ребёнка/родителя
```

## 4. Использование

### Командная строка
После `pip install -e src` доступна команда `prokop` (точка входа
`prokop.cli.main:main`). Команды делятся на локальные — работают без ключа
модели и без сети — и сетевые.

| Команда | Что делает |
|---|---|
| `prokop doctor` | проверка окружения: профиль, запись, конфигурация, ключ модели, провайдеры, python, бинари `opencode` и `cua-driver` |
| `prokop config show` | действующая конфигурация профиля и путь к домашнему каталогу (файлы не изменяются) |
| `prokop sessions list` | сессии профиля (id, активность, число сообщений, модель) |
| `prokop sessions show <id>` | сообщения одной сессии |
| `prokop sessions search <запрос>` | полнотекстовый поиск по сообщениям |
| `prokop skills list` | навыки профиля из `<профиль>/skills` |
| `prokop providers list` | провайдеры моделей из реестра (режим API, переменная ключа) |
| `prokop models list [--json]` | каталог моделей и маршрутов секции `router` (локальная) |
| `prokop models route "<промпт>" [--tools] [--vision] [--subagent] [--tokens N] [--json]` | решение роутера без сети и ключа: `task_kind`, `model`, `provider`, `reason`, `chain` |
| `prokop usage [--json]` | дневной расход стоимости из ledger `<профиль>/usage/cost.json` (локальная) |
| `prokop voice transcribe <audio> [--json]` | распознать аудиофайл в текст (нужен `voice.enabled: true` и `voice.stt`) |
| `prokop voice say <текст> --out <файл> [--json]` | синтезировать текст в файл (нужен `voice.enabled: true` и `voice.tts`) |
| `prokop cron list` | задания планировщика |
| `prokop cron add --name N --schedule S [--prompt P \| --script X] [--no-agent] [--target локально\|opencode[:проект]]` | создать задание (prompt-only — только с `opencode…`; 0.24.0) |
| `prokop cron tick` | исполнить наступившие задания (один тик; `--json`: `store_error`, `delivery_errors`, `delivery_pending`, `delivery_exhausted`, `interrupted`, `active`, `stale_completions`, `warnings`) |
| `prokop mcp list` | настроенные MCP-серверы с признаком включённости |
| `prokop mcp tools <сервер>` | инструменты сервера (исходное имя → имя в реестре) |
| `prokop mcp call <сервер> <инструмент> --args '<json>'` | вызвать инструмент сервера |
| `prokop checkpoints list` | снимки состояния профиля |
| `prokop checkpoints create <путь>... [--label L]` | создать снимок |
| `prokop checkpoints restore <id> [--remove-extra]` | откатить состояние из снимка |
| `prokop checkpoints prune [--keep N]` | удалить старые снимки |
| `prokop security show` | действующие правила безопасности и границы слоя |
| `prokop security check "<команда>"` | решение по команде без выполнения |
| `prokop security audit [--limit N]` | журнал решений |
| `prokop ocr <file> [--layout] [--purpose ...] [--max-chars N] [--json]` | OCR текста/таблиц через DeepSeek OCR API (нужен `ocr.enabled: true`, 0.21.0) |
| `prokop memory list` | сохранённые факты профиля |
| `prokop memory search <запрос>` | поиск по памяти |
| `prokop memory forget <ключ>` | удалить факт |
| `prokop turn "<запрос>" [--model M] [--provider P]` | один ход агента |
| `prokop chat [--model M] [--provider P]` | линейный цикл ходов; выход по `exit`/`quit`/EOF |
| `prokop tui [--model M] [--provider P]` | терминальный интерфейс (нужен extra `tui`) |

Форматы и коды возврата:

- по умолчанию — краткий текст; флаг `--json` (до или после подкоманды) даёт
  валидный JSON в UTF-8 без экранирования кириллицы;
- `0` — успех, `1` — ошибка пользователя или конфигурации (в том числе
  неверные аргументы и отсутствие ключа), `2` — ошибка исполнения.

Модель берётся из `model.model` конфигурации профиля; при отсутствии —
ошибка с подсказкой (можно задать флагом `--model`). Ключ — из переменной,
указанной в `model.api_key_env`, иначе из `env_vars` профиля провайдера
(например `DEEPSEEK_API_KEY`).

### Внешние MCP-серверы
Ядро умеет быть MCP-клиентом: поднимает внешние MCP-серверы по stdio и
отдаёт их инструменты модели. Секция конфигурации профиля:

```yaml
mcp:
  servers:
    files:
      command: ["python", "-m", "my_mcp_server"]   # только список аргументов
      enabled: true                                # по умолчанию false
      env: {TOKEN: "..."}                          # опционально
      cwd: "/path/to/workdir"                      # опционально
      timeout: 30                                  # опционально, секунды
```

Правила:

- `command` — список аргументов; строковая форма не принимается (никакой
  склейки в командную строку);
- сервер выключен, если `enabled` не задан явно;
- инструменты доступны модели только если включён набор `mcp`
  (`toolsets.enabled: [core, mcp]`); имена в реестре — `mcp__<сервер>__<инструмент>`,
  вызов уходит серверу под исходным именем;
- недоступный сервер пропускается с предупреждением и не ломает остальные;
- MCP SDK не нужен: клиент реализован на стандартной библиотеке
  (JSON-RPC 2.0 поверх stdio, `src/prokop/mcp/`).

Проверка вручную — `prokop mcp list|tools|call` (см. таблицу команд).

### Снимки состояния и откат
```bash
prokop checkpoints create ./project --label "до правок"
prokop checkpoints list
prokop checkpoints restore <id>
```

Что снимается: файлы и каталоги (содержимое копируется, никаких теней ФС и
симлинков — одинаково на всех платформах). Служебные каталоги и файлы
(`.git`, `node_modules`, `__pycache__`, кэши, `*.pyc`, `*.egg-info`)
игнорируются. Снимки лежат в `<профиль>/checkpoints/`.

Безопасность отката:

- содержимое записанных файлов возвращается, отсутствующие файлы и каталоги
  воссоздаются;
- **лишние файлы не удаляются** — для этого нужен явный флаг `--remove-extra`
  (он затрагивает только файлы внутри снятых каталогов);
- перед восстановлением автоматически создаётся страховочный снимок текущего
  состояния, поэтому откат обратим (в отчёте возвращается его идентификатор);
- неизвестный идентификатор и несуществующий путь — ошибка с кодом `1`, файлы
  не изменяются.

Настройки в конфигурации профиля:

```yaml
checkpoints:
  enabled: true            # доступность инструмента агенту (по умолчанию true)
  max_entries: 20          # сколько снимков хранить (старые удаляются)
  max_file_bytes: 5242880  # потолок размера одного файла (5 МБ)
  ignore: ["*.log"]        # дополнительные шаблоны игнорирования
```

Агенту доступен инструмент `checkpoint` (`create`, `list`, `restore`,
`prune`) в наборе `checkpoints` — включается через
`toolsets.enabled: [core, checkpoints]`.

### Политики безопасности
```yaml
security:
  commands:
    deny:  ["curl *", "npm publish*"]   # запрет (сильнее разрешения)
    allow: ["rm -rf ./build"]           # снимает подтверждение
  paths:
    deny:  ["*/секреты/*"]              # ядро не тронет эти пути
    allow: ["*/секреты/readme.txt"]     # перекрывает запрет
  audit:
    enabled: true
```

Приоритет решений по команде: жёсткий блок-лист (запрет, не переопределяется)
→ `commands.deny` → `commands.allow` → детектор опасных команд (подтверждение)
→ разрешение. По пути: `paths.deny` → `paths.allow` → разрешение.

Политика путей применяется к операциям **самого ядра** — созданию снимков и
восстановлению из них; содержимое shell-команд статически не анализируется
(для команд работает политика команд).

Проверка и наблюдение:

```bash
prokop security show                    # правила + границы слоя
prokop security check "rm -rf ./build"  # ask: опасная команда (рекурсивное удаление)
prokop security audit --limit 20        # журнал решений
```

#### Журнал безопасности

`prokop --json security audit --limit 20` возвращает до 20 последних событий
из `<профиль>/logs/security.jsonl`, начиная с самого свежего. Чтение идёт
с конца блоками по 64 КиБ. Повреждённые строки и строки больше 1 МиБ
пропускаются. При записи слишком большого или несериализуемого события
ядро выдаёт предупреждение и продолжает операцию. Встроенной ротации нет.

С версии 0.28.0 журнал маскирует известные форматы секретов при записи и
просмотре, включая вложенные поля `apiKey`, `password`, `authorization`
и значения от шести символов из текущих переменных окружения с окончаниями
`KEY`, `TOKEN`, `SECRET`, `PASSWORD`. Произвольный текст может содержать
нераспознанные данные. Не передавайте секреты в аргументах команд.

На POSIX новый файл создаётся с правами до `0600`. Старые файлы и резервные
копии сохраняют исходное содержимое и права. Перед экспортом проверьте доступ
и состав данных. При обнаружении раскрытого ключа отзовите его и выпустите новый.

С 0.31.0 журнал ротируется под межпроцессной блокировкой: при превышении
`security.audit.max_bytes` (по умолчанию 10 МиБ) текущий файл становится
`security.jsonl.1`, старые сдвигаются до `.N` (`security.audit.backup_count`,
по умолчанию 5), лишние удаляются. `max_bytes: 0` отключает ротацию,
`backup_count: 0` оставляет только текущий файл. `security audit` читает
хвост из текущего файла и архивов. Пропуски записи (сбой диска, блокировки
или сериализации) учитываются в `logs/security.dropped.json` (best-effort) и
в памяти процесса; `security audit --json` показывает поле `dropped`, а текст
выводит предупреждение «пропущено записей аудита: N». Сбой аудита по-прежнему
не прерывает операцию, но теперь виден оператору.

### Резервные копии профиля

```bash
prokop backup create --out profile-backup.zip   # ZIP с manifest.json и SHA-256
prokop backup verify profile-backup.zip         # проверка целостности
prokop backup restore profile-backup.zip --to /path/to/new-profile-dir
```

Копируются регулярные файлы домашнего каталога профиля без симлинков,
`*.lock`, `*.tmp` и спутников SQLite `-wal`/`-shm`; базы `*.db` снимаются
согласованно через API backup (не-SQLite/повреждённые — как файл; занятая
база — ошибка за ограниченное время, без зависания). `verify` отклоняет
повреждённые файлы, лишние/недостающие записи, неверные `file_count`/`total_bytes`,
дубликаты путей без учёта регистра (`A.txt`/`a.txt`) и пути с `..`, `\`, `:`. `restore` пишет только в новый
пустой каталог, никогда — поверх активного профиля или его родителя/потомка,
проверяет SHA-256 каждого восстановленного файла и при ошибке не оставляет
частично восстановленный каталог. Архив не подписан: SHA-256 защищает от
случайного повреждения и подмены отдельного файла, но не от пересборки
манифеста.

**Границы:** это слой политик, а не песочница. Он не изолирует процессы и
файловую систему: разрешённая команда действует в пределах прав процесса.
Изоляция (Job Objects / namespaces / sandbox-exec) платформенно-специфична и
в это изменение не входит.

### Память
```yaml
memory:
  provider: file           # file (по умолчанию) | builtin | none | off
  options:
    max_records: 2000
    prefetch_limit: 5
    filename: memory.jsonl
```

Провайдер `file` подключён **по умолчанию**: без него `memory_save` не переживает
перезапуск процесса. Отключить — `provider: builtin` (или `none`/`off`): файл памяти
не читается и не пишется, но и не удаляется.

Хранилище — `<профиль>/memory/memory.jsonl`:

- **факты** пишет агент инструментом `memory_save` (ключ → значение);
- **дайджесты ходов** дописываются автоматически при синхронизации хода;
- **перед ходом** в пользовательское сообщение подгружается блок «Из постоянной памяти»
  (факты) и «Из истории ходов» (дайджесты); системный промпт не меняется, поэтому
  кэш префикса не ломается;
- **поиск и удаление** — `memory_search` и `memory_forget`; ключи сравниваются без учёта
  регистра и лишних пробелов, поэтому `forget("адрес")` удалит и факт `Адрес`;
- **лимиты**: ключ ≤ 256 символов, значение ≤ 4000; пустые ключ и значение отвергаются.

Наблюдение и чистка без кода:

```bash
prokop memory list
prokop memory search httpx
prokop memory forget стек
prokop doctor        # провайдер, путь, размер, способ отключения
```

Особенности: файл только дописывается (битые строки пропускаются, память не «падает»);
при превышении `max_records` хранилище уплотняется атомарно, и **сначала вытесняются
дайджесты ходов, факты — в последнюю очередь**; перед первой перезаписью рядом
сохраняется `memory.jsonl.bak`. Дайджесты содержат фрагменты запросов и ответов в
открытом виде — не храните в памяти секреты. Память лежит в профиле, а не в проекте.

Неизвестное имя провайдера в конфигурации даёт предупреждение в лог и
оставляет встроенную память: опечатка не ломает запуск.

### Память 3.0 (0.19.0, opt-in)

Память 3.0 — надстройка над файловой памятью и `state.db`: журнал сообщений
всех источников, детерминированные саммари сессий, recall прошлых сессий и
память чатов/каналов (`sources.db`). Всё выключено по умолчанию
(`enabled: false`) — без новых ключей поведение 0.18.1 сохраняется
байт-в-байт: журнал не пишется, `sources.db` не создаётся, набор инструментов
памяти прежний (`memory_save`, `memory_search`, `memory_forget`).

```yaml
# ~/.prokop/<профиль>/config.yaml
memory:
  provider: file
  sessions:
    enabled: true            # по умолчанию false — включить журнал/саммари/recall
    journal: true            # писать сообщения ходов в state.db
    summaries: true          # собирать саммари сессий
    summary_max_chars: 1200  # бюджет текста саммари
    recall_limit: 5          # сколько прошлых сессий поднимать
    recall_budget_chars: 800 # бюджет блока «Из прошлых сессий:»
    tool_summary_chars: 600  # сводка результата инструмента в журнале
    message_max_chars: 20000 # лимит текста сообщения user/assistant
    max_messages_per_session: 5000
    retention_days: 0        # 0 — хранение без автоочистки
  sources:
    enabled: true            # по умолчанию false — память чатов/каналов
    inject: true             # карточка источника в группы/каналы
    inject_dm: false         # карточка в ЛС (по умолчанию выкл)
    prompt_budget_chars: 600 # бюджет карточки источника
    max_participants_in_prompt: 10
    max_sources: 500
    max_participants: 2000
    chat_info: true          # один запрос chat_info на новый источник
    retention_days: 0
```

Секции строгие: неизвестный ключ или неверный тип — `ConfigError`, числовые
значения зажимаются в допустимые диапазоны.

**Что и куда пишется.**

- **Журнал сообщений (`TurnJournal` → `state.db`).** Единая точка записи хода:
  роли `user`, `assistant`, `tool` (`system` и `reasoning` не пишутся). В
  `message_meta` — `source` (`cli`/`chat`/`tui`/`gateway`/`task`/`graph`/
  `subagent`), `channel` (`max`/`telegram`/`vk`/`cli`/`local`), `chat_type`,
  `chat_id`, `thread_id`, `author_id`, `author_name`. `user` — оригинальный
  ввод без блока `<memory-context>`; `assistant` — текст и сокращённые
  отредактированные `tool_calls`; `tool` — однострочная сводка результата
  (`tool_summary_chars`), для `delegate` — `source="subagent"`. Новые
  сообщения — суффикс `result.messages` после переданной истории (при `resume`
  новый `user` не дублируется). Запись best-effort: ошибка журнала даёт
  WARNING без текста сообщения и не роняет ход. `SCHEMA_VERSION` `state.db`
  остаётся 2, таблица `messages` не менялась; добавлены аддитивные
  `message_meta`, `session_summaries` + FTS5 и триграммы.
- **Саммари сессий (`memory/session_summary.py`, без LLM).** Детерминированный
  текст фиксированного порядка: `Сессия`, `Источник`, `Период`, `Тема`
  (первые запросы user + ключевые слова), `Участники`, `Что сделано`
  (инструменты, файлы, ссылки), `Открытые вопросы`, `Факты`. Собирается после
  записи хода, по `sessions summary`, при дренаже gateway и лениво в recall;
  хранится в `session_summaries`.
- **Recall (`memory/recall.py`).** Понимает окно времени (RU/EN/ISO:
  «сегодня», «вчера», «позавчера», «N дней назад», «неделю назад», «на прошлой
  неделе», `YYYY-MM-DD`) или ищет по FTS саммари и сообщений; scope — `ALL`
  (операторский CLI), `LOCAL` (CLI/TUI/chat) или `source_key` (gateway-чат).
  Блок «Из прошлых сессий:» (дата, источник, число сообщений, тема/что
  сделано, редакция, бюджет `recall_budget_chars`) впрыскивается в
  пользовательское сообщение вместе с карточкой источника и фактами;
  системный промпт байт-стабилен.
- **Память источников (`memory/sources.py` → `<профиль>/sources.db`).**
  Таблицы `sources`, `participants`, `source_events`, `source_notes`,
  `source_meta`; ключ `source_key = "<platform>:<chat_type>:<chat_id>"`.
  Текст сообщений в `sources.db` **не хранится** — только id, имена/username,
  счётчики, метки времени, события и заметки. Gateway наполняет источник и
  участников на каждое нормализованное событие до фильтра адресации; MAX
  `bot_added`/`bot_removed` и Telegram `my_chat_member`/`chat_member` пишут
  события и `bot_added_at`/`bot_removed_at`; `chat_info` запрашивается один раз
  на новый источник (таймаут 5 с, повтор не чаще 24 ч). Роли участников —
  `role="unknown"` (списки ролей по сети не запрашиваются). CLI/TUI в
  `sources.db` не регистрируются.
- **Инструменты `source_note` и `source_read`** появляются в наборе инструментов
  только при `memory.sources.enabled` и работают только в gateway-чате:
  `source_note(key, value)` — заметка о текущем чате, `source_read(query?,
  limit?)` — карточка, участники и заметки текущего чата. Вне чата — JSON
  `{"error": ...}`.

**Как пользоваться (CLI).**

```bash
prokop sessions summary <session_id>            # собрать/показать саммари
prokop sessions summary <session_id> --refresh  # пересобрать принудительно
prokop sessions recall "что делал 3 дня назад"  # прошлые сессии по окну/FTS
prokop sessions recall "httpx" --limit 3 --json # поиск по FTS, машиночитаемо
prokop sessions prune --days 30                 # удалить старый журнал и саммари

prokop memory sources list                      # источники (чаты/каналы)
prokop memory sources list --platform max
prokop memory sources show max:group:-100500    # карточка, участники, заметки
prokop memory sources show 123456 --platform telegram
prokop memory sources note max:group:-100500 тема "разбор релиза"
prokop memory forget --source max:group:-100500 # забыть источник целиком
prokop memory search httpx --json               # + journal/journal_count/summaries
prokop doctor                                   # read-only чек «память 3.0»
```

`memory search --json` по-прежнему возвращает `records` и `count` записей
памяти, а дополнительно — `journal`, `journal_count` и `summaries` из журнала и
саммари (поиск по `state.db` не создаёт БД). `sessions show --json` содержит
`meta` и `summary`.

**Семантика забывания.** `memory forget --source <source_key|chat_id>
[--platform]` очищает источник/участников/события/заметки в `sources.db`,
сообщения и `message_meta`/саммари этого `source_key`, а также scoped-факты;
если источника нет — нули без создания БД. `memory forget --all` сохраняет
W2-семантику: `removed == {"jsonl": …, "index": …, "messages": …}`,
`messages.content` физически не удаляется, но дополнительно очищаются
`session_summaries`/FTS/`message_meta` и `sources.db` (`cleaned` в JSON).
`--purge` используется только с `--all` и дополнительно физически удаляет
журнальные сообщения и саммари. `sessions prune --days N` удаляет старые
сообщения журнала и саммари и перестраивает FTS.

**Изоляция, приватность, редакция.** В gateway-чате `memory_save` сохраняет
факт со `source=current_source_key`, вне gateway — глобальный факт.
`memory_search`/`prefetch`/кандидаты фильтруют по `allowed_sources`:
группа/канал/ЛС видит `{None, "", свой source_key}`, CLI/TUI/chat — только
`{None, ""}`; операторский `memory search` смотрит всё. Саммари в prefetch:
группа/канал — только свой `source_key`, `LOCAL`/CLI — `source_key IS NULL`,
ЛС — NULL и текущий DM. Секреты и ПДн (токены, `sk-…`, `token=…`, e-mail,
телефон) маскируются при записи журнала, заметок, саммари и recall; логи не
содержат текста сообщений и токенов. Карточка источника впрыскивается в
группы/каналы при `inject: true`, в ЛС — только при `inject_dm: true`;
размеры блоков ограничены бюджетами.

**Что не входит в 0.19.0:** LLM-саммаризация, embeddings, rerank и
семантический поиск; web-UI и TUI-экраны источников/саммари; межпрофильный
обмен; отдельные сессии субагентов (в журнал родителя идёт tool-сводка
`delegate` с `source="subagent"`); ходы `graph` через `GraphRunner` журнал не
пишут (журнал ведут CLI turn/chat, TUI, gateway и `tasks`); медиа-источники и
голос. Vision-слот `auxiliary.vision` — отдельная подсистема, к памяти 3.0
не относится.

### Адаптер платформы (Telegram, MAX и VK)
```python
from prokop.gateway import Gateway, SenderGate, TelegramAdapter

adapter = TelegramAdapter(token="123:ABC")
await adapter.connect()                            # getMe
updates = await adapter.get_updates(offset, timeout=25)

event = adapter.normalize(updates[0])              # → InboundEvent
if event is not None:
    # Квоты/лимиты — не свойство ядра: подключаются швом `hooks`.
    # Без хуков гейтвей просто отвечает (дефолт без квот).
    gateway = Gateway(run_turn, authorizer=SenderGate(allow_all=True))
    result = await gateway.handle(event)           # авторизация → ход → ответ
    await adapter.send_text(event.source.chat_id, result.text or "")

await adapter.disconnect()
```

Что покрыто: подключение с проверкой учётных данных, отправка текста с
разбиением по лимиту платформы (4096) по границе строки, контекст ответа,
индикатор набора, информация о чате, отправка файлов, длинный опрос и
нормализация обновлений (текст, медиа, тема, ответ, пост канала).

Ошибки платформы отображаются в категории контракта: `auth` (401/403),
`rate_limit` (429), `transient` (5xx), `network` (сбои связи), `invalid`
(400). По `is_retryable` решается вопрос повторов. `send_text` не поднимает
исключений — сбой возвращается результатом.

#### MAX (российский мессенджер)
```python
from prokop.gateway.max import MaxAdapter

adapter = MaxAdapter(token="<access_token>")   # токен бота с business.max.ru
await adapter.connect()                        # GET /me
updates = await adapter.get_updates(timeout=25, limit=100)
# указатель продолжения живёт в адаптере: adapter.marker
```

Отличия от Telegram, которые важно помнить:

| Аспект | MAX |
|---|---|
| База | `https://platform-api2.max.ru` (не `platform-api.max.ru`) |
| Авторизация | заголовок `Authorization: <access_token>` (query-параметр не поддерживается) |
| Лимиты | 30 rps на API; не более 2 сообщений в секунду в один чат |
| Текст | до 4000 символов |
| Идентификатор сообщения | **строка** (`mid`) |
| Адресация | `chat_id` для чата/канала, `user_id` для пользователя |
| Индикатор набора | `POST /chats/{chatId}/actions`, **только групповые чаты** |
| Обновления | `GET /updates` с указателем `marker` |
| Медиа | два шага: `POST /uploads` → загрузка по ссылке → токен вложения |

Для отправки в личный диалог передайте получателя с префиксом:
`adapter.send_text("user:123456789", "привет")` — тогда запрос уйдёт с
`user_id` вместо `chat_id`. Обычный идентификатор (тот, что приходит в событии)
используется как `chat_id`.

Длинный опрос MAX платформа рекомендует только для разработки и тестирования
(ограничен по скорости и сроку хранения событий); для production —
вебхуки `POST /subscriptions` (требуют публичный HTTPS и сертификат из
доверенных, включая Минцифры).

#### VK (Bots Long Poll API)
```python
from prokop.gateway.vk import VkAdapter

adapter = VkAdapter(token="vk1.a...", group_id=123456789)
await adapter.connect()                     # groups.getLongPollServer + groups.getById
updates = await adapter.get_updates(timeout=25)
# курсор опроса — словарь {"ts", "server", "key"}; после failed 2/3 обновляется сам
```

Отличия, которые учтены: ошибки приходят конвертом `{"error": {...}}` при
ответе 200 (категория считается по коду платформы: 5/15 — авторизация,
6/9 — лимит частоты, 1/2/10 — временный сбой, 14/100/113/901 — неверный
запрос); отправка — `messages.send` с `random_id` (у каждой части и каждого
вызова свой, иначе платформа склеит два одинаковых сообщения); токен уходит
заголовком `Authorization`, поэтому не попадает в URL и тексты ошибок;
вид чата выводится из `peer_id` (не ниже 2 000 000 000 — беседа,
отрицательный — канал сообщества); упоминание бота — разметка `[club<id>|…]`
или `@<screen_name>`. Медиа в VK в этой версии не поддержано (`UNSUPPORTED`).

### Гейтвей в рантайме (`gateway run|status`)

`prokop gateway run` — долгоживущий процесс: опрос платформ, дедупликация по
`event_id`, адресация, ход агента, доставка ответа. `prokop gateway status`
показывает состояние и работает без ключа модели и без сети.

```yaml
# ~/.prokop/<профиль>/config.yaml
gateway:
  enabled: true                 # по умолчанию выключен: процесс ходит в сеть
  require_mention: true         # в группе отвечать только по упоминанию/ответу
  turn_mode: interrupt          # interrupt — прервать ход, queue — в очередь
  max_concurrent_turns: 4
  drain_seconds: 30             # окно дренажа при остановке
  poll_timeout: 25
  resume_prompt: "Продолжи прерванный ход…"   # необязательно
  allow_all: false              # или allowed: [...] по платформам
  platforms:
    telegram: {enabled: true, allowed: ["123456789"]}
    max:      {enabled: true,  allow_all: true}
    vk:       {enabled: false, group_id: 123456789}
```

```bash
export PROKOP_TELEGRAM_TOKEN=...    # токен только из окружения; имя — в конфиге
export PROKOP_MAX_TOKEN=...
export PROKOP_VK_TOKEN=...

prokop gateway run                  # опрос до остановки; Ctrl+C — дренаж
prokop gateway run --once           # один проход опроса и дренаж
prokop gateway run --drain-seconds 5
prokop gateway status               # платформы, курсоры, ожидающие возобновления
prokop gateway status --json
```

Что происходит при остановке: новые события не принимаются, активные ходы
завершаются в пределах `drain_seconds`, не успевшие помечаются «ожидает
возобновления», адаптеры отключаются, состояние сохраняется, блокировка
профиля снимается. Следующий `gateway run` сам продолжает такие сессии
синтетическим ходом — отдельной команды `resume` нет.

Коды возврата: `0` — успех (для `run` — после дренажа), `1` — ошибка
конфигурации (в тексте только имя переменной с токеном, не значение), `2` —
ошибка исполнения, в том числе занятая блокировка (второй процесс на тот же
профиль не поднимется).

Сервисная обёртка — только пример, демонизации в ядре нет. С 0.32.0
готовые шаблоны с минимальными привилегиями лежат в
`deploy/systemd/prokop-gateway.service` и `deploy/systemd/gigachat-proxy.service`
(разные системные пользователи `prokop` и `prokop-proxy`, `ProtectSystem=strict`,
`ProtectHome=yes`, `NoNewPrivileges=yes`, единственный `ReadWritePaths`,
`UMask=0077`); порядок миграции, перенос `SSL_CERT_FILE` из `/root` и откат
описаны в `deploy/systemd/README.md`.

```ini
# /etc/systemd/system/prokop-gateway.service (пример)
[Service]
Type=simple
User=prokop
Group=prokop
Environment=PROKOP_PROFILE=work
Environment=PROKOP_HOME=/var/lib/prokop/home
EnvironmentFile=/etc/prokop/prokop-gateway.env
ExecStart=/opt/prokop/.venv/bin/prokop gateway run
Restart=on-failure
KillSignal=SIGTERM
TimeoutStopSec=60
```

#### MAX: группы, каналы, команды и отправка файлов (0.18.0)

**Типы чатов MAX и адресация.** Адаптер различает `dialog` → личный диалог
(`dm`), `channel` → канал, `chat` и любое иное непустое значение → групповой
чат (`group`); пустой тип — канал при `is_channel`, иначе `dm`.

| Где | Когда бот отвечает |
|---|---|
| ЛС (`dialog`) | всегда, упоминание не нужно |
| Группа (`chat`) / канал (`channel`) | `@username` в тексте, команда `/cmd@username`, ответ (reply) на сообщение бота |
| Группа / канал при `require_mention: false` | любое сообщение (осторожно в шумных чатах) |
| Группа / канал, пустой текст без вложений | не отвечает |

`require_mention` задаётся глобально (`gateway.require_mention`) и
переопределяется платформой (`gateway.platforms.max.require_mention: true|false`,
`null` — наследовать глобальное). `@bot_extra` не считается упоминанием
`@bot`. Нажатие кнопки адресовано боту; ответ на callback уходит без ссылки.

**Доступ.** `allowed` — `user_id` отправителей; `allowed_chats` — белый
список чатов/каналов: если список непустой, чат вне списка запрещён даже при
`allow_all: true` (пустой список ограничений не вводит); `allow_all` открывает
гейтвей целиком. В MAX у личного диалога `chat_id` ≠ `user_id` — ответы и
`/id` используют `chat_id` события, `/id` показывает оба.

```yaml
# ~/.prokop/<профиль>/config.yaml
gateway:
  enabled: true
  require_mention: true            # глобально
  platforms:
    max:
      enabled: true
      token_env: PROKOP_MAX_TOKEN  # только имя переменной окружения
      allowed: ["123456789"]       # user_id владельца/операторов
      allowed_chats: ["-100123456", "-100654321"]  # chat_id групп/каналов
      allow_all: false
      require_mention: true        # false — без упоминания; null — как глобально
```

**Команды.** `/start`, `/help`, `/id` обрабатываются без вызова модели и
только после авторизации (неавторизованный — `IGNORED`); распознаются
`/cmd@username` и аргументы. `/id` выводит `platform`, `chat_type`, `chat_id`,
`user_id`, а для группы/канала — подсказку про `allowed_chats` и
`require_mention`. Управляющие `/new`, `/reset`, `/stop` работают как раньше
и обходят защиту от параллельных ходов. `bot_started` (кнопка «Начать»)
приходит как `/start` в ЛС; `bot_added`/`bot_removed` пишутся в лог без
сообщения в чат; `message_edited` и собственные сообщения бота игнорируются.

**Канал.** Бот должен быть администратором канала с правом публикации: ответ
уходит в `chat_id` канала (не в `user_id` автора). При отказе прав платформа
возвращает категорию ошибки — проверьте права администратора и `chat_id` из
`/id`.

**Лимит текста.** Одно сообщение MAX — до 4000 символов; длинный ответ
адаптер разбивает по границе строки. Цитирование исходного сообщения
(`link={"type":"reply","mid":…}`) ставится только на первую часть.

**Форматирование ответов (0.18.1).** Каждая часть ответа уходит в MAX с
полем `format: "markdown"`: платформа сама разбирает markdown на сервере в
`body.markup`, поэтому нативно отображаются жирный (`**bold**`), курсив
(`*italic*`), зачёркнутый (`~~strike~~`), подчёркнутый (`++underline++`),
код (`` `code` ``, блоки ``` ``` → `monospaced`), ссылки (`[text](url)`),
заголовки (`# heading`) и цитаты (`> quote`). Неизвестные конструкции,
таблицы и незакрытая разметка ошибкой не являются: MAX отвечает 200 и
показывает обычный текст (`markup: null`). При разбиении длинного ответа
`format` сохраняется на всех частях, `link`/reply — по-прежнему только на
первой.

**Отправка файлов (`send_file`, тулсет `chat`).** Агент отправляет файл в
текущий чат события инструментом `send_file(path, caption)` (тулсет `chat`
не входит в умолчание — включите `toolsets.enabled: [core, chat]` или
`[core, documents, chat]` для цепочки `document_create` → `send_file`).
Путь — только внутри рабочей области (`PROKOP_WORKSPACE`; `..`, NUL и выход
за корень запрещены), файл должен существовать и быть обычным, секретные
имена (`.env`, `.env.*`, `id_rsa`, `id_ed25519`, `auth.json`, `credentials`,
`kubeconfig`, `*secret*`/`*password*`) не отправляются, потолок — 50 МБ,
подпись — до 1024 символов. Вне чата (обычный ход/CLI) инструмент отвечает
`{"error": "send_file доступен только в чате"}`. В группе/канале файл уходит
в тот же `chat_id`. Для MAX загрузка идёт в два шага: `POST /uploads` →
multipart-загрузка с boundary от `httpx` (без ручного `Content-Type`) и
именем файла ≤ 200 символов с MIME-типом части (`application/pdf` для PDF) →
`POST /messages?chat_id=…` с вложением; при `attachment.not.ready` /
`errors.process.attachment.file.not.processed` отправка повторяется с
задержками 5/15/45/90 с. Ответ инструмента:
`{"ok": true, "path", "chat_id", "platform"}` или `{"error": ...}`.

**Навык `max-community`.** Установка — копирование шаблона в профиль:

```bash
mkdir -p ~/.prokop/<профиль>/skills/max-community
cp docs/skills/max-community/SKILL.md ~/.prokop/<профиль>/skills/max-community/SKILL.md
prokop skills list --json      # в списке появится max-community
```

**Диагностика.** `prokop gateway status [--json]` показывает платформы,
`allowed_chats`, эффективный `require_mention` по платформам, включённые
тулсеты (включая `chat`) и курсоры — без сети и без ключа модели; `/id` в
нужном чате даёт точные `chat_id`/`user_id`; журнал процесса (`journalctl`
или вывод `gateway run`) содержит `bot_added`/`bot_removed` и ошибки
доставки; `prokop doctor` проверяет конфигурацию без сети. В 0.20.0 входящие
фото MAX скачиваются и описываются через `auxiliary.vision` (см. ниже);
в 0.21.0 опционально включается OCR (см. «OCR (распознавание текста и
таблиц, 0.21.0, opt-in)» ниже); в 0.23.0 OCR обрабатывает и входящие
документы MAX (см. «Документы MAX → OCR (0.23.0)» ниже), а без OCR документ
получает заглушку; видео/аудио MAX во зрение и OCR не идут, голос MAX —
`unsupported`.

#### MAX: входящие фото и зрение (0.20.0)

**Что происходит с фото.** MAX присылает входящее изображение вложением
`{"type": "image", "payload": {"photo_id", "token", "url"}}`, где `url` —
временная прямая ссылка из Update. Адаптер берёт `url` (fallback — `token`)
и скачивает вложение через `fetch_attachment`: только `http(s)://`, только
хосты MAX/CDN (`platform-api2.max.ru`, `platform-api.max.ru`, `max.ru`,
`oneme.ru`, `okcdn.ru` и поддомены), `Authorization` уходит только на них,
literal IP и чужий хост отклоняются до запроса, лимит — 20 MiB (по
`content-length` и потоково). Для сообщения `PHOTO` с вложениями рантайм до
хода вызывает `MediaIngest`: скачивает первое вложение → отправляет его
vision-провайдеру (OpenAI-совместимый `POST {base_url}/chat/completions` с
`image_url` data URL) → дописывает к тексту хода блок
`[Изображение: <описание>]`, сохраняя подпись пользователя. Дальше обычный
ход модели получает непустой текст. Тип события остаётся `PHOTO`.

**Конфиг `auxiliary.vision`.**

```yaml
# ~/.prokop/<профиль>/config.yaml
auxiliary:
  vision:
    provider: gigachat              # gigachat | openai-compatible | openrouter
    model: GigaChat-2-Max
    base_url: http://127.0.0.1:8787/v1   # можно не задавать: дефолт по provider
    timeout: 90                     # секунд, по умолчанию 90
    # api_key_env: GIGACHAT_PROXY_KEY # опционально: имя переменной окружения с ключом
```

Дефолтные `base_url` по `provider`: `gigachat` →
`http://127.0.0.1:8787/v1`, `openai-compatible` →
`https://api.openai.com/v1`, `openrouter` → `https://openrouter.ai/api/v1`.
`api_key_env` — только имя переменной окружения (значение ключа в файле не
хранится); если ключ задан, уходит `Authorization: Bearer <ключ>`. Разбор
секции `auxiliary` строгий: неизвестный ключ слота, не-словарь, пустой
`api_key_env`, нечисловой/неположительный `timeout` → `ConfigError`.

**`gigachat-proxy`.** Провайдер `gigachat` не обращается к GigaChat напрямую:
нужен поднятый OpenAI-совместимый прокси (`SERV_AGENTS/gigachat-proxy`,
`proxy.py`), который принимает `image_url` data URL и загружает изображение
в GigaChat (`POST /v1/files` → `attachments` в сообщении; одно изображение
на сообщение, jpeg/png/tiff/bmp ≤ 15 МБ). Прокси подгружает сертификаты НУЦ
Минцифры из `certs/*.crt` рядом с собой (или `GIGACHAT_CA_BUNDLE`), слушает
`127.0.0.1:8787` (`GIGACHAT_PROXY_HOST`/`GIGACHAT_PROXY_PORT`) и требует ключ
авторизации GigaChat в `GIGACHAT_API_PERS` (опционально `GIGACHAT_SCOPE`).
Проверка токена и `/v1/models` без запуска сервера: `python proxy.py --check`.
Запуск — `python proxy.py` или systemd-юнит
`deploy/systemd/gigachat-proxy.service`.

**Заглушки и ограничения.** Без настроенного `auxiliary.vision` (нет
`model`) фото не скачивается, а текст хода получает заглушку
`[Пользователь прислал изображение; просмотр изображений не настроен]` — бот
не падает и может честно ответить (в том числе фото без подписи в ЛС). Если
зрение настроено, но скачать вложение или получить описание не удалось
(сеть, HTTP ≠ 200, таймаут, лимит, истёкший временный URL, старый прокси) —
`[Пользователь прислал изображение; описание получить не удалось]`. Во
зрение идут только `PHOTO`: документы, видео и аудио MAX не обрабатываются
(голос MAX по-прежнему `unsupported`); уходит только первое вложение (одно
изображение на сообщение); файлы > 20 MiB не скачиваются. Зрение — отдельный
вызов модели: токены и биллинг на стороне vision-провайдера. Сбои пишутся в
лог warning без токена бота, query URL и содержимого изображения.

#### OCR (распознавание текста и таблиц, 0.21.0, opt-in)

**Как работает.** OCR выключен по умолчанию (`ocr.enabled: false`) — без
секции `ocr` поведение 0.20.0 сохраняется байт-в-байт. При
`ocr.enabled: true` входящее фото MAX (`PHOTO`) в `MediaIngest` идёт по
цепочке: скачивание вложения (`fetch_attachment`) → `DeepSeekOcrEngine`
(`POST {base_url}/tools/ocr`, multipart `file` + `purpose`,
`Authorization: Bearer <ключ из api_key_env>`, таймаут 180 с, общий таймаут
вызова `timeout_s + 5`) → если текста не меньше `min_text_chars`, к тексту
хода дописывается блок `[Текст на изображении: <текст>]` (подпись
пользователя сохраняется, vision-describer не вызывается). Если OCR пуст,
текст короче порога или произошёл сбой — при `fallback_vision: true` и
настроенном `auxiliary.vision` работает прежний путь
`[Изображение: <описание>]`, иначе — честная заглушка 0.20.0. Если в
подписи пользователя есть «таблиц/разметк/структур» или слово `table` по
границе слова, запрос уходит в режим `rich_layout_recognition`; если режим
разметки вернул пустой/короткий текст, выполняется один повтор
`text_recognition` (`portable`/`stable`/`suitable` режим не переключают).
Тип события остаётся `PHOTO`.

**Конфиг `ocr` (полный, с дефолтами).**

```yaml
# ~/.prokop/<профиль>/config.yaml
ocr:
  enabled: true                   # по умолчанию false — OCR выключен
  provider: deepseek              # пока только deepseek
  api_key_env: DEEPSEEK_API_KEY   # только имя переменной окружения, не ключ
  base_url: https://api.deepseek.com/v1
  timeout_s: 180                  # 10..3600 секунд
  max_chars: 12000                # 200..200000, обрезка с «…» и truncated
  purpose: text_recognition       # text_recognition | rich_layout_recognition
  fallback_vision: true           # при сбое/пустом OCR — auxiliary.vision
  min_text_chars: 20              # 0..100000 — порог полезного текста
  max_file_bytes: 104857600       # 1 MiB..100 MiB (по умолчанию 100 MiB)
```

Разбор секции строгий: неизвестный ключ (включая `api_key`), не-словарь,
неверный тип или значение вне диапазона → `ConfigError`. Ключ API в
конфиге не хранится — только имя переменной окружения; ключ должен быть
задан в окружении процесса (`DEEPSEEK_API_KEY` уже используется для модели).

**Режимы `purpose`.** По умолчанию `text_recognition` — текст по страницам
(может содержать markdown/строки таблиц). `rich_layout_recognition` —
разметка с `<|ref|>…<|/ref|><|box|>[[x1,y1,x2,y2]]<|/box|>`: движок сам
вычищает теги и координаты (`strip_layout_tokens`), в результат попадает
только текст. Режим разметки нужен для документов и таблиц; на скриншотах
он может вернуть только image-бокс — проверяйте на своих файлах. В
MediaIngest режим переключается подсказкой «таблица» в подписи, в CLI —
флагом `--layout` или `--purpose`.

**CLI `prokop ocr`.**

```bash
export DEEPSEEK_API_KEY=sk-...           # ключ из ocr.api_key_env
prokop ocr photo.webp --json             # {"ok": true, "purpose", "page_count", "text", "pages", "truncated"}
prokop ocr doc.pdf --json                # PDF/DOCX/PPTX — по возможностям DeepSeek OCR API
prokop ocr table.png --layout            # rich_layout_recognition (разметка/таблицы)
prokop ocr photo.webp --purpose text_recognition --max-chars 4000
```

Требует `ocr.enabled: true` (иначе код 1, «OCR выключен: ocr.enabled:
false»), ключ из переменной окружения (иначе код 1 с именем переменной),
файл существует, обычный и не больше `max_file_bytes`; `content-type`
определяется по расширению (`.webp`→`image/webp`, `.png`, `.jpg/.jpeg`,
`.pdf`, `.docx`, `.pptx` и др.). Коды: `0` — успех, `1` — выключен/нет
ключа/файл/лимит/ошибка OCR. `--json` при успехе отдаёт
`{"ok": true, "purpose", "page_count", "text", "pages", "truncated"}`, при
сбое — `{"ok": false, "error": "..."}`.

**Инструмент `ocr_recognize` (тулсет `ocr`).** Тулсет `ocr`
(`includes: ["core"]`, инструмент `ocr_recognize(path, purpose?, max_chars?)`)
не входит в `DEFAULT_ENABLED` — включите явно:

```yaml
toolsets:
  enabled: [core, ocr]
```

Путь — только внутри рабочей области (`workspace_root()`), без `..` и NUL,
файл существует, не секретный (`.env`, `id_rsa`, `*secret*`/`*password*` и
т. п.) и не больше `max_file_bytes`. Ответ — JSON-строка:
`{"ok": true, "purpose", "page_count", "text", "pages", "truncated"}` или
`{"error": "..."}` (исключения наружу не выходят). При `ocr.enabled=false` —
`{"error": "OCR выключен: ocr.enabled: false"}`. `build_toolbelt(Config())`
без изменений.

**Лимиты, стоимость, приватность.** DeepSeek OCR API: файл ≤ 100 MiB,
≤ 1000 страниц, загрузка ≤ 120 с, обработка ≤ 180 с, 15 параллельных
запросов; поддерживаются PDF/DOC/DOCX/PPT/PPTX и изображения
PNG/JPEG/WebP/GIF/BMP/TIFF (MAX CDN отдаёт `image/webp` — идёт напрямую).
Тариф провайдера — $0.225 за 1000 страниц (не наши расчёты). **Файлы
уходят в DeepSeek (вне РФ)** — для РФ-контура оставляйте vision
GigaChat/локальные варианты (Tesseract/веса DeepSeek-OCR) вне 0.21.0.
Ключ, байты файла и текст страниц не логируются; транзиентные сбои
(429/500/503/504, сеть, таймаут, временная недоступность) повторяются 2
раза с backoff 1/3 с, 400/402/408/413 и «did not finish» — без ретраев.

**Диагностика.** «OCR выключен: ocr.enabled: false» — включите
`ocr.enabled: true`; «нет ключа OCR: задайте переменную окружения
DEEPSEEK_API_KEY» — экспортируйте ключ или укажите другое имя в
`ocr.api_key_env`; `{"ok": false, "error": "OCR не вернул текст ..."}` —
HTTP-ошибка/пустой ответ/превышен лимит (в логе warning со статусом, без
секретов и содержимого); если фото в MAX получает `[Изображение: …]` или
заглушку вместо текста — OCR вернул меньше `min_text_chars` или упал, и
сработал `fallback_vision`. Тесты для проверки конфига — без сети.

**Ограничения 0.21.0 (сняты в 0.23.0 для документов MAX).** OCR только при
`ocr.enabled: true`; форматы — по возможностям DeepSeek OCR API; данные
уходят в DeepSeek (вне РФ); один движок (`deepseek`), без кэша/дедупликации
файлов; `rich_layout_recognition` зависит от изображения (на скриншотах
может вернуть только image-бокс); голос/видео/аудио MAX в OCR не идут;
`auxiliary.vision` не менялся.

#### Документы MAX → OCR (0.23.0)

**Как работает.** Сообщение MAX с вложением `file` (`MessageType.DOCUMENT`)
проходит через тот же `MediaIngest`, что и фото. Рантайм вызывает ingest
для `PHOTO` и `DOCUMENT` до хода (адресация не менялась: в группе нужен
`@бот`/ответ/политика; документ без подписи в ЛС обрабатывается). При
`ocr.enabled: true`:

1. `adapter.fetch_attachment` скачивает первое вложение (хосты MAX/CDN,
   `Authorization` только на них, ≤ 20 MiB); имя файла — из вложения/URL
   или `file.<ext>` по `content-type`.
2. Тип проверяется по `content-type` или расширению: `application/pdf`,
   `application/msword`/`.doc`, docx, ppt/pptx, изображения JPEG/PNG/GIF/
   WebP/BMP/TIFF. Неподдерживаемый тип (zip, txt, mp3, …) в OCR не уходит.
3. `DeepSeekOcrEngine` получает `file` + `purpose` (подсказка подписи
   работает так же: «таблица»/`table` → `rich_layout_recognition` с повтором
   `text_recognition` при коротком результате). При тексте ≥
   `min_text_chars` к ходу добавляется блок `[Текст из файла: <текст>]`
   (подпись сохраняется); vision-describer для документов не вызывается.

**Заглушки (ход не падает на пустом prompt).**

- `ocr.enabled: false` (или движок не создан) —
  `[Пользователь прислал файл «файл»; распознавание документов не настроено]`
  (вложение не скачивается);
- неподдерживаемый формат — `[Пользователь прислал файл «<имя>»; формат не
  поддерживается для OCR]` (OCR не вызывается);
- пусто/короче `min_text_chars`/ошибка OCR — `[Пользователь прислал файл
  «<имя>»; текст распознать не удалось]`;
- сбой скачивания — `[Пользователь прислал файл; загрузка не удалась]`;
  при сбое самого ingest рантайм подставляет `[Пользователь прислал файл]`.
  При `media_ingest=None` (старый путь) поведение прежнее — только подпись.

**Усечение и CLI.** При длине текста больше `max_chars` движок режет и
`text`, и `pages` (склейка страниц ≤ лимита, последняя с `…`,
`truncated: true`); `ocr_recognize` применяет то же ограничение к `pages`.
`prokop ocr --max-chars` принимает 200..200000 (вне диапазона — код 1).
`MaxAdapter._attachment_filename` возвращает `attachment.pdf`/`.doc`/
`.docx`/`.ppt`/`.pptx`/`.webp`/…, если имя в URL не извлечь.

**Ограничения 0.23.0.** Обрабатывается только первое вложение; DOC/PPT
зависят от DeepSeek OCR API; вложения > 20 MiB не скачиваются
(`fetch_attachment`); голос/видео/аудио MAX в OCR не идут; повтор
`rich_layout_recognition` → `text_recognition` — дополнительный платный
вызов. Встроенный профиль провайдера `gigachat` (`gigachat-proxy`, `giga`;
`http://127.0.0.1:8787/v1`, ключ из `GIGACHAT_PROXY_KEY`) заменяет ручной
entry-point плагин; сам `gigachat-proxy` по-прежнему должен быть запущен.

### Reasoning / размышления (0.25.0)

**Конфигурация.** Уровни — `low`, `medium`, `high` (`REASONING_EFFORTS`);
`null`/пустая строка означают «не отправлять». Строгий разбор даёт
`ConfigError` на прочее значение:

```yaml
model:
  provider: deepseek
  model: deepseek-chat
  reasoning_effort: high          # low | medium | high | null
auxiliary:
  vision:
    provider: gigachat
    model: GigaChat-2-Max
    reasoning_effort: medium      # опционально; уходит в payload vision-запроса
router:
  enabled: true
  models:
    reasoner:
      provider: deepseek
      reasoning_effort: high      # перекрывает model.reasoning_effort на этом маршруте
```

**Как это работает.** `run_turn_once` передаёт `model.reasoning_effort` в
`AgentTurn`, тот — в `TransportConfig`, транспорт — в тело запроса. При
включённом роутере `router.models.<name>.reasoning_effort` имеет приоритет; при
`null` в спеке остаётся глобальное значение. Суб-агенты получают
`reasoning_effort` pass-through. `auxiliary.vision.reasoning_effort`
добавляется в JSON-тело `/chat/completions` описателя только если задан;
при `None` payload прежний.

**Провайдеры.** `ProviderProfile` объявляет `supports_reasoning` (по
умолчанию `false`), `reasoning_effort_field` (`reasoning_effort`) и
`reasoning_effort_values`. Встроенные `openai-compatible`, `openrouter`,
`deepseek`, `gigachat` поддерживают поле; `anthropic-messages` (другой
формат) и `ollama` — нет. Если профиль не поддерживает параметр или уровень
вне его списка, поле не отправляется, в лог пишется warning (без секретов и
тела запроса). Пользовательский плагин может включить
`supports_reasoning=True` и свой `reasoning_effort_field`.

**Хранение и приватность.** Reasoning из ответа хранится в истории/`runs`/
SQLite, не сериализуется в API-сообщения и не пишется в
`store/journal`. В трассе `capture: full` значения `response.reasoning`
маскируются от известных секретов; `metadata` вырезает `response` и
`reasoning`; `redacted` усекает длинный текст с `truncated/len/bytes/sha256/
preview`. **Ограничения 0.25.0:** только уровни `low|medium|high` (иные
строки в `router.models` теперь дают `ConfigError`), форматы Anthropic
`thinking`/иные не реализованы, прямые конструкторы `ModelConfig(...)`
обходят нормализацию парсера, UI/стриминг reasoning и оценка качества/
стоимости на живых моделях вне релиза.

### Надёжность 0.24.0: почта, календарь, cron, CI

- **Почта (`mail move`).** Вместо папочного `EXPUNGE` используется `UID MOVE`
  (RFC 6851) при поддержке сервера, иначе `UID COPY` → `UID STORE +FLAGS
  (\Deleted)` → `UID EXPUNGE <uid>` (RFC 4315, UIDPLUS) строго по одному UID;
  без `MOVE`/`UIDPLUS` — ошибка до `SELECT` без мутаций. Частичные отказы не
  вызывают папочный expunge; соседние `\Deleted`-письма не затрагиваются.
- **Календарь (`update`/`find_event`).** Обновление патчит исходный `raw_ics`
  (или GET по href) и меняет только запрошенные свойства, сохраняя
  `ATTENDEE`/`EXDATE`/`RECURRENCE-ID` (включая `VALUE=DATE`)/`CATEGORIES`/
  `X-*`/VALARM/другие VEVENT; неподдерживаемые поля — `CalendarUsageError`.
  Поиск по UID идёт через CalDAV `REPORT` с фильтром UID и берёт фактический
  `href`/`etag`/`raw_ics`; origin-check абсолютных href сохранён.
  С 0.27 `prokop calendar update` передаёт в патч только явно указанные поля:
  правка заголовка/времени не трогает `VALARM` (сложные `ACTION`, `REPEAT`,
  `X-*`), `X-*`, `ATTENDEE`, `EXDATE` и `CATEGORIES`; явный `--reminders`
  заменяет будильники простыми `DISPLAY`-напоминаниями.
- **Cron.** Повреждённый/недоступный `jobs.json` не перезаписывается
  (`JobStoreError`, старый файл остаётся, есть `jobs.json.bak`); `cron tick
  --json` показывает `store_error`, `delivery_errors`, `delivery_pending`,
  `interrupted`, `warnings`. Запуск помечается `running` до выполнения,
  выполнение/доставка идут вне блокировки, результат доставки — в
  `cron/outbox/<job>/<run_id>.json` с повтором. Prompt-only без скрипта
  разрешён только с целью `opencode…`; `cron add --target` добавлен; legacy
  prompt-задания не теряют `next_run` (предупреждение).

  С 0.26 `active` в ответе `cron tick --json` означает, что задание уже выполняет другой тик. Если владелец исчез, после истечения аренды задание попадает в `interrupted`. `stale_completions` — запуск завершился уже после потери аренды: его результат не записан и не доставлен, хотя скрипт мог реально выполнить действие. Перед ручным повтором проверьте это. С 0.29 результат записывается в outbox до сохранения итогового `run_state`. Если процесс остановился или сохранение `jobs.json` не удалось, после истечения аренды тик восстанавливает `done`/`failed` (и `run_error`) из outbox, а `recovered` в `cron tick --json` перечисляет такие задания; доставка выполняется без повторного запуска скрипта. Если не записался сам outbox, задание остаётся `running` и после истечения аренды становится `interrupted`. Записи outbox без полей `run_state`/`run_error` (созданные до 0.29) восстанавливаются как `interrupted`. Перед обновлением на общем профиле остановите старый тикер: версия до 0.26 не знает об аренде, а 0.26–0.28 писала outbox после сохранения реестра.

  Если результат не доставлен, проверяйте `cron/outbox/<job>/<run_id>.json`: `attempts` — число начатых попыток, `next_attempt_at` — когда повтор снова разрешён. По умолчанию всего пять попыток, интервалы после ошибок — 30, 60, 120 и 240 секунд; предельный возраст записи — 24 часа. Отправка происходит на первом подходящем тике. При прекращении повторов запись сохраняет `status: dead` и `terminal_reason`, а ID задания виден в `delivery_exhausted`. После потери отправителя `duplicate_possible` предупреждает о неопределённом исходе. Для цели `local` повтор использует тот же выходной файл.
- **Журнал задач и TZ.** `TaskJournal.read()` при `OSError` возвращает `[]`
  с warning; в зависимостях `tzdata>=2024.1`, неизвестная зона recall даёт
  warning и UTC.
- **CI/Docker.** `tests.yml`: `smoke` (базовый пакет) + `test` с
  `src[dev,docs]`; `tests-full.yml` — `[dev,docs]`; `hygiene` только
  production-код. Dockerfile: стадия `test` с `[dev,docs]` и pytest, финальная
  `runtime` — базовый пакет без dev/docs и исходников. Локальный `docker build`
  не запускался — проверка на CI/стенде.

### Почта (набор `mail`, opt-in; 0.22.0)

**Как работает.** Почта выключена по умолчанию (`mail.enabled: false`) — без
секции `mail` поведение 0.21.0 сохраняется байт-в-байт. Набор `mail` даёт
9 инструментов (`mail_accounts`, `mail_folders`, `mail_list`, `mail_search`,
`mail_read`, `mail_attachments`, `mail_flag`, `mail_move`, `mail_send`) и
включается только при `mail.enabled: true` (флаг авторитетен: без него даже
`toolsets.enabled: [all]`/`["*"]` инструменты не появятся; `disabled`
сильнее). Почта работает через stdlib `imaplib`/`smtplib`/`email`/`ssl` —
новых зависимостей нет. Чтение не ставит `\Seen` (`SELECT readonly` +
`BODY.PEEK[]`/`BODY.PEEK[HEADER…]`), папки декодируются из MUTF-7, поиск
поддерживает `FROM`/`TO`/`SUBJECT`/`TEXT`, `SINCE`/`BEFORE` (ISO→
`DD-Mon-YYYY`), `UNSEEN`, `FLAGGED`; отправка — `SMTP_SSL` или `STARTTLS`
(`smtp_starttls: true`), ответ на письмо (`reply_to_uid`) ставит
`In-Reply-To`/`References`. Вложения: сохранение — только в каталог внутри
workspace (безопасные имена, при совпадении `имя_2.ext`, лимиты, лишние — в
`skipped`); отправка — только файлы внутри workspace (не секретные имена,
лимиты).

**Конфиг `mail` (полный, с дефолтами).**

```yaml
# ~/.prokop/<профиль>/config.yaml
mail:
  enabled: false                  # авторитетный флаг; по умолчанию false
  credentials_path: null          # null | путь к mail.json (относительный — от профиля)
  allow_write: false              # send/flag/move только при true
  timeout_s: 20.0                 # 1..120 секунд
  max_list: 20                    # 1..100 — писем в списке
  max_chars: 20000                # 500..100000 — символов тела в mail_read
  max_search_results: 50          # 1..200
  max_attachments: 10             # 1..50 — вложений за операцию
  max_attachment_bytes: 10485760  # 1 KiB..50 MiB (10 MiB по умолчанию)
  max_message_bytes: 5242880      # 64 KiB..50 MiB (5 MiB по умолчанию)
```

Разбор секции строгий: неизвестный ключ (включая `login`/`password`/
`token`), не-словарь, неверный тип или значение вне диапазона →
`ConfigError`. Секретов в секции `mail` нет.

**Креды (`mail.json`).** Формат совместим с
`~/.config/opencode/secrets/mail.json`:

```json
{
  "default": "work",
  "accounts": {
    "work": {
      "login": "user@example.ru",
      "password": "пароль-или-пароль-приложения",
      "from_name": "Иван Петров",
      "password_kind": "app_password",
      "imap_host": "imap.example.ru",
      "imap_port": 993,
      "smtp_host": "smtp.example.ru",
      "smtp_port": 465,
      "smtp_starttls": false
    }
  }
}
```

Обязательны `login` и `password`; опциональны `from_name`, `password_kind`,
`imap_host`/`imap_port`, `smtp_host`/`smtp_port`, `smtp_starttls`.
Дефолты: `imap_host=mail.<домен>`, `imap_port=993`, `smtp_host=imap_host`,
`smtp_port=465`, `smtp_starttls=false`. Путь к файлу кредов:
`mail.credentials_path` (относительный — от профиля) → env `MAIL_CREDS` →
`<профиль>/secrets/mail.json`. Файл читается как `utf-8-sig`; на POSIX
держите права `chmod 600` (каталог `secrets/` — `chmod 700`). Пароли и
токены не попадают в `Config`, логи, тексты ошибок и `--json`.

**CLI `prokop mail`.**

```bash
prokop mail accounts --json
prokop mail folders [--account work] --json
prokop mail list [--account work] [--folder INBOX] [--limit 20] [--unread] --json
prokop mail search [--folder INBOX] [--text "счёт"] [--from a@b.ru] [--subject "акт"] \
    [--since 2026-12-01] [--before 2026-12-17] [--unread] [--flagged] [--limit 50] --json
prokop mail read 12345 [--folder INBOX] [--max-chars 4000] --json
prokop mail flag 12345 seen [--folder INBOX] --json          # seen|unseen|flagged|unflagged
prokop mail send --to a@b.ru --subject "Отчёт" --text "Текст письма" \
    [--cc ...] [--bcc ...] [--attach reports/out.pdf] [--reply-to-uid 12345] --json
prokop mail send --to a@b.ru --subject "Отчёт" --text-file note.txt
```

Коды: `0` — успех; `1` — выключено/аргументы/`ConfigError`/креды/неизвестный
аккаунт/read-only отказ/не найдено; `2` — сеть/IMAP/SMTP/таймаут/логин.
`--json` печатает результат целиком; ошибки — в stderr (`ошибка: …`) без
секретов. `--attach` — только файл внутри workspace; `--text-file` — файл
внутри workspace с проверкой политики чтения.

**Инструменты (тулсет `mail`).** Включите явно:

```yaml
toolsets:
  enabled: [core, mail]
```

`mail_accounts` (список аккаунтов без сети и пароля), `mail_folders`,
`mail_list` (новые первыми), `mail_search`, `mail_read` (тело, вложения в
метаданных, без `\Seen`), `mail_attachments` (сохранить в `dest` внутри
workspace), `mail_flag`, `mail_move`, `mail_send`. Все схемы без
`"type": [...]` (GigaChat-совместимость), ошибки — JSON `{"error": "…"}`,
исключения наружу не выходят; блокирующая работа уходит в
`asyncio.to_thread`. При `allow_write: false` инструменты записи
(`mail_flag`, `mail_move`, `mail_send`) возвращают ошибку «почта: запись
выключена (mail.allow_write: true)». При `mail.enabled: false` инструменты
не включаются даже при `toolsets.enabled: [all]`.

**Диагностика.** `prokop doctor` показывает чек «почта»: выключено/включено,
путь и наличие `mail.json`, число аккаунтов и `default` (только имена, без
секретов), `allow_write`; сеть не используется. «почта выключена
(mail.enabled: true)» — включите секцию; «не удалось войти в аккаунт» —
проверьте логин/пароль приложения и хосты; для Яндекс.Почты и подобных
нужен пароль приложения, а не основной пароль.

**Ограничения 0.22.0.** Без OAuth/XOAUTH2 для ящиков (логин/пароль или
пароль приложения), без IDLE/push, черновиков и правил; CLI `prokop mail
move` и `prokop mail attachments` нет (только инструменты `mail_move`,
`mail_attachments`); TLS-проверка не отключается.

**Предупреждение про MAX-бота.** Если у MAX-платформы стоит
`allow_all: true` (бот отвечает любому отправителю), включать
`mail.allow_write: true` без ограничения `allowed`/`allowed_chats` нельзя:
любой отправитель сможет отправлять письма от вашего имени. Оставляйте
`allow_write: false` или задайте белый список `allowed: ["<user_id>"]` /
`allowed_chats: [...]`.

### Яндекс.Календарь (набор `calendar`, opt-in; 0.22.0)

**Как работает.** Календарь выключен по умолчанию (`calendar.enabled:
false`) и включается только при `calendar.enabled: true`. Набор `calendar`
даёт 8 инструментов (`cal_calendars`, `cal_events`, `cal_event_get`,
`cal_today`, `cal_week`, `cal_create`, `cal_update`, `cal_delete`);
флаг авторитетен, явный `disabled` сильнее, `build_toolbelt(Config())` не
изменился. Провайдер — Яндекс.Календарь (CalDAV `caldav.yandex.ru`,
OAuth refresh `oauth.yandex.ru/token`) на `httpx` и stdlib XML — новых
зависимостей нет. Discover home (`current-user-principal` →
`calendar-home-set`), список календарей (PROPFIND), события (REPORT
`calendar-query`), создание (`PUT` с `If-None-Match: *`), правка (`PUT` с
`If-Match: <etag>`), удаление (`DELETE`); на 401 — один refresh и один
повтор. ICS строится/разбирается вручную: timed — в UTC, all-day —
`VALUE=DATE`, карта TZID 11 зон + MSK, `RRULE`, `VALARM`, складки;
битый ICS не роняет запрос. Неизвестный/просроченный токен обновляется
через `refresh_token`; 400/401 от OAuth → «нужна повторная авторизация».

**Конфиг `calendar` (полный, с дефолтами).**

```yaml
# ~/.prokop/<профиль>/config.yaml
calendar:
  enabled: false                            # авторитетный флаг; по умолчанию false
  provider: yandex                          # yandex | yandex_calendar (→ yandex)
  credentials_path: null                    # null | путь к yandex_calendar.json
  allow_write: false                        # create/update/delete только при true
  base_url: https://caldav.yandex.ru        # http/https, без userinfo
  token_url: https://oauth.yandex.ru/token  # http/https, без userinfo
  timeout_s: 20.0                           # 1..120 секунд
  default_days: 7                           # 1..60 — окно по умолчанию
  max_events: 100                           # 1..500 — событий за запрос
  max_description_chars: 4000               # 200..20000 — описание при full
```

Разбор строгий: неизвестный ключ (включая `token`), не-словарь, неверный
тип/диапазон, URL не http/https или с userinfo → `ConfigError`.

**Креды (`yandex_calendar.json`).**

```json
{
  "refresh_token": "***",
  "client_id": "***",
  "client_secret": "***",
  "access_token": "***",
  "expires_at": 1797500000,
  "home": "https://caldav.yandex.ru/calendars/user%40example.ru/",
  "redirect_uri": "https://oauth.yandex.ru/verification_code"
}
```

Обязательны `refresh_token` (непустая строка), `client_id`,
`client_secret`, `access_token` (может быть пустым), `expires_at` (unix-сек,
допустим 0); `home`, `redirect_uri` и прочие ключи сохраняются при
перезаписи. Refresh-токен и `client_secret` берутся из кабинета
Яндекс.OAuth (приложение с доступом к CalDAV); первичная авторизация —
вручную вне prokop. Путь: `calendar.credentials_path` (относительный — от
профиля) → env `YANDEX_CALENDAR_CREDS` → `<профиль>/secrets/
yandex_calendar.json`. Запись кредов (после refresh или discovery `home`)
атомарная (`mkstemp` + `os.replace`) под `FileLock` на `<creds>.lock`,
`chmod 600` best-effort на POSIX. Токены не логируются и не попадают в
ошибки/`--json`.

**CLI `prokop calendar`.**

```bash
prokop calendar list --json
prokop calendar events [--calendar "Рабочий"] [--from 2026-12-15] [--to 2026-12-22] \
    [--query "встреча"] [--limit 100] [--full] --json
prokop calendar today --json
prokop calendar week [--days 7] --json
prokop calendar create --calendar "Рабочий" --summary "Созвон" \
    --start "2026-12-17 15:00" [--end "2026-12-17 16:00"] [--description D] \
    [--location L] [--url U] [--rrule "FREQ=WEEKLY;COUNT=4"] [--remind 15] [--json]
prokop calendar update 550e8400-e29b-41d4-a716-446655440000@prokop.local \
    --summary "Созвон (перенос)" --start "2026-12-17 16:00" --json
prokop calendar delete 550e8400-e29b-41d4-a716-446655440000@prokop.local --confirm --json
```

Даты — `YYYY-MM-DD`, `YYYY-MM-DD HH:MM` или ISO (naive трактуется как
MSK). Коды: `0` — успех; `1` — выключено/даты/аргументы/креды/календарь
или событие не найдены/read-only/нет `confirm`/OAuth требует повторной
авторизации; `2` — сеть/HTTP/DAV/некорректный XML/412-конфликт.

**Инструменты (тулсет `calendar`).**

```yaml
toolsets:
  enabled: [core, calendar]
```

`cal_calendars`, `cal_events(calendar?, date_from?, date_to?, query?,
limit?, full?)`, `cal_event_get(uid)`, `cal_today()`, `cal_week(days?)`,
`cal_create(calendar, summary, start, end?, all_day?, description?,
location?, url?, rrule?, reminders?)`, `cal_update(uid, …)`,
`cal_delete(uid, confirm?)`. `cal_create`/`cal_update` требуют
`calendar.allow_write: true`; `cal_delete` — ещё и `confirm: true`
(удаление необратимо). Ответы — JSON, ошибки — `{"error": "…"}`, без
исключений; логи только действие/число/время, без токенов и описаний
событий. `reminders` — минуты до начала (0..43200, до 5 штук).

**Диагностика.** `prokop doctor` показывает чек «календарь»: выключено/
включено, путь и наличие `yandex_calendar.json`, наличие `refresh_token`,
состояние `access_token` по `expires_at`, `allow_write`, `base_url`; сеть
не используется. «нужна повторная авторизация» — `refresh_token`
отклонён OAuth, получите новую пару токенов; «событие изменено другим
клиентом (HTTP 412)» — перечитайте событие и повторите правку.

**Ограничения 0.22.0.** Только `provider: yandex`; без Яндекс.Диска и
материалов, `cal_from_agenda`/`cal_import_ics`, MKCALENDAR,
`ATTENDEE`/приглашений, воркера напоминаний и развёртывания RRULE-серий;
произвольные TZ не поддерживаются (MSK + карта 11 зон при чтении);
повторяющиеся события показываются мастер-событием. `rich_layout_recognition`
и пр. — вне 0.22.0.

**Предупреждение про MAX-бота.** При `gateway.platforms.max.allow_all:
true` не включайте `calendar.allow_write: true` без `allowed`/
`allowed_chats`: иначе любой отправитель сможет создавать и удалять
события в вашем календаре. Держите `allow_write: false` или ограничьте
отправителей.

**Чек-лист LXC-деплоя (почта и календарь).**

1. Скопируйте креды в профиль на LXC: `mail.json` и/или
   `yandex_calendar.json` → `/root/prokop-home/max-test/secrets/`
   (`chmod 700` на каталог, `chmod 600` на файлы).
2. В `/root/prokop-home/max-test/config.yaml` добавьте секции `mail` и/или
   `calendar` с `enabled: true` и **`allow_write: false`** (запись
   включайте только после проверки и вместе с белым списком отправителей).
3. В `toolsets.enabled` добавьте `mail` и/или `calendar`
   (`enabled: [core, ..., mail, calendar]`).
4. Перезапустите сервис гейтвея.
5. Read-only проверки: `prokop doctor` (чеки «почта»/«календарь»),
   `prokop mail accounts`, `prokop mail folders`, `prokop mail list
   --limit 5`, `prokop calendar list`, `prokop calendar today` — без
   отправки писем и без создания/удаления событий.
6. Убедитесь, что при `gateway.platforms.max.allow_all: true` заданы
   `allowed`/`allowed_chats` либо `allow_write: false`.

### Голос (STT/TTS, opt-in)

Голосовой контур выключен по умолчанию (`voice.enabled: false`). Включается
только явной секцией `voice`; движки не устанавливаются и облачные адреса не
зашиты. В 0.13.0 поддерживается локальный/совместимый HTTP (OpenAI-протокол)
и запуск команды по argv без shell.

```yaml
# ~/.prokop/<профиль>/config.yaml
voice:
  enabled: true
  language: ru                 # язык по умолчанию (RU-приоритет)
  max_bytes: 20971520          # лимит входящего аудио, 20 MiB
  allow_remote: false          # внешние URL запрещены, пока не true
  stt:
    engine: http               # http | command
    url: http://127.0.0.1:8000/v1   # корень API; путь /audio/transcriptions дописывается
    token_env: PROKOP_STT_TOKEN     # опционально; только имя переменной окружения
    timeout: 60
    language: ru               # опционально; перекрывает voice.language
    model: whisper-1           # опционально: whisper.cpp / faster-whisper-server
  tts:
    engine: command            # пример: Silero/piper-обёртка, текст идёт на stdin
    command: ["python", "/opt/silero_tts.py", "--lang", "{language}", "--out", "{output}"]
    timeout: 30
    format: wav
```

Пример command-STT через `whisper-cli` (whisper.cpp):

```yaml
voice:
  enabled: true
  stt:
    engine: command
    command: ["whisper-cli", "-m", "/models/ggml-base.bin", "-l", "{language}", "-nt", "-f", "{input}"]
```

Правила разбора строгие: неизвестный ключ любого уровня, `engine` вне
`http|command`, `enabled: true` без `stt`/`tts`, строка вместо argv-списка,
`url`/`token_env` у `command`, отсутствие `{output}` у command-TTS,
не-loopback `url` без `allow_remote: true`, `token_env` не имя переменной —
`ConfigError` (код 1). Для `command` `{input}` необязателен: без него путь к
временному файлу дописывается последним аргументом; `{language}` и `{output}`
подставляются в элементы argv, TTS-текст уходит на stdin в UTF-8. Дочерний
процесс получает только allowlist окружения (`PATH`, `SystemRoot`, `COMSPEC`,
`TEMP`, `TMP`, `HOME`, `USERPROFILE`, `LANG`, `LC_ALL`, `PYTHONUTF8=1`,
`PYTHONIOENCODING=utf-8`) — секреты родителя в него не попадают.

**HTTP-протокол (OpenAI-совместимый):**

- STT: `POST {url}/audio/transcriptions`, `multipart/form-data` — поле `file`
  (`filename`, байты, MIME по расширению: `.wav`→`audio/wav`,
  `.ogg/.oga/.opus`→`audio/ogg`, `.mp3`→`audio/mpeg`, `.m4a`→`audio/mp4`,
  `.flac`→`audio/flac`, иначе `application/octet-stream`), поля `language`,
  `response_format=json`, `model` (если задан); при `token_env` —
  `Authorization: Bearer <значение из окружения>`. Ответ: JSON
  `{"text": "..."}` (fallback — `text/plain`).
- TTS: `POST {url}/audio/speech`, `Content-Type: application/json`:
  `{"input": "...", "response_format": "wav"}` + `model`/`voice` (если заданы);
  ответ — байты аудио (`audio/*`, `application/ogg`,
  `application/octet-stream` или пустой тип; иной `content-type` — ошибка
  `engine`).
- Ошибки: `httpx.TimeoutException` → `timeout`, прочие `httpx.HTTPError` →
  `network`, `401/403` → `auth`, `400/404/413/415/422` → `invalid`, `408` →
  `timeout`, `429`/`5xx`/прочие не-2xx → `engine`; битый JSON/нет `text` →
  `engine`. Повторяются только `timeout`/`network`.
- URL трактуется как корень без завершающего `/` (`rstrip("/")`); по
  умолчанию разрешён только loopback (`localhost`, `127.0.0.0/8`, `::1`).

Команды и коды:

```bash
export PROKOP_STT_TOKEN=...             # если задан token_env (значение только в окружении)
prokop voice transcribe voice.oga        # текст в stdout
prokop voice transcribe voice.oga --json # {"text","language","file"}
prokop voice say "Привет, мир" --out out.wav
prokop voice say "Привет, мир" --out out.wav --json   # {"path","format","bytes"}
prokop doctor                            # чек voice: выключен / включён / предупреждение
```

- Коды: `0` — успех; `1` — голос выключен (`voice.enabled: false`),
  направление не настроено («STT не настроен»/«TTS не настроен»), неверные
  аргументы (в т. ч. `say` без `--out`), `ConfigError`, `VoiceError(invalid)`;
  `2` — `VoiceError` категорий `timeout`, `network`, `auth`, `engine`,
  `unsupported`.
- `prokop doctor` не ходит в сеть и не запускает движки: выключен —
  `OK voice: выключен (voice.enabled: false)`; включён — перечень
  `STT/TTS: engine (url|бинарь, язык/формат)`; для `command` бинарь ищется по
  `PATH`, отсутствие — `-- voice: предупреждение: …` (код 0); битая секция —
  предупреждение с кодом 0.

Гейтвей: входящее голосовое **Telegram** (`MessageType.AUDIO` с вложением)
скачивается адаптером (`getFile` + `/file/bot<token>/<file_path>`, лимит
20 MiB) и распознаётся, если у рантайма есть `voice_ingest` (собирается
`_build_gateway_runtime` при `voice.enabled: true` и настроенном `stt`).
Транскрипт подменяет текст события перед ходом (подпись сообщения остаётся
перед ним); при сбое в чат уходит «Не удалось распознать голосовое
сообщение.», растёт счётчик `voice_failures`, ход не запускается. Без
`voice_ingest` поведение 0.12.0 не меняется. MAX/VK аудио не загружают
(`unsupported`).

Ограничения 0.13.0: ответ голосом в мессенджерах — нет; MAX/VK —
`unsupported`; голос в `turn`/`chat`/TUI (микрофон, live-ввод) — нет;
движки не устанавливаются; облачные URL — только явно
(`allow_remote: true`); живые движки в CI не проверяются; command-движок
синхронный в async-контексте (блокирует event loop на время команды).

### Терминальный интерфейс (TUI)
```bash
pip install prokop[tui]      # опциональная зависимость (prompt_toolkit)
prokop tui                   # интерактивная сессия
```

Что даёт: редактирование ввода, история введённых строк, статусная строка
(провайдер, модель, сессия, число ходов), потоковый вывод ответа.

Слэш-команды:

| Команда | Действие |
|---|---|
| `/help` | справка |
| `/status` | состояние сессии |
| `/model [имя]` | показать или сменить модель |
| `/provider [имя]` | показать или сменить провайдера (имя проверяется по реестру) |
| `/new` | начать новую сессию |
| `/sessions` | последние сохранённые сессии |
| `/clear` | очистить историю текущего процесса (записи не удаляются) |
| `/quit` | выход |

Строка без `/` отправляется модели. Ход сохраняется в хранилище сессий
профиля (источник `tui`), поэтому сессию видно в `prokop sessions list|show`.
Ошибка хода печатается и не завершает интерфейс.

Деградация: без `prompt_toolkit` команда сообщает, как установить extra, и
предлагает `prokop chat`; без терминала (ввод подан потоком) — отказывается с
кодом `1`, не пытаясь рисовать интерфейс.

### Как библиотека
Импортируйте подсистемы:
```python
from prokop.loop.turn import AgentTurn            # цикл агента
from prokop.tools.registry import ToolRegistry, register   # инструменты
from prokop.cron.store import JobStore            # планировщик
from prokop.backends.local import LocalBackend    # команды
```

### Через opencode (MCP)
MCP-сервер `prokop` даёт инструменты:
| Инструмент | Назначение |
|---|---|
| `prokop_agent_turn` | независимый агентный ход |
| `prokop_agent_schedule_job` | создать задание планировщика |
| `prokop_agent_list_jobs` | список заданий |
| `prokop_agent_run_ticker` | исполнить наступившие задания |
| `prokop_agent_run_command` | команда через терминальный бэкенд |
| `prokop_orchestrate` | поставить задачу оркестратора в очередь (async) |
| `prokop_orchestrate_status` | статус, метрики и лог задачи оркестратора |
| `prokop_computer_use` | GUI-автоматизация: захват экрана/окон, клики, ввод |

В переключателе агентов opencode доступен агент **prokop** (личность — `SOUL.md`).

> После правки конфигурации opencode **перезапустите**, чтобы подхватить изменения.

#### Оркестратор: `prokop_orchestrate` и `prokop_orchestrate_status`

`prokop_orchestrate` — асинхронная точка входа «дал задачу — получил результат»
поверх любого проекта. Аргументы: `prompt` (обязателен), `project` (абсолютный
путь, по умолчанию cwd), `agent` (по умолчанию «прокопий»), `priority`
(`P0`/`P1`/`P2`), `tracker` (`off`|`file`|`mcp` — переопределяет
`PROKOP_TRACKER_MODE`), `wait` (ждать завершения, но не дольше 45 с),
`model` (зарезервировано — действует модель агента из `opencode.json`).

Вызов **не держит** headless-сессию в ответе: задача пишется в реестр
`orchestrator/tasks.json` (промпт — в `orchestrator/prompts/<task_id>.txt`),
поднимается detached-воркер `python -m prokop.orchestrator.worker --task <task_id>`,
и сразу возвращается `{ok, task_id, status, pid, log_path, …}`. Статусы:
`queued` → `running` → `done` / `blocked`. Повторный запуск завершённой или уже
выполняемой задачи отклоняется (переход `queued→running` атомарный).

`prokop_orchestrate_status` принимает `task_id` и возвращает `status`,
`session_id`, `cost`, `tokens_input`, `tokens_output`, `result`, `log_path`,
`last_event` (последняя строка NDJSON-лога) и `tracker` (что записано в трекер).
С `wait=true` первая же выдача может содержать финальный статус либо
`timed_out: true` — задача при этом продолжает идти в воркере.

```json
// prokop_orchestrate
{"prompt": "перечисли файлы проекта", "project": "D:/OBS_API_Kladez"}
// → {"ok": true, "task_id": "a1b2c3d4e5f6", "status": "running", "pid": 24680, ...}

// prokop_orchestrate_status
{"task_id": "a1b2c3d4e5f6"}
// → {"ok": true, "status": "done", "session_id": "ses_…", "cost": 0.0123,
//    "tokens_input": 1200, "tokens_output": 340, "result": "…", "last_event": {...}}
```

Отчётность в трекер задаётся режимом (`PROKOP_TRACKER_MODE`): `file` — строка в
`tasks.md` под файловой блокировкой, `mcp` — трекер fin-memory
(`http://127.0.0.1:8771/s/fin-memory`: Accept `application/json, text/event-stream`,
статусы `active|waiting|done|blocked`, номер задачи возвращает трекер), `off` —
не писать. `PROKOP_TRACKER_READONLY=1` запрещает любую запись (зеркало только
для чтения).

### GUI-автоматизация (`computer_use`)

Инструмент управляет десктопом: скриншоты окна/экрана (`som` — с номерами
элементов, `vision` — чистый снимок, `ax` — дерево доступности), клики и ввод
по индексу элемента или координатам, скролл/драг, клавиши, окна и фокус.
Захват безопасен; действия требуют подтверждения (permission
`prokop_computer_use: ask` в opencode.json).

Бэкенды (по приоритету):
1. **cua-driver** — фоновый ввод без кражи курсора (если в PATH); работает
   на Windows, macOS и Linux;
2. **локальный Windows** — `pip install prokop[gui]` (mss, pyautogui,
   pywinauto, Pillow). Единственный локальный десктоп-бэкенд; на macOS и
   Linux используйте cua-driver.

Выбор переопределяется `PROKOP_GUI_BACKEND=auto|cua|windows`. Если ни один
бэкенд недоступен, инструмент скрыт из схемы. Сценарии — в скиле
`gui-automation`.

### Гейты подтверждения и журнал прогонов

Опасный вызов может останавливать ход **до исполнения**: пауза сохраняется в
`state.db` и переживает перезапуск, продолжение — отдельной командой.

```yaml
# ~/.prokop/<профиль>/config.yaml
gates:
  enabled: true            # по умолчанию false — поведение не меняется
  tools: []                # инструменты, которые всегда спрашивают
  pause_on: ["ask"]        # решения политики, на которых ход встаёт
runs:
  enabled: true
  export_events: 200       # сколько событий попадает в карточку handoff
```

```bash
prokop turn "пересобери отчёт" --gate     # пауза → код возврата 3
prokop gates list                          # что ждёт ответа
prokop gates answer <gate_id>              # одобрить (--deny — отклонить)
prokop turns resume <turn_id>              # продолжить ход
prokop runs show <run_id>                  # журнал от курсора
prokop runs export <run_id> --to handoff   # карточка передачи (json + md)
```

- `turn --gate` перекрывает `gates.enabled`; `--no-gate` — выключает гейты на
  один ход.
- Пауза возвращает код **3** и JSON `{status: "paused", turn_id, gate_id,
  question, command}`; `completed`-ход — `0`, ошибки — `1`/`2`.
- Повторный ответ на гейт безопасен (`changed: false`), повторное продолжение
  завершённого хода — ошибка пользователя.
- Ответ идёт через рантайм гейтов: в журнал безопасности пишется одно
  действие `gate.approve`/`gate.deny`, а пауза — одно решение `ask`. На один
  гейт всегда один `ask`, даже после продолжения.
- Журнал прогона (`runs/<run_id>.jsonl`) и экспорт (`journal/`, `handoff/`)
  маскируют секреты: значения токенов (`--token X`, `KEY=`, `Bearer`, `sk-…`)
  заменяются на `***` ещё на записи события и повторно на экспорте.
- Ограничения 0.5.0: интерактивные гейты в `chat`/`tui`/`gateway` не
  подключены, TTL протухания и `runs --follow` не реализованы.

### Граф шагов (`graph`)

План работы описывается кодом: шаги, ветки, условия, циклы и паузы. Граф
проверяется **до** запуска и исполняется поверх делегирования: шаг — это
`delegate`, поэтому нужен рабочий runtime субагентов (`subagents.enabled` и
модель) либо свой runtime через библиотеку.

```python
# graph.py — файл графа: build() -> Graph
from prokop.graph import Graph, fan_out, loop, step, wait

def build() -> Graph:
    return Graph("release", [
        step("plan", "Составить план релиза"),
        fan_out("checks", [
            [step("tests", "Прогнать тесты", role="leaf")],
            [step("lint", "Прогнать линт", role="leaf")],
        ], limit=2),
        wait("approve", attention="человек", reason="релиз наружу"),
        loop("fix", [step("retry", "Починить замечания")],
             until_bash=["python", "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path('green').exists() else 1)"],
             max_iterations=3),
    ], max_steps=20)
```

```bash
prokop graph validate graph.py        # ошибки плана до запуска: code=cycle path=a -> b -> a
prokop graph run graph.py             # пауза на wait → код 3 и gate_id
prokop graph show <run_id>            # узлы и статусы из turns.state
prokop gates answer <gate_id>         # одобрить (--deny — отклонить)
prokop graph resume <run_id>          # продолжить: завершённые узлы не повторяются
```

- DSL: `step`, `fan_out(branches, limit)` (limit 1..8, фактический параллелизм
  — `min(limit, subagents.max_children)`), `when(pred, then, else_)` с
  предикатом над `ctx` (`ctx.status("plan") == "done"`), `wait(attention,
  reason)`, `loop(body, until|until_bash, max_iterations)`.
  `needs=None` — после предыдущего узла, `needs=()` — независимый корень.
- Валидатор возвращает **15 кодов** (`dup_id`, `bad_id`, `unknown_need`,
  `self_need`, `cycle`, `unreachable`, `orphan_context_from`,
  `fan_out_limit`, `fan_out_empty_branch`, `loop_needs_condition`,
  `loop_bounds`, `nested_loop`, `wait_in_fan_out`, `wait_in_loop`,
  `max_steps_too_small`) и
  путь узла; некорректный граф не тратит ни одного делегирования.
- Исполнение: топологический порядок (Кан, тай-брейк по объявлению),
  fail-closed — первый `failed` останавливает граф; семафор один на прогон,
  поэтому вложенный `fan_out` не поднимает пик выше
  `min(limit, subagents.max_children)`; `max_steps` считается по фактическим
  шагам (итерации цикла тратят лимит); исчерпание бюджета дерева даёт `failed`
  «бюджет дерева исчерпан».
- Пауза `wait` создаёт гейт `wait:<id>` и возвращает код **3**; повторный вход
  второй гейт не создаёт. Снимок прогона лежит в `turns.state["graph"]`,
  продолжение сверяет `structure_hash`: изменённый граф отклоняется.
- `until_bash` проходит политику и журнал безопасности как `run_command`:
  `DENY` — узел `failed` (команда не исполняется), `ASK` — ошибка условия
  («требует подтверждения»).
- Ограничения 0.6.0–0.7.0: `wait` в ветке `fan_out` и в теле `loop` запрещён
  валидатором (`wait_in_fan_out`, `wait_in_loop`), вложенные циклы —
  `nested_loop`; `until_bash` — одна команда без оболочки (`&&` и пайпы не
  поддерживаются).

## 5. Примеры

### Планировщик: задание «без агента»
```python
from pathlib import Path
from prokop.cron.model import Job, new_job_id
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore
from prokop.cron.ticker import Ticker, add_job

home = Path.home() / ".prokop"
store = JobStore(home)
job = Job(id=new_job_id(), name="проверка", no_agent=True,
          script="echo ok", schedule=parse_schedule("каждые 5м"))
add_job(store, job)
print(Ticker(store, home).tick())
```

### Терминальный бэкенд
```python
from prokop.backends.local import LocalBackend
b = LocalBackend(workdir="/tmp/prokop-work")
print(b.run("echo hello && pwd").output)
```

Тот же бэкенд стоит за инструментом `run_command` (набор `coding`, в `core`
его нет): команда идёт argv-списком **без оболочки**, `cwd` — только внутри
рабочего корня (`PROKOP_WORKSPACE` или текущий каталог), shell-метасимволы
запрещены, деструктив получает `DENY/ASK`, решение пишется в аудит с маской
секретов.

Какой бэкенд исполняет команду (`local`, контейнер Docker или удалённый хост
SSH), определяет секция `backends` профиля — см. разделы «Терминальный бэкенд
(Docker, opt-in)» (конфигурация, уровни изоляции, `doctor`, ограничения:
`until_bash` на `:ro`, bind mount на Windows, изоляция ≠ песочница) и
«Терминальный бэкенд (SSH, opt-in)» (argv, `remote_workdir`, коды 255,
`doctor` без сети, нет синхронизации воркспейса).

### Отказоустойчивость (провайдеры, ключи, трасса, hooks)

Новые секции профиля — строгие и **opt-in**; без них поведение 0.13.0
сохраняется (те же запросы к модели, `traces/` не создаётся, `state/health.json`
не пишется, hooks без наблюдателей не запускают потоков).

```yaml
# ~/.prokop/<профиль>/config.yaml
providers:
  retry:
    max_attempts: 3          # попыток на один вызов модели (ретраи — в ResilientTransport)
    base_s: 1.0
    cap_s: 30.0
    retry_after_cap_s: 60.0
  deepseek:
    env_vars: [DEEPSEEK_API_KEY]
    keys: [env:DEEPSEEK_API_KEY_2, DEEPSEEK_API_KEY_3]  # имена переменных, не значения
    key_strategy: fill_first    # fill_first | round_robin
  fallback:
    chain:
      - {provider: deepseek-alt, model: deepseek-v4-flash}
      - {provider: backup, model: some-model}
    triggers: [rate_limit, transient, network, auth]  # invalid и context запрещены
    cooldown_s: 60
    max_cooldown_s: 600
    max_wait_s: 120
trace:
  enabled: true               # по умолчанию false
  capture: redacted           # metadata | redacted | full
  retention_days: 30
  max_mb: 500
  max_value_bytes: 2048
hooks:
  queue_size: 1000
  timeout_s: 30
  drain_timeout_s: 10
```

**Классификация ошибок.** `providers/errors.py`: `ProviderError` с категориями
`rate_limit` (429, `Retry-After`), `auth` (401/403), `transient` (5xx/408/
таймаут ответа), `network` (разрыв/DNS/TLS), `invalid` (прочие 4xx),
`context` (400/413 с признаком превышения контекста). `invalid` и `context` не
повторяются и не переключают провайдера. `str`/`repr` ошибки не содержат
значений ключей.

**Ретраи и фолбэк.** Единственный владелец ретраев — `ResilientTransport`
(цикл делает одну попытку при `handles_retries=True`): полный jitter
`[0, min(cap_s, base_s·2^n)]`, `Retry-After` с потолком
`retry_after_cap_s`, общий потолок `fallback.max_wait_s` в бюджете настенных
часов. 429 → ключ на кулдаун, следующий ключ берётся без ожидания; 401/403 →
ключ помечается нерабочим. После исчерпания попыток/ключей — переход по
`fallback.chain` по `triggers`; провайдер на кулдауне с удвоением до
`max_cooldown_s` (состояние best-effort в `state/health.json`). Внутри хода
запасной провайдер залипает, новый ход снова начинается с первичного; системный
промпт и история побайтово те же, имя модели в стабильный префикс не входит.
Инструменты не исполняются повторно (`exec_id`, результат в истории до
следующего вызова модели).

**Пул ключей.** `providers.<имя>.keys` — ссылки `env:ИМЯ` (или имя переменной),
плюс существующий `profile.env_vars`. Значения секретов в конфиге отклоняются
(`ConfigError`). В логах, трассе, health и ошибках — только `key_id`
(`sha256(value)[:8]`).

**Трасса хода.** При `trace.enabled: true` события пишутся в
`~/.prokop/<профиль>/traces/<session_id>.jsonl` (append-only, `v=1`, растущий
`seq`): `turn_start`, `model_call`, `retry`, `provider_switch`, `tool_call`,
`compression`, `hook_error`, `turn_end`. Режим `capture`: `metadata` (без
текстов/аргументов), `redacted` (по умолчанию при включении: усечение
`max_value_bytes` с sha256, редакция секретов), `full` (полные тексты, секреты
всё равно маскируются). Ошибка записи не прерывает ход; ретеншн по
`retention_days`/`max_mb` не трогает активный файл. Без писателя событий нет,
`usage.trace_path = null`.

**Hooks.** `on_tool_result`, `on_turn_end`, `on_session_end` — наблюдатели,
регистрируемые только кодом; асинхронная очередь (`queue_size`), таймаут
(`timeout_s`), слив (`drain_timeout_s`) в разовых запусках CLI, изоляция ошибок
(`hook_error` в трассе). Ключи `command`/`exec`/`plugins` в конфиге не
исполняются — запоминаются для предупреждения `doctor`; словарь-значение —
`ConfigError`. Без наблюдателей фоновые задачи не создаются.

**Роутер.** При `router.enabled: true` без явных `--provider/--model`
переключением владеет `RoutedTransport`, а `providers.fallback` игнорируется
(`doctor` предупреждает); с явными флагами роутер обходится и применяется
`providers.fallback`.

**CLI.**

```bash
prokop providers health [--json]              # кулдауны/нерабочие ключи по key_id, без сети
prokop trace show <сессия|ход> [--turn ID] [--type tool_call] [--json]
prokop trace export <сессия|ход> --format md   # или jsonl
prokop doctor                                  # без сети: цепочка, ссылки ключей, трасса, hooks
prokop doctor --live                           # пробный запрос (расходует токены, предупреждает)
```

`prokop turn --json`: в `usage` всегда есть `retries`, `provider_switches`,
`trace_path` (`0`, `0`, `null` без новых секций); прежние поля и их значения
сохранены. Отсутствующая трасса в `trace show|export` → код `1`; ссылка на
незаданную переменную из `providers.<имя>.keys` в `doctor` → код `1` с именем
переменной (без значений). Ограничения 0.14.0: hooks-команды/плагины из
конфига не исполняются, стриминг токенов в транспорте и `stream_reset` вне
релиза, схема `session_model_usage` не меняется, воспроизведение трассы
требует `capture: full`.

### Task Engine (очередь задач, opt-in)

Task Engine (0.15.0) — собственная очередь задач профиля в отдельном пакете
`prokop.tasks` и каталоге `<профиль>/tasks/`. Реестр `orchestrator/tasks.json` и его
очередь не участвуют; `cron`, `graph`, `subagents` и схема `state.db` v2 не меняются.
Задача — это запись с 9 статусами (`created`, `planned`, `running`, `waiting`,
`review`, `completed`, `failed`, `cancelled`, `paused`), жёсткой таблицей переходов и
зависимостями `needs` (DAG). Текст цели не хранится — только `prompt_hash = sha256[:16]`.

Секция профиля строгая и **opt-in**:

```yaml
# ~/.prokop/<профиль>/config.yaml
tasks:
  enabled: false            # исполнение (run/resume) требует true; add/list/show работают всегда
  max_parallel: 1           # одновременно running: 1..3
  max_attempts: 1           # попыток на задачу: 1..10 (retry из failed)
  max_wall_s: 1800          # предел настенных секунд одного хода (> 0)
  review: false             # итог хода сначала в review, а не в completed
  max_tasks: 1000           # предел числа задач в реестре
  retention_days: 30        # хранение терминальных задач (дней)
  stale_after_s: 3600       # TTL аренды running-задачи для recover
```

Не-словарь, неизвестный ключ или значение вне диапазона — `ConfigError` (код `1`).
Без секции `tasks` поведение 0.14.0 сохраняется, каталог `tasks/` не создаётся.

**Каталог состояния.** `<профиль>/tasks/`: `tasks.json` (реестр
`{"version": 1, "seq": N, "tasks": [...]}`, атомарная запись под `tasks.lock`),
`prompts/<task_id>.txt` (сырой текст цели), `journal/<task_id>.jsonl` (журнал
переходов и исполнения, секреты маскируются `***`), `results/<task_id>.txt`
(результат хода). Битый `tasks.json` перемещается в карантин
`tasks.json.broken-<ts>` (операция — код `1`); `doctor` только предупреждает и файл
не двигает.

**Переходы.** `created → planned | paused | cancelled`; `planned → running | paused |
cancelled`; `running → waiting | review | completed | failed`; `waiting → running`;
`review → completed | failed | cancelled`; `failed → planned` (retry при
`attempts < max_attempts` и готовых `needs`); `paused → created | planned | cancelled`.
Новая задача без `needs` получает `planned`, с `needs` — `created` (в `planned` — когда
все зависимости `completed`). Зависшая `running` с истёкшей арендой переводится
`recover` в `failed`.

**Команды.**

```bash
prokop tasks add "Собрать отчёт" [--id ID] [--title T] [--needs ID,...] [--priority N] \
    [--deadline ISO] [--max-attempts N] [--max-wall-s N] [--max-cost X] [--review] \
    [--acceptance TEXT] [--json]      # --budget — алиас --max-cost
prokop tasks list [--status STATUS] [--limit N] [--json]
prokop tasks show <id> [--json]       # без сырого goal: prompt_hash и путь результата
prokop tasks run <id> | --next [--provider P] [--model M] [--max-wall-s N] [--json]
prokop tasks resume <id> [--deny] [--note T] [--provider P] [--model M] \
    [--max-wall-s N] [--json]          # waiting → running после гейта
prokop tasks accept <id> [--note T]   # review → completed + продвижение зависимых
prokop tasks reject <id> [--reason T] # review → failed
prokop tasks pause <id>
prokop tasks cancel <id> [--note T]
prokop tasks retry <id>              # failed → planned при остатке попыток
prokop tasks recover [--json]         # running с истёкшей арендой → failed
prokop tasks prune [--days N] [--json]  # старые терминальные задачи
```

`add`/`list`/`show` работают без `tasks.enabled`, без ключа модели и без сети.
`run`/`run --next`/`resume` требуют `tasks.enabled: true` и выполняют один существующий
ход (`_turn_async`/`run_turn_resume`, `source="task"`, бюджеты из `max_wall_s`/`budget`;
для тестов — шов `Context.task_runner_factory`). Без `--title` заголовок —
`Задача <id>`, сырой `goal` хранится только в `prompts/<id>.txt`; `--max-wall-s N`
на `add` задаёт потолок хода задачи, на `run`/`resume` перекрывает `tasks.max_wall_s`
на запуск; `--max-cost X` (`--budget`) — потолок стоимости. `doctor` проверяет
секцию `tasks` и реестр (битый реестр — предупреждение, код `doctor` `0`).

**JSON-формы (`--json`):** `add` → `{"task", "generated_id"}`; `list` →
`{"count", "tasks"}`; `show`/`accept`/`reject`/`pause`/`cancel`/`retry` →
`{"task"}`; `recover` → `{"recovered", "count"}`; `prune` → `{"removed", "count"}`;
`run`/`resume` → `{"ran", "reason", "status", "task", "outcome"}` (+ `gate_id`,
`turn_id`, `session_id`, `run_id`, `question`, `command` для `waiting`; `command`
для `review`; `error` для `failed`; при занятой аренде — `reason="busy"`).

**Коды возврата:** `0` — успех (в т.ч. `run --next` при пустой очереди или лимите:
`{"ran": false, "reason": "empty|limit"}`); `1` — ошибка пользователя/конфигурации
(неизвестный id, дубль, плохой id, неизвестная зависимость, цикл, `max_tasks`,
недопустимый переход, `run`/`resume` при `enabled: false`, неверные аргументы,
битый реестр, `resume` не из `waiting`); `2` — исполнение задачи завершилось ошибкой
(задача `failed`, в т.ч. `deadline_exceeded`); `3` — задача ждёт человека (`waiting` с
`gate_id`/`turn_id`/`session_id` и командой `prokop tasks resume <id>`, `review` с
`accept`/`reject`) или занята живой арендой (`reason="busy"`). Секреты в вывод и
журнал не попадают — только `***`.

**Ограничения 0.15.0.** Исполнитель только `turn` — один существующий ход агента
(системный промпт байт-стабилен); `graph`/`subagent`/shell как исполнители — нет.
Демона и фонового расписания нет, с `cron` и `orchestrator` не сливается; MCP-инструментов
и команд TUI для задач нет; `acceptance` — метаданные без машинной автопроверки;
живые ходы модели в CI не проверяются; схема `state.db` v2 не меняется; новых
зависимостей нет.

### Веб-поиск и чтение страниц (набор `web`, opt-in; 0.17.0 — `browser` и `fetch_render`)

Веб выключен по умолчанию (`web.enabled: false` — авторитетный флаг: набор
`web` не попадает в схемы даже при `toolsets.enabled: [all]`, а прямой вызов
инструмента возвращает ошибку без сети). Секция `web` строгая: неизвестный
ключ (включая `api_key`), неверный тип или значение вне диапазона —
`ConfigError` (`web.<key>: ...`, код CLI 1).

```yaml
# ~/.prokop/<профиль>/config.yaml
web:
  enabled: true              # opt-in; false — набор web принудительно вычитается
  provider: ddg              # ddg (по умолчанию, без ключа) | searxng | mojeek | brave | serpapi | browser
  base_url: null             # обязателен для searxng (http/https, без user:pass)
  api_key_env: null          # имя переменной окружения; обязательно для brave/serpapi
  timeout_s: 10.0            # 1..30
  max_results: 5             # 1..10
  max_fetch_chars: 4000      # 200..20000
  max_fetch_bytes: 2000000   # 1024..10000000
  max_calls_per_turn: 8      # 1..50, вызовов на ход (кэш-хиты тоже считаются)
  cache_ttl_s: 300           # 0..3600; 0 — кэш выключен
  cache_max_entries: 128     # 1..1000 (глобально ≤512 записей в памяти процесса)
  browser:                   # провайдер browser (Playwright/Chromium, extra browser)
    engine: bing             # только bing
    search_url: null         # http/https шаблон ровно с одним {query}; null → https://www.bing.com/search?q={query}
    headless: true
    timeout_s: 20.0          # 1..60
  fetch_render: off          # off | fallback | always — JS-рендер web_fetch
```

Ошибки вложенной секции: `web.browser: ...` (не словарь), `web.browser.<key>:
...` (неизвестный ключ, тип/диапазон), `web.browser.search_url: ...` (не
http/https, `user:pass@`, пустой хост, порт вне 1..65535, не ровно один
`{query}` или лишние `{`/`}`), `web.fetch_render: ...` (не из
`off|fallback|always`). Провайдер `browser` не требует `base_url` и
`api_key_env`.

**Инструменты набора `web`:**

| Инструмент | Аргументы | Ответ |
|---|---|---|
| `web_search` | `query` (1..500, обяз.), `limit` 1..10 (по умолчанию 5) | JSON-массив `[{title, url, snippet, published_at}]` или `{"error": "..."}` |
| `web_fetch` | `url` (обяз.), `max_chars` 200..20000 (по умолчанию 4000) | `{"title", "text", "url", "truncated"}` или `{"error": "..."}` |

Эффективные лимиты — `min(limit, max_results)` и `min(max_chars,
max_fetch_chars)`; исключения наружу не выходят. Включение: `web.enabled:
true` (набор `web` добавляется в конец схем перед `subagents`) или явный
`toolsets.enabled: [core, web]` при включённом флаге; `toolsets.disabled:
[web]` сильнее флага.

**Провайдеры поиска:**

- `ddg` (по умолчанию) — HTML `https://html.duckduckgo.com/html/?q=...`,
  редиректы `/l/?uddg=...` раскрываются в целевой URL;
- `mojeek` — HTML-выдача;
- `searxng` — `{base_url}/search?q=...&format=json` (обязателен `base_url`);
- `brave` — JSON API, ключ в заголовке `X-Subscription-Token` из
  `os.environ[api_key_env]`; `serpapi` — ключ в параметре `api_key` из env.
  Платные провайдеры используются только при явном выборе и наличии
  переменной окружения; значение ключа в YAML не хранится и не попадает в
  ошибки/логи/результат. В выдачу попадают только `http/https` URL.
- `browser` (0.17.0) — браузерный провайдер Bing/Chromium через optional
  extra `browser` (Playwright, ленивый импорт; установка:
  `pip install -e "src[browser]"` и `playwright install chromium` — из кода
  браузер не скачивается). Выбирается **явно** (`provider: browser`):
  один браузер и один контекст на вызов (локаль `ru-RU`, viewport 1366×768,
  закрытие в `finally`; пула контекстов и `web.fallback` нет). Стартовый URL
  — подстановка `quote_plus(query)` в `browser.search_url` или
  `https://www.bing.com/search?q={query}`; навигация ждёт
  `domcontentloaded` и селектор `#b_results` (≤5 с, ошибки ожидания
  подавляются). Выдача: `li.b_algo` → первый `h2 a` (заголовок/URL) и первый
  `p` (сниппет), `published_at=""`, редиректы `bing.com/ck/a?...&u=a1<base64url>`
  раскрываются в целевой URL, в результаты попадают только валидные
  `http/https` URL. Пустая выдача — `поиск не дал результатов: browser`;
  таймаут `browser.timeout_s` — `таймаут браузера (Xs)`; ошибки Playwright
  не выходят наружу: «браузер: не удалось открыть страницу» / «браузер:
  ошибка рендера» (без query и тела страницы). Без extra `browser` — ошибка
  «для браузерного провайдера нужен playwright: установите extra browser
  (pip install 'prokop[browser]') и playwright install chromium».

**JS-рендер `web_fetch` (`fetch_render`, 0.17.0):**

- `off` (по умолчанию) — поведение 0.16.0: только `fetch_http`, браузер не
  запускается;
- `fallback` — сначала `fetch_http`; рендер браузером только если HTTP-ответ
  успешен и `len(text.strip()) < 200` символов; ошибки HTTP-пути (SSRF, HTTP
  4xx/5xx, таймаут, неподдерживаемый content-type) пробрасываются **без**
  фолбэка;
- `always` — сразу браузер, HTTP-запрос не выполняется.

Результат рендера — `{url, title, text, truncated}`: `url` — финальный
`page.url`, HTML очищается `extract_text` и обрезается до `max_chars`
(потолок `web.max_fetch_chars`), `truncated` — обрезка текста или HTML
(потолок 2 000 000 символов). Без extra `browser` — «для JS-рендера нужен
playwright: установите extra browser (pip install 'prokop[browser]') и
playwright install chromium». Таймаут — `таймаут браузера (Xs)`, прочие
ошибки драйвера — «fetch: ошибка браузера».

**SSRF и чтение страниц:**

- схемы только `http`/`https`; `user:pass@` запрещён; порт 1..65535; хост
  резолвится один раз на хоп, **все** адреса должны быть публичными
  (блокируются `127/8`, `10/8`, `172.16/12`, `192.168/16`, `169.254/16`,
  `100.64/10`, `::1`, `fc00::/7`, `fe80::/10`, `2001:db8::/32`, IPv4-mapped
  IPv6 проверяется как IPv4; `localhost`/`.localhost` — без DNS);
- подключение идёт на **закреплённый** проверенный IP (URL с IP + заголовок
  `Host` исходного хоста + `sni_hostname` для HTTPS), резолвер повторно не
  вызывается — защита от DNS rebinding/TOCTOU;
- `follow_redirects=False`, `trust_env=False`, ручные редиректы ≤3 с
  повторным `validate_url` + `check_public_host` на каждом хопе;
- whitelist content-type: `text/html`, `text/xhtml`,
  `application/xhtml+xml`, `text/plain` (иначе ошибка с типом, например
  `application/pdf`, без тела); потоковое чтение до `max_fetch_bytes` с
  обрывом и `truncated=true`; charset: заголовок → meta-sniff → `utf-8`
  (`errors="replace"`); из HTML удаляются `script/style/noscript/nav/header/
  footer/aside/form/svg/template/iframe`, блочные теги дают переводы строк,
  `<title>` извлекается, текст обрезается до `max_fetch_chars`;
- **браузерный путь (0.17.0):** `BrowserGuard.check_url` (`validate_url` +
  `check_public_host` с инъектируемым резолвером) проверяет стартовый URL до
  вызова драйвера и финальный `page.url` после рендера; приватный литерал,
  DNS→приватный, `localhost`, `file://`, `javascript:`, `chrome://`, `ftp://`
  — `WebBlockedError` без запуска браузера. `page.route("**/*", ...)`:
  публичные запросы `continue_()`, навигация/редиректы/субресурсы на
  приватный или запрещённый адрес — `abort()` + первая причина →
  `WebBlockedError`; ресурсы `image`/`media`/`font` абортируются без загрузки
  (без ошибки). Остаточный DNS-TOCTOU внутри Chromium (браузер резолвит хост
  сам) снимается только изоляцией — отдельный контур.

**Кэш, K и область хода:**

- кэш — `OrderedDict` в памяти процесса (на диск не пишется); ключ поиска
  `(owner, "search", provider, base_url, query.casefold().strip(), limit)`
  (для `browser` вместо `base_url` — `browser.search_url` или Bing-шаблон),
  чтения `(owner, "fetch", url, max_chars)`, где `owner` — `session_id`
  (стабилен в chat/gateway) или `turn_id` (без сессии кэш в пределах хода);
  TTL `cache_ttl_s` (0 выключает), размер ≤ `cache_max_entries`, глобально
  ≤512 записей, вытесняются самые старые;
- `prokop.tools.scope` держит `ContextVar` хода (`turn_id`, `session_id`,
  счётчик вызовов); `AgentTurn.run`/`resume` привязывают и сбрасывают её в
  `try/finally` (после хода область пуста);
- `max_calls_per_turn` (K) считается до кэш-поиска, включая кэш-хиты; при
  исчерпании — ошибка «лимит вызовов веб-инструментов на ход исчерпан
  (K=...)» без сети; новый ход начинает счётчик с нуля.

**Ошибки и приватность:** «таймаут чтения (Xs)», «таймаут браузера (Xs)»,
«HTTP <code> для <host>», «поиск не дал результатов: <provider>», «не задана
переменная окружения <ENV> для провайдера <provider>», «веб-инструменты
выключены (web.enabled: false)», подсказки playwright для браузерного
провайдера и JS-рендера. Логи `web_search`/`web_fetch` пишут только
провайдера, число результатов, host, символы, `truncated`, `cached`, `ms` —
без текста запроса, содержимого страниц и ключей.

**`doctor`:** чек `веб` без сети — выключен / провайдер и лимиты; для
`brave`/`serpapi` — наличие переменной окружения ключа; если задействован
браузер (`provider: browser` или `fetch_render != off`) — наличие пакета
`playwright` через `importlib.util.find_spec` (без импорта, браузера и сети):
есть → `; браузер: playwright` и `; JS-рендер: <режим>`; нет — предупреждение
(`ok=false`) с `pip install 'prokop[browser]'` и `playwright install chromium`.
Без браузерных настроек текст и `ok` чека не меняются.

**Ограничения:** капчи и anti-bot-защита не обходятся, селекторы выдачи Bing
хрупкие (провайдер конфигурируем через `browser.search_url`); Chromium
занимает 200–500 МБ памяти, один браузер на вызов (без пула и фонового
процесса); нет авто-fallback `web.fallback` и движков кроме Bing; `playwright
install` из кода не запускается; авторизация/соцсети — нет, истории поиска на
диске нет, флага `allow_private` нет; платные API — только явно. JS-рендер и
браузерный провайдер — opt-in extra `browser`; без него поведение 0.16.0
(`ddg` + статический HTML/текст) сохраняется.

### Документы (набор `documents`, CLI `docs`)

Сборка документа из лёгкого Markdown: `prokop docs build` (CLI) или
инструмент `document_create` (набор `documents` — обычный тулсет,
включается через `toolsets.enabled`, например `[core, documents]` или
`[all]`). PDF/DOCX требуют optional extra `docs` (ReportLab, python-docx);
библиотеки импортируются лениво, без них HTML работает, а PDF/DOCX дают
`DocumentError` с подсказкой установить `prokop[docs]`. Шрифт PDF берётся из
секции `documents` профиля:

```yaml
# ~/.prokop/<профиль>/config.yaml
documents:
  font_path: null            # TTF с кириллицей для PDF; null — автопоиск
```

Порядок поиска шрифта: `documents.font_path` → `C:\Windows\Fonts\
DejaVuSans.ttf` (+Bold) → `arial.ttf` (+arialbd) → Linux DejaVu → Linux
Liberation → macOS Arial; жирный необязателен. Ничего нет —
«не найден TTF-шрифт с кириллицей: задайте documents.font_path».

**Markdown-подмножество:** заголовки `#`/`##`/`###` (1–3; `####` — абзац),
абзацы, маркированные (`-`, `*`, `+`) и нумерованные (`1.`, `1)`) списки,
pipe-таблицы с обязательной строкой-разделителем `|---|` (без неё — абзац),
блоки кода в тройных обратных кавычках, инлайн `**bold**`, `*italic*`,
`` `code` ``. Пустой текст — `DocumentError("пустой документ")`;
несовпадение колонок — `DocumentError("таблица: строка N содержит M колонок,
ожидалось K")`. Нумерация заголовков — `1`, `1.1`, `1.1.1` с нормализацией
пропуска уровня вверх (десять `##` без `#` — соседи `1..10`), якоря `sec-…`.

**Шаблоны:** `report` («Отчёт»), `spec` («ТЗ»), `guide` («Инструкция»);
подписи титула и оглавления на русском (`lang: ru`) или английском
(`lang: en`); CSS A4: поля, шрифты, цвета, титульный лист, оглавление,
таблицы, код. Неизвестный шаблон — `DocumentError`.

**Титул и форматы:** название, автор, дата (пустая — сегодня `YYYY-MM-DD`),
версия. HTML5 — `<meta charset="utf-8">`, инлайн-CSS, `<section
class="title-page">`, `<nav class="toc">` со ссылками `#sec-…`, `html.escape`
всего пользовательского текста; номеров страниц в HTML нет. PDF — A4,
встроенный TrueType (`/FontFile2`), оглавление с реальными номерами страниц
(`TableOfContents` + `multiBuild`), колонтитул «Стр. N из M» (двухпроходный
подсчёт). DOCX — титульный лист + разрыв, `Heading 1..3` с явными номерами,
`List Bullet`/`List Number`, `Table Grid`, код `Courier New`, поле
`TOC \o "1-3" \h \z \u` (обновите в Word по F9), колонтитул `PAGE`/`NUMPAGES`,
свойства title/author, шрифт Calibri.

**CLI `prokop docs`:**

```bash
prokop docs build --input note.md --out report.pdf --format pdf \
    --template spec --title "ТЗ" --author "Автор" --date 2026-12-15 \
    --version 1.0 --lang ru --json
prokop docs templates --json       # {"templates": [{"name","title","title_en"}], "count": 3}
prokop docs --help                 # справка, код 0
```

- `--input` — UTF-8 Markdown-файл; `--out` — путь результата, расширение
  обязательно соответствует формату (`.html`/`.pdf`/`.docx`); `--format` —
  `html|pdf|docx`; `--template` — `report|spec|guide` (по умолчанию
  `report`); `--title` по умолчанию — stem входного файла; `--lang` —
  `ru|en` (по умолчанию `ru`); `--json` — машиночитаемый вывод
  `{"ok": true, "path", "format", "template", "sections", "pages", "bytes"}`.
- Путь вывода CLI не ограничен рабочим пространством (`restrict_to_workspace=
  False`), но политика путей профиля (`get_policy().check_path(..., mode=
  "write")`) действует: `DENY` → код 1. `font_path` читается из конфигурации
  профиля.
- Коды: `0` — успех; `1` — ошибка использования/формата/языка/шаблона,
  отсутствующий/нечитаемый файл, пустой Markdown, битая таблица,
  несовпадение расширения, запрет политики, `ConfigError`, `DocumentError`.
  Сеть не используется.

**Инструмент `document_create`** (набор `documents`):

```json
{
  "markdown": "# Отчёт\n\nТекст…",
  "out_path": "reports/out.pdf",
  "format": "pdf",
  "template": "report",
  "title": "Отчёт",
  "author": "Автор",
  "date": "",
  "version": "1.0",
  "lang": "ru"
}
```

Обязательны `markdown`, `out_path`, `format`, `title` (1..200); ответ —
`{"ok": true, "path": "<абс. путь>", "format", "template", "sections",
"pages", "bytes"}` (для PDF `pages` — целое, для HTML/DOCX — `null`) или
`{"error": "..."}`. Путь — строго внутри `PROKOP_WORKSPACE` (`..` и выход за
корень запрещены), перезапись разрешена, запись атомарная (temp +
`replace_file`, `.tmp` не остаются).

**Ограничения:** в HTML нет номеров страниц; DOCX-оглавление заполняется
Word по F9; нет авторизации/капч/соцсетей, истории поиска на диске,
диаграмм/ЭЦП/совместного редактирования, конвертации DOCX→PDF/LibreOffice;
WeasyPrint/Jinja2/trafilatura/bs4/markdown не добавлялись в зависимости;
`web.enabled: false` по умолчанию (браузерный провайдер и JS-рендер — только
opt-in extra `browser`). `doctor` показывает чеки `веб` и `документы`
(шаблоны, библиотеки extra `docs`, найденный шрифт, наличие `playwright` для
браузерного пути; предупреждения с подсказками, сеть не используется).
Шаблон навыка — `docs/skills/documents/SKILL.md`.

### Граф и рой: `graph run` за 3 строки
Граф — python-файл с `build() -> Graph`; CLI проверяет его и исполняет.
```bash
# 1) собрать и проверить без модели (корректность, structure_hash)
prokop --json graph validate experiments/2026-12-16_M4-swarms/graphs/sweep-domains.py

# 2) исполнить: 13 шагов-хостов под fan_out(limit=3), затем сведение и отчёт
prokop --json graph run experiments/2026-12-16_M4-swarms/graphs/sweep-domains.py
```
Готовый rой на реальных данных — `experiments/2026-12-16_M4-swarms/`:
`sweep-domains` (13 хостов реестра доменов) и `legal-deadlines` (сроки картотеки
`DL`, запись — только payload за гейтом `wait("approve_write")`), плюс
детерминированные сборщики данных, независимый чекер отчёта и харнесс
`run.py` с `results.jsonl`/`report.md`/`evidence.ok`. Запуск с профилем и
машинным учётом стоимости:
```bash
python experiments/2026-12-16_M4-swarms/run.py --graph sweep-domains
python experiments/2026-12-16_M4-swarms/scripts/check_report.py --graph sweep-domains
```

## 6. Тесты
```bash
cd src
python -m pytest tests -q
```

## 7. Устранение неполадок

| Симптом | Причина / решение |
|---|---|
| `НЕТ КЛЮЧА` в `smoke_live.py` | Задайте `DEEPSEEK_API_KEY` или положите в `src/.env` |
| `ModuleNotFoundError: prokop` | Выполните `pip install -e src` из корня |
| Модель не отвечает / таймаут | Проверьте ключ, сеть, `base_url` провайдера |
| Второй вызов модели падал на тул-коллах | Исправлено в 0.1.0 (сериализация `tool_calls`); обновитесь |
| Инструменты `prokop_*` не видны в opencode | Перезапустите opencode после правки конфига |

## 8. Куда дальше

- `docs/PRODUCT_SPEC.md` — полная спецификация и роадмап.
- `docs/FAQ.md` — частые вопросы.
- `SOUL.md` — личность агента.
