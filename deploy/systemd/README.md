# systemd: минимальные привилегии сервисов PROKOP

Шаблоны `prokop-gateway.service` и `gigachat-proxy.service` запускают два
сервиса от **разных системных пользователей без входа** (`prokop` и
`prokop-proxy`). Код, venv и сертификаты принадлежат `root` и доступны
сервисам только на чтение; запись разрешена только в состояние профиля
(`/var/lib/prokop/home`) и логи прокси (`/opt/gigachat-proxy/logs`).

## Что делают шаблоны

| Директива | Назначение |
|---|---|
| `User=/Group=` | непривилегированный пользователь сервиса |
| `ProtectSystem=strict` | вся ФС только чтение, кроме `ReadWritePaths` |
| `ReadWritePaths=` | gateway — `/var/lib/prokop/home`, proxy — `/opt/gigachat-proxy/logs` |
| `ProtectHome=yes` | скрывает `/root` и `/home` из пространства имён сервиса |
| `NoNewPrivileges=yes`, `CapabilityBoundingSet=` | запрет повышения привилегий и capabilities |
| `PrivateTmp=yes`, `PrivateDevices=yes` | изолированные `/tmp` и устройства |
| `RestrictAddressFamilies=` | только `AF_UNIX`, `AF_INET`, `AF_INET6` |
| `UMask=0077` | новые файлы состояния создаются без доступа группы и других |

## Установка и миграция (Linux/systemd 252+)

1. Создайте пользователей:
   ```bash
   useradd --system --user-group --home-dir /var/lib/prokop --shell /usr/sbin/nologin prokop
   useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin prokop-proxy
   ```
2. Остановите старые сервисы и сохраните резервные копии юнитов, env и
   каталога профиля в место, доступное только `root`. Исходные
   `/root/prokop-home` и `/root/prokop-test.env` не изменяйте — они остаются
   снимком для отката.
3. Подготовьте код и перенесите состояние профиля. `/opt/prokop` должен быть
   `0755` (сервисные пользователи читают и исполняют код, но не пишут в него):
   ```bash
   chmod 0755 /opt/prokop
   chmod -R a+rX /opt/prokop/src /opt/prokop/.venv
   chmod -R go-w /opt/prokop/src /opt/prokop/.venv /opt/prokop
   install -d -m 0750 -o prokop -g prokop /var/lib/prokop /var/lib/prokop/home
   cp -a /root/prokop-home/. /var/lib/prokop/home/
   chown -R prokop:prokop /var/lib/prokop/home
   chmod -R go-rwx /var/lib/prokop/home
   ```
   Копируется содержимое (`/.`), а не вложенный каталог `prokop-home`.
4. Секреты шлюза положите в `/etc/prokop/prokop-gateway.env` (`0600 root:root`,
   каталог `/etc/prokop` — `0750 root:root`). systemd читает `EnvironmentFile`
   до сброса привилегий; пользователь `prokop` файл прочитать не может.
   **Проверьте абсолютные пути внутри env:** если `SSL_CERT_FILE` (или другой
   файл) указывает в `/root`, после `ProtectHome=yes` сервис получит
   `Permission denied`. Скопируйте бандл в читаемое место и обновите env:
   ```bash
   install -d -m 0750 -o root -g root /etc/prokop
   install -m 0600 -o root -g root /root/prokop-test.env /etc/prokop/prokop-gateway.env
   mkdir -p /etc/ssl/certs
   install -m 0644 -o root -g root /root/ca-bundle.pem /etc/ssl/certs/prokop-ca-bundle.pem
   sed -i 's|^SSL_CERT_FILE=.*|SSL_CERT_FILE=/etc/ssl/certs/prokop-ca-bundle.pem|' /etc/prokop/prokop-gateway.env
   ```
   Если в env есть другие абсолютные пути в `/root` — перенесите их так же.
   **Приоритет переменных (systemd.exec):** значения из `EnvironmentFile=`
   перекрывают одноимённые `Environment=` из юнита. Проверьте, что старый env
   не задаёт `PROKOP_HOME`/`PROKOP_PROFILE`/`PYTHONDONTWRITEBYTECODE` иначе,
   чем юнит:
   ```bash
   grep -E '^(PROKOP_HOME|PROKOP_PROFILE|PYTHONDONTWRITEBYTECODE)=' /etc/prokop/prokop-gateway.env
   ```
   (пустой вывод — ключей в env нет). При необходимости `PROKOP_HOME`/
   `PROKOP_PROFILE` можно намеренно задать в env-файле — он имеет приоритет —
   либо поправить строки `Environment=` в юните.
5. Права прокси:
   ```bash
   chown root:prokop-proxy /opt/gigachat-proxy /opt/gigachat-proxy/certs /opt/gigachat-proxy/logs
   chmod 0750 /opt/gigachat-proxy /opt/gigachat-proxy/certs /opt/gigachat-proxy/logs
   chown root:prokop-proxy /opt/gigachat-proxy/.env /opt/gigachat-proxy/proxy.py /opt/gigachat-proxy/certs/*.crt
   chmod 0640 /opt/gigachat-proxy/.env /opt/gigachat-proxy/proxy.py /opt/gigachat-proxy/certs/*.crt
   chown -R prokop-proxy:prokop-proxy /opt/gigachat-proxy/logs
   find /opt/gigachat-proxy/logs -type f -exec chmod 0600 {} +
   ```
6. Установите юниты из этого каталога в `/etc/systemd/system/`, выполните
   `systemctl daemon-reload`, `systemctl enable --now gigachat-proxy prokop-gateway`.
   В шаблоне шлюза замените `PROKOP_PROFILE=max-test` и пути `PROKOP_HOME`,
   если профиль или каталоги отличаются (либо задайте их в env-файле — он
   перекрывает `Environment=` юнита).

## Проверка после перезапуска

```bash
systemctl is-active prokop-gateway gigachat-proxy
ps -o user,pid,cmd -C python   # MainPID: prokop и prokop-proxy, не root
runuser -u prokop -- test -r /opt/prokop/src/prokop/__init__.py
runuser -u prokop -- test -x /opt/prokop/.venv/bin/python
runuser -u prokop-proxy -- test -x /opt/prokop/.venv/bin/python
runuser -u prokop -- test ! -r /etc/prokop/prokop-gateway.env
runuser -u prokop -- test ! -w /opt/prokop/src/prokop/__init__.py
runuser -u prokop-proxy -- test ! -w /opt/gigachat-proxy/proxy.py
grep -E '^(PROKOP_HOME|PROKOP_PROFILE|PYTHONDONTWRITEBYTECODE)=' /etc/prokop/prokop-gateway.env || true
ss -lnt | grep 127.0.0.1:8787
```

## Откат

Достаточно вернуть резервные копии юнитов и env, выполнить
`systemctl daemon-reload` и перезапустить сервисы: исходный `/root/prokop-home`
при миграции не изменяется и остаётся резервной копией. **Внимание:** откат
возвращает состояние на момент миграции; сессии, аудит и изменения конфигурации,
накопленные после переключения, будут потеряны, если перед откатом не
остановить сервисы и не скопировать `/var/lib/prokop/home` обратно.

## Ограничения

`ProtectSystem=strict` делает всю ФС, кроме `ReadWritePaths`, только для чтения;
домашний каталог пользователя `prokop` (`/var/lib/prokop`) не доступен на
запись. Шлюз пишет состояние только в `PROKOP_HOME`. Компоненты, использующие
`Path.home()`/`~/.cache`/`~/.local` (например, оркестратор), при включении в
этом режиме потребуют явного переноса путей в `PROKOP_HOME` или расширения
`ReadWritePaths`.
