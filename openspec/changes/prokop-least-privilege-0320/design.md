## Решение

Шаблоны systemd задают двух разных пользователей сервисов (`prokop` для шлюза, `prokop-proxy` для прокси), чтобы компрометация одного процесса не давала доступ к секретам и состоянию другого. Код, venv и сертификаты принадлежат `root` и не доступны на запись сервисам; шлюз пишет только в `PROKOP_HOME=/var/lib/prokop/home`, прокси — только в `/opt/gigachat-proxy/logs`. Секреты шлюза лежат в `EnvironmentFile=/etc/prokop/prokop-gateway.env` (`0600 root:root`), который systemd читает до сброса привилегий; прокси читает `.env` рядом с `proxy.py` (`0640 root:prokop-proxy`).

`ProtectHome=yes` скрывает `/root`, поэтому абсолютные пути внутри env (например, `SSL_CERT_FILE`) должны указывать на файлы вне `/root`; на стенде бандл перенесён в `/etc/ssl/certs/prokop-ca-bundle.pem` (`0644 root:root`), а `/etc/prokop` остаётся `0750 root:root`, чтобы сервисные пользователи не читали env-файл напрямую. По `systemd.exec` значения из `EnvironmentFile=` перекрывают одноимённые `Environment=` юнита: README требует проверить, что env не переопределяет `PROKOP_HOME`/`PROKOP_PROFILE`/`PYTHONDONTWRITEBYTECODE` вопреки юниту.

Тесты `tests/test_systemd_hardening.py` разбирают шаблоны и требуют непривилегированных пользователей, разных для двух сервисов, `ProtectSystem=strict`, `NoNewPrivileges=yes`, `UMask=0077`, единственный `ReadWritePaths`, пустой `CapabilityBoundingSet` и отсутствие значений секретов в юнитах.

## Границы

Шаблоны не изолируют процессы на уровне ядра (namespaces/контейнеры) сверх директив systemd и не заменяют отдельную ОС-изоляцию; перенос старых резервных копий и аудит прав вне сервисов остаются задачами администратора. На Windows/macOS systemd-шаблоны не применяются. `ProtectSystem=strict` оставляет запись только в `ReadWritePaths`; домашний каталог пользователя `/var/lib/prokop` не writable, поэтому компоненты, использующие `Path.home()`/`~/.cache`/`~/.local` (например, оркестратор), при включении потребуют переноса путей в `PROKOP_HOME` или расширения `ReadWritePaths`. Откат на снимок `/root/prokop-home` теряет состояние, накопленное после миграции, если его не скопировать обратно.
