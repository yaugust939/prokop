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
   каталога профиля в место, доступное только `root`.
3. Перенесите состояние профиля из `/root` в `/var/lib/prokop/home`:
   ```bash
   install -d -m 0750 -o prokop -g prokop /var/lib/prokop
   cp -a /root/prokop-home /var/lib/prokop/home
   chown -R prokop:prokop /var/lib/prokop/home
   chmod -R go-rwx /var/lib/prokop/home
   ```
4. Секреты шлюза положите в `/etc/prokop/prokop-gateway.env` (`0600 root:root`,
   каталог `/etc/prokop` — `0750 root:root`). systemd читает `EnvironmentFile`
   до сброса привилегий; пользователь `prokop` файл прочитать не может.
   **Проверьте абсолютные пути внутри env:** если `SSL_CERT_FILE` (или другой
   файл) указывает в `/root`, после `ProtectHome=yes` сервис получит
   `Permission denied`. Скопируйте бандл в читаемое место, например
   `/etc/ssl/certs/prokop-ca-bundle.pem` (`0644 root:root`), и обновите env.
5. Права прокси: каталог, `certs` и `logs` — `0750`, `.env`, `proxy.py` и
   `*.crt` — `0640 root:prokop-proxy`; `logs` и файлы в нём принадлежат
   `prokop-proxy` (`0600`).
6. Уберите групповую/other-запись с кода и venv:
   `chmod -R go-w /opt/prokop/src /opt/prokop/.venv /opt/prokop`.
7. Установите юниты из этого каталога в `/etc/systemd/system/`, выполните
   `systemctl daemon-reload`, `systemctl enable --now gigachat-proxy prokop-gateway`.

## Проверка после перезапуска

```bash
systemctl is-active prokop-gateway gigachat-proxy
ps -o user,pid,cmd -C python   # MainPID: prokop и prokop-proxy, не root
runuser -u prokop -- test ! -r /etc/prokop/prokop-gateway.env
runuser -u prokop -- test ! -w /opt/prokop/src/prokop/__init__.py
runuser -u prokop-proxy -- test ! -w /opt/gigachat-proxy/proxy.py
ss -lnt | grep 127.0.0.1:8787
```

## Откат

Достаточно вернуть резервные копии юнитов и env, выполнить
`systemctl daemon-reload` и перезапустить сервисы: исходный `/root/prokop-home`
при миграции не изменяется и остаётся резервной копией.
