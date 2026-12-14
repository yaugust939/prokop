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

- [ ] 3.1 `backends/config.py`: тип `docker` строит `DockerBackend` из секции
- [ ] 3.2 `DockerOptions.from_dict` получает образ, уровень, сеть, `user`,
  `tmpfs`, лимиты
- [ ] 3.3 Тихий откат запрещён: недоступный Docker — `InfrastructureError`
- [ ] 3.4 Тесты выбора бэкенда и запрета отката

## 4. `until_bash` через бэкенд (T-03)

- [ ] 4.1 `run_command` с ожиданием условия исполняется выбранным бэкендом
- [ ] 4.2 Тест: ожидание внутри контейнера использует тот же argv-контракт

## 5. `doctor` (T-04)

- [ ] 5.1 Проверка CLI и демона без запуска команд агента
- [ ] 5.2 Вывод бэкенда, уровня, образа; предупреждение без сбоя
- [ ] 5.3 Тесты `doctor` для трёх состояний

## 6. Версия и документация (T-05)

- [ ] 6.1 Версия `0.9.0`, `CHANGELOG.md`
- [ ] 6.2 `README.md`/`docs/GUIDE.md`: включение Docker и ограничения уровней
- [ ] 6.3 `openspec archive prokop-docker-backend` после приёмки волны
