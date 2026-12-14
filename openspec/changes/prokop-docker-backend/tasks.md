# Tasks: prokop-docker-backend

Волна 1 — контракт бэкенда и спека; волна 2 — выбор из конфигурации, уровни в
слое политик, `doctor`, версия.

## 1. Спека (T-00)

- [x] 1.1 `proposal.md`, `design.md`, `tasks.md`, `.openspec.yaml` change'а
- [x] 1.2 Дельта `specs/backends/spec.md`: Docker opt-in, уровни изоляции,
  рабочий каталог, секреты, коды и таймаут, расширенный выбор из конфигурации
- [x] 1.3 Дельта `specs/cli/spec.md`: `doctor` проверяет Docker
- [x] 1.4 `openspec validate prokop-docker-backend --strict` — valid

## 2. Бэкенд (T-01)

- [x] 2.1 `backends/execution.py`: `child_env`, `kill_tree`, `CD_RE`,
  `detect_cd`, `OUTPUT_ENCODING`, `UTF8_ENV`, `_SHELL_META`
- [x] 2.2 `backends/local.py`: импорт примитивов, имена `_child_env`, `_CD_RE`,
  `_kill_tree`, `OUTPUT_ENCODING`, `UTF8_ENV` сохранены как атрибуты
- [x] 2.3 `backends/docker.py`: `DockerOptions` (+`from_dict`), чистый
  `build_docker_argv`, `DockerBackend.run`/`run_argv`
- [x] 2.4 Уровни `restricted`/`workspace`/`privileged`, отказ от ослабления
- [x] 2.5 cwd host→`/workspace`, `cd` без запуска контейнера, выход за корень
- [x] 2.6 Коды 125/126/127, `OSError`, таймаут с `kill_tree` и `rm -f`
- [x] 2.7 `backends/__init__.py`: экспорт `DockerBackend`, `DockerOptions`,
  `build_docker_argv`
- [x] 2.8 `tests/test_docker_backend.py`: фейковый CLI в `tmp_path`, без
  бинарных ассетов
- [x] 2.9 `pytest tests -q` — без регрессий

## 3. Выбор из конфигурации (T-02)

- [x] 3.1 `backends/config.py`: тип `docker` строит `DockerBackend` из секции;
  `backend_from_profile(...)` — единая точка выбора по профилю
- [x] 3.2 `DockerOptions.from_dict` получает образ, уровень, сеть, `user`,
  `tmpfs`, лимиты, `mounts`; `Config.backends` с round-trip через файл
- [x] 3.3 Тихий откат запрещён: выбранный, но выключенный или недоступный
  Docker — `InfrastructureError`
- [x] 3.4 Валидация секции: уровень, сеть, `mounts.source`, `target` внутри
  `/workspace`, запятая/кавычка/UNC в путях, `user` на уровне `restricted`
- [x] 3.5 `tests/test_backend_config_docker.py` — разбор, round-trip, тексты ошибок

## 4. Проводка выбора (T-03)

- [x] 4.1 `tools/command.py`: бэкенд из профиля, `payload["backend"]` только
  для не-local, `InfrastructureError` → `{ok: false, error, hint}`
- [x] 4.2 `graph/runner.py`: `until_bash` идёт тем же helper'ом
- [x] 4.3 `tests/test_backend_selection.py`: docker/выключенный/локальный,
  отказ политики до бэкенда, условие графа через контейнер

## 5. `doctor` (T-04)

- [x] 5.1 Проверка CLI и демона без запуска команд агента (проба ≤ 3 с)
- [x] 5.2 Вывод бэкенда, уровня, образа; предупреждение без сбоя
- [x] 5.3 Тесты `doctor`: local, нет CLI, выключен, молчащий фейк, готовый демон

## 6. Версия и документация (T-05)

- [x] 6.1 Версия `0.9.0` (`pyproject.toml`, `prokop.__version__`), раздел
  `[0.9.0] - 2026-12-14` в `CHANGELOG.md` с известными ограничениями
- [x] 6.2 Доки: `PRODUCT_SPEC` (версия, 1792 теста, ограничения, роадмап),
  `README`/`FAQ`/`GUIDE`/`PARITY` (цифра тестов), `GUIDE` — раздел
  «Терминальный бэкенд (Docker, opt-in)», `EVOLUTION`/`ROADMAP`/`BACKLOG` —
  P2 Docker закрыт, SSH в очереди

## 7. После приёмки (вне T-05)

- [ ] 7.1 `openspec archive prokop-docker-backend` — только после G4 и мержа
  интегратором; в этом прогоне change остаётся открытым
