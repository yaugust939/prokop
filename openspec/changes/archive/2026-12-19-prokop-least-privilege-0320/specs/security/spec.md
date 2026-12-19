## ADDED Requirements

### Requirement: Минимальные привилегии сервисов

Репозиторий SHALL содержать шаблоны systemd-юнитов для шлюза и GigaChat-прокси в `deploy/systemd/`. Шлюз SHALL запускаться от системного пользователя `prokop`, прокси — от отдельного системного пользователя `prokop-proxy`; оба MUST не быть `root` и MUST различаться. Юниты MUST задавать `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, пустой `CapabilityBoundingSet` и `UMask=0077`. Шлюз SHALL иметь единственный `ReadWritePaths=/var/lib/prokop/home` и `EnvironmentFile` в `/etc/prokop/` (файл `0600 root:root`), прокси — единственный `ReadWritePaths=/opt/gigachat-proxy/logs`; код, venv и сертификаты MUST быть доступны сервисам только на чтение. Значения секретов MUST NOT содержаться в юнитах. После перезапуска сервисы SHALL работать под своими пользователями, а профиль — сохранять конфигурацию, секреты и данные.

#### Scenario: Шаблоны проходят проверку

- **WHEN** тесты разбирают `deploy/systemd/*.service`
- **THEN** пользователи не root и различны, директивы песочницы и единственный `ReadWritePaths` у каждого сервиса заданы, значений секретов нет

#### Scenario: Перезапуск на стенде

- **WHEN** сервисы перезапущены после миграции
- **THEN** `prokop-gateway` работает от `prokop`, `gigachat-proxy` — от `prokop-proxy`, `prokop` не может читать env-файл шлюза и писать в код/venv, а приёмочные проверки пакета и backup/audit проходят под пользователем `prokop`
