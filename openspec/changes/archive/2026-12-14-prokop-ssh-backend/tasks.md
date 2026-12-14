# Tasks: prokop-ssh-backend

Волна 1 — контракт бэкенда и спека (T1, T2); волна 2 — выбор из
конфигурации, CLI (`--backend`, `doctor`), версия и документация.

## 1. Спека (T-00)

- [x] 1.1 `.openspec.yaml`, `proposal.md`, `design.md`, `tasks.md` change'а
- [x] 1.2 Дельта `specs/backends/spec.md`: ssh opt-in, argv клиента,
  POSIX-цитирование, рабочий каталог без синхронизации, запрет окружения,
  категории `255`, проверка ключа хоста, белый список опций, строгая секция,
  таймаут, диагностика без сети
- [x] 1.3 `openspec validate prokop-ssh-backend --strict` — valid
- [x] 1.4 `openspec validate --all --strict` — 0 failed

## 2. Бэкенд (T1)

- [x] 2.1 `backends/ssh.py`: `SSHOptions` (frozen, `__post_init__`,
  `from_dict`, `KNOWN_OPTION_KEYS`, `_validate_config_section`)
- [x] 2.2 Чистые `build_ssh_argv(options, remote_workdir=…, argv=…)` и
  `build_remote_command(remote_workdir, argv)`; ровно один элемент после хоста
- [x] 2.3 POSIX-цитирование каждого элемента argv, `cd … && exec …`
- [x] 2.4 `SSHBackend.run`/`run_argv`: env запрещён, `cd` без соединения,
  локальный cwd → `remote_workdir`, выход за корень — ошибка
- [x] 2.5 Классификация `255` по stderr (`network`, `auth`, `host_key`,
  `identity`, `config`), провал `cd`-префикса, нераспознанный `255` — результат
- [x] 2.6 Таймаут с `kill_tree`, `timed_out=True`, код `-1`; обрезка вывода и
  файл-свалка `0600`
- [x] 2.7 Белый список `ssh_options`; `ProxyCommand`/`LocalCommand`/
  `PermitLocalCommand`/`KnownHostsCommand`/`Match`/`Hostname` — ошибка с
  именем ключа
- [x] 2.8 `_cli_env` — только белый список клиентских переменных,
  `os.environ` не форвардится
- [x] 2.9 `pytest tests -q` — без регрессий (2245 passed, 2 skipped)

## 3. Тесты бэкенда (T5)

- [x] 3.1 `tests/test_ssh_backend.py`: фейковый клиент в `tmp_path`
  (`ssh_bin = [python, fake.py]`), без сети и бинарных ассетов (102 теста,
  1 POSIX-only под `skipif(os.name == "nt")`)
- [x] 3.2 Golden argv: порядок флагов, один элемент после хоста, keepalive,
  `IdentitiesOnly` только с ключом, все три режима проверки хоста
- [x] 3.3 Инъекции: `;`, `&&`, `$(…)`, `|`, `>`, кавычки, пробел, перевод
  строки, `\` — round-trip через `shlex.split` равен исходному argv; реальный
  `sh -c` на ubuntu/macos
- [x] 3.4 Коды: 0, 126, 254 — результат; 255 с каждой категорией — ошибка
  (причина ≤200, `host_key` с `ssh-keyscan`); 255 без признака — результат;
  `OSError` — ошибка
- [x] 3.5 Таймаут: `timed_out`, код `-1`, `kill_tree` вызван; обрезка вывода и
  файл-свалка
- [x] 3.6 `from_dict`: неизвестный ключ (включая `level`/`command_timeout`),
  битый хост/порт/user/workdir, отсутствующий ключ, отсутствующий каталог
  known_hosts, запрещённые и чужие опции `-o`, тело ключа не всплывает
- [x] 3.7 `tests/test_ssh_backend_selection.py`: профиль `type: ssh` (payload
  `backend: ssh`, `-T` первым), `enabled: false` без отката на local, `DENY`
  до бэкенда, `until_bash` через ssh (и `DENY` в условии), отказ `env` без
  секрета в журнале, чек `doctor` с фейковым клиентом, реальный `ssh` не
  запускается

## 4. Выбор из конфигурации (T3)

- [x] 4.1 `backends/config.py`: тип `ssh` строит `SSHBackend` из секции
  `backends.ssh`; `SSHOptions.from_dict` — единственная точка разбора;
  `ssh` исключён из `extra`, `BackendConfig.ssh` — поле конфигурации
- [x] 4.2 Тихий откат запрещён: `enabled: false` при выбранном ssh —
  `InfrastructureError`, локальное исполнение не подставляется
- [x] 4.3 `enabled: true` без `host`/`remote_workdir` — ошибка конфигурации
  на разборе, а не при первой команде
- [x] 4.4 `backends/__init__.py`: экспорт `SSHBackend`, `SSHOptions`,
  `build_ssh_argv`
- [x] 4.5 `tests/test_backend_config_ssh.py`: разбор секции, неизвестный ключ,
  обязательный хост, относительный каталог, отсутствующий ключ, выключенный ssh

## 5. CLI (T4)

- [x] 5.1 `doctor`: наличие клиента и разбор его конфигурации
  (`<ssh_bin…> -G <host>`) без подключения к хосту, без чтения ключей и записи
  known_hosts; проба ≤ 3 с
- [x] 5.2 Вывод: `пользователь@хост:порт`, ключ (путь или `agent`), режим
  проверки хоста, `remote_workdir`; недоступный клиент, выключенный бэкенд,
  битая секция и ненулевой код — предупреждение, а не сбой
- [x] 5.3 ssh выбирается только секцией профиля (`type: ssh`) и `enabled:
  true`; отдельного флага разового выбора в этой волне нет
- [x] 5.4 Подсказка инфраструктурного сбоя различает docker и ssh
  (`tools/command.py`); текст `_parse_backends` допускает `local|docker|ssh`
- [x] 5.5 `tests/test_cli_doctor_ssh.py`: не выбран, нет клиента, выключен,
  битая секция, готовая проба, отказ разбора и потолок времени

## 6. Версия и документация (T7)

- [x] 6.1 Версия `0.12.0` (`src/pyproject.toml`, `prokop.__version__`), раздел
  `[0.12.0] - 2026-12-14` в `CHANGELOG.md`: SSH opt-in, argv/цитирование,
  `remote_workdir`, env не форвардится, коды 255 → категории, `doctor` без
  сети, строгая секция, allowlist `-o`; тесты (2408 passed, 3 skipped на
  Windows; на Linux/macOS — 2 skipped) и известные ограничения
- [x] 6.2 Доки: `docs/GUIDE.md` — раздел «Терминальный бэкенд (SSH, opt-in)»
  (YAML, что делает `doctor`, коды/категории, первые шаги с `ssh-keyscan`,
  ограничения); `docs/EVOLUTION.md` — строка 12 таблицы и абзац P2 (бэкенды
  `local`/`docker`/`ssh` закрыты); `docs/PARITY.md` — SSH есть, гэпом
  остаётся только серверлесс; `docs/FAQ.md`, `README.md` — три бэкенда
- [x] 6.3 Добиты вне-списочные устаревшие места: `docs/PRODUCT_SPEC.md`
  (версия 0.12.0 в шапке, ограничения, пункт 0.12 в роадмапе, «SSH — позже»),
  `docs/ROADMAP.md` (примечание 0.12.0: SSH сделан), `BACKLOG.md` (W6 — SSH,
  gateway RU, model router сделаны), `docs/EVOLUTION.md` (строка 9: SSH не
  «позже»), цифры тестов «1807» в `README.md`, `docs/FAQ.md`, `docs/GUIDE.md`,
  `docs/PARITY.md`, `docs/PRODUCT_SPEC.md` → 2408 passed, 3 skipped (собрано
  2411)

## 7. После приёмки (вне задач волны)

- [ ] 7.1 `openspec archive prokop-ssh-backend` — только после G4 и мержа
  интегратором; в этом прогоне change остаётся открытым

## 8. Правки по ревью G4 (changes)

- [x] 8.1 MAJOR: `connect_timeout` — целое 1..60 (`_bounded_int`), `bool`,
  дробное, нечисловое, `0`, `61` → `InfrastructureError` с именем
  `backends.ssh.connect_timeout`; тесты на все шесть значений и на валидные
  `1`, `60`, `"10"`, `30`
- [x] 8.2 MAJOR: провал `cd` сигналит сам префикс — `cd <q> || { echo
  prokop:remote-workdir-missing >&2 ; exit 1 ; } && exec …`; маркер
  распознаётся при любом коде возврата (реальный `sh`/`bash`/`dash` даёт код
  `1`), текст оболочки без маркера — результат команды; проверено реальным
  bash (WSL) и фейком с кодом 1
- [x] 8.3 MEDIUM: `ssh_bin` — строка или последовательность непустых строк;
  `42`, словарь, `True`, `""`, `[123]` → `InfrastructureError`
  `backends.ssh.ssh_bin`; `doctor` на такую секцию — предупреждение, код `0`
- [x] 8.4 LOW: проба `doctor` (`ssh -G`) идёт с окружением `client_env`, а не
  со всем `os.environ`; тест с секретом в `os.environ` и в `ctx.env`
- [x] 8.5 LOW: `timeout=None` → `DEFAULT_TIMEOUT` (120.0) в `SSHBackend`
  (в том числе через `resolve_backend` без `backends.timeout`); `docker` не
  затронут
- [x] 8.6 Доки приведены к факту: `spec.md` (форма команды, маркер `cd`,
  сценарии ложного срабатывания, `connect_timeout`, `ssh_bin`, таймаут по
  умолчанию, окружение пробы), `design.md` D3/D4/D9/D10/D11, `GUIDE.md`,
  `CHANGELOG.md`, `docs/EVOLUTION.md`, `docs/PARITY.md`, `proposal.md`
