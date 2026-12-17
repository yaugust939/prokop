---
name: mail
description: Почта через IMAP/SMTP (Яндекс.Почта и другие ящики) — аккаунты, папки, список и поиск писем, чтение без отметки «прочитано», вложения в рабочую область, флаги, перемещение и отправка. Opt-in контур mail с allow_write, креды в mail.json или MAIL_CREDS.
metadata:
  prokop:
    origin: template
---

# Почта: инструменты `mail_*` и `prokop mail`

Навык работает с почтовым ящиком по IMAP/SMTP. Контур **выключен по
умолчанию** (`mail.enabled: false`): без явного включения инструменты не
попадают в набор, а вызов даёт понятную ошибку. Пароли и логины живут
только в `mail.json`; в секции `mail` конфигурации секретов нет.

## Когда вызывать

- Пользователь просит «проверить почту», «показать новые письма»,
  «найти письмо от …», «прочитать письмо», «сохранить вложения».
- Нужно поставить/снять флаг, переместить письмо в папку или отправить
  письмо (последние два — только при `allow_write: true`).
- Нужно ответить на письмо: `reply_to_uid` подставит `In-Reply-To` и
  `References`.

## Как вызывать

### Настройка (один раз)

```yaml
mail:
  enabled: true
  credentials_path: null        # null → MAIL_CREDS → <профиль>/secrets/mail.json
  allow_write: false            # true нужно для flag / move / send
  timeout_s: 20.0
  max_list: 20
  max_chars: 20000
  max_search_results: 50
  max_attachments: 10
  max_attachment_bytes: 10485760
  max_message_bytes: 5242880
```

Путь к кредам: `mail.credentials_path` → переменная окружения
`MAIL_CREDS` → `<профиль>/secrets/mail.json` (относительный путь — от
профиля). Формат `mail.json`:

```json
{
  "default": "work",
  "accounts": {
    "work": {
      "login": "user@example.com",
      "password": "***",
      "from_name": "Имя",
      "imap_host": "imap.example.com",
      "imap_port": 993,
      "smtp_host": "smtp.example.com",
      "smtp_port": 465,
      "smtp_starttls": false
    }
  }
}
```

Пароль в примере — заглушка `***`; настоящий пароль хранится только в
файле кредов и никогда не выводится инструментами и логами.

### Инструменты модели (набор `mail`, 9 штук)

| Инструмент | Аргументы | Ответ |
|---|---|---|
| `mail_accounts` | `account?` | `{accounts, default, allow_write, count}` — без сети и без паролей |
| `mail_folders` | `account?` | `{account, folders:[{name, raw, flags, separator}], count}` |
| `mail_list` | `account?, folder?="INBOX", limit? 1..100, unread_only?` | `{account, folder, messages:[...], count}` — новые первыми, без `\Seen` |
| `mail_search` | `account?, folder?, text?, from?, to?, subject?, since?, before?, unread?, flagged?, limit? 1..200` | `{account, folder, criteria, messages, count}` |
| `mail_read` | `uid` (обязателен, цифры), `folder?, max_chars? 500..100000, account?` | `{account, folder, uid, date, from, to, cc, subject, message_id, attachments, text, truncated}` |
| `mail_attachments` | `uid`, `dest` (обязательны), `folder?, account?` | `{account, folder, uid, saved, skipped, count}` |
| `mail_flag` | `uid`, `flag` (`seen\|unseen\|flagged\|unflagged`), `folder?, account?` | `{ok:true, account, folder, uid, flag}` |
| `mail_move` | `uid`, `target`, `folder?, account?` | `{ok:true, account, folder, uid, target}` |
| `mail_send` | `to`, `subject`, `text` (обязательны), `cc?, bcc?, reply_to_uid?, folder?, attachments?[], account?` | `{ok:true, sent:true, account, to, cc, subject, message_id, attachments}` |

Примеры вызова:

```json
{
  "folder": "INBOX",
  "limit": 10,
  "unread_only": true
}
```

```json
{
  "text": "счёт",
  "since": "2026-12-01",
  "limit": 20
}
```

```json
{
  "uid": "12345",
  "folder": "INBOX",
  "max_chars": 4000
}
```

```json
{
  "to": "client@example.com",
  "subject": "Ответ на запрос",
  "text": "Здравствуйте! Во вложении счёт.",
  "reply_to_uid": "12345",
  "attachments": ["reports/invoice.pdf"]
}
```

- Все схемы — объекты JSON; массивы в `type` не используются
  (GigaChat-совместимость).
- Ошибка возвращается как `{"error": "mail_<…>: …"}` — исключений наружу
  нет; текст ошибки очищен от паролей.

### Командная строка — `prokop mail`

```bash
prokop mail accounts [--json]
prokop mail folders  [--account NAME] [--json]
prokop mail list     [--account NAME] [--folder INBOX] [--limit N] [--unread] [--json]
prokop mail search   [--account NAME] [--folder INBOX] [--text Q] [--from A] [--to A] \
                     [--subject S] [--since YYYY-MM-DD] [--before YYYY-MM-DD] \
                     [--unread] [--flagged] [--limit N] [--json]
prokop mail read UID [--account NAME] [--folder INBOX] [--max-chars N] [--json]
prokop mail flag UID {seen|unseen|flagged|unflagged} [--account NAME] [--folder INBOX] [--json]
prokop mail send --to ADDR [--cc ADDR] [--bcc ADDR] --subject S \
                 (--text T | --text-file FILE) [--attach PATH ...] \
                 [--reply-to-uid UID] [--folder INBOX] [--account NAME] [--json]
```

- `--json` печатает машиночитаемый результат; человеческий вывод — по
  строке на письмо/папку.
- `--text-file` и `--attach` работают только с файлами внутри рабочей
  области и с проверкой политики путей.
- Коды выхода: `0` — успех; `1` — выключено, неверные аргументы, битые
  креды, неизвестный аккаунт, read-only отказ, не найдено; `2` — сеть,
  SSL, таймаут, IMAP/SMTP, ошибка входа.

## Безопасность

- `allow_write: false` по умолчанию: `mail_flag`, `mail_move`, `mail_send`
  (и CLI-аналоги) отказывают с «почта: запись выключена
  (mail.allow_write: true)». Включайте осознанно.
- Чтение не ставит `\Seen`: используются `BODY.PEEK[]` и `SELECT`
  readonly — письма остаются непрочитанными.
- Вложения сохраняются только в каталог **внутри рабочей области**
  (`PROKOP_WORKSPACE` или текущий каталог); `..`, NUL и выход за корень
  запрещены, существующие файлы не перезаписываются (добавляется `_2`).
- Отправка принимает вложения только как файлы внутри рабочей области
  (не секретные имена), с лимитами `max_attachments` и
  `max_attachment_bytes`.
- Секреты — только в `mail.json` / `MAIL_CREDS`; в конфиге, логах,
  ошибках и JSON паролей нет (`mask_text` + `make_scrubber`). Не
  пересылайте содержимое `mail.json` в чат.
- **MAX-бот:** при `allow_all: true` и `mail.allow_write: true` любой
  отправитель может слать письма. Оставьте `allow_write: false` либо
  задайте `allowed: ["7165150"]` / `allowed_chats`.
- TLS: IMAP/SMTP используют `ssl.create_default_context()`; отключения
  проверки сертификатов нет.
