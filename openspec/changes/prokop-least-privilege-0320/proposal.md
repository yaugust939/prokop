## Why

Сервисы `prokop-gateway` и `gigachat-proxy` на стенде работали от `root` без песочницы systemd: процесс шлюза мог читать и менять любые файлы, включая чужие секреты и системные каталоги.

## What Changes

В репозиторий добавлены проверяемые шаблоны systemd-юнитов `deploy/systemd/prokop-gateway.service` и `deploy/systemd/gigachat-proxy.service` с разными системными пользователями без входа (`prokop`, `prokop-proxy`), `ProtectSystem=strict`, `NoNewPrivileges=yes`, `ProtectHome=yes`, пустым `CapabilityBoundingSet`, `UMask=0077` и единственным `ReadWritePaths` у каждого сервиса. Документирована миграция состояния из `/root` в `/var/lib/prokop/home`, секретов — в `/etc/prokop/prokop-gateway.env` (`0600 root:root`), права прокси и проверка после перезапуска.

## Capabilities

### Modified Capabilities
- `security`: шаблоны развёртывания сервисов с минимальными привилегиями.

## Impact

Ядро PROKOP и его API не меняются. Шаблоны применяются на Linux/systemd; на стенде LXC 103 сервисы переведены на пользователей `prokop` и `prokop-proxy` с повторной приёмкой после перезапуска. Остаточные ограничения: контейнерные границы и ОС-изоляция — вне ядра; старые резервные копии в `/root` остаются под правами root.
