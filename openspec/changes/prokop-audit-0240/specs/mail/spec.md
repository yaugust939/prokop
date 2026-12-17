# mail (delta)

Волна 0.24.0 закрывает P1 аудита: перенос письма не должен затрагивать чужие
письма с флагом `\Deleted`.

## ADDED Requirements

### Requirement: Безопасный перенос письма (MOVE/UIDPLUS)

`MailImap.move` SHALL переносить только указанный UID и не вызывать папочный `EXPUNGE`. При поддержке сервером `MOVE` (RFC 6851) метод MUST выполнять `UID MOVE <uid> <папка>` без `COPY`/`STORE`/`EXPUNGE`. Иначе при поддержке `UIDPLUS` (RFC 4315) MUST выполняться `UID COPY` → `UID STORE <uid> +FLAGS (\Deleted)` → `UID EXPUNGE <uid>` строго для этого UID. Если сервер не поддерживает ни `MOVE`, ни `UIDPLUS` (или capabilities недоступны), метод MUST поднимать ошибку до `SELECT` без каких-либо мутаций. При частичном отказе (`COPY` успешен, `STORE`/`UID EXPUNGE`/`MOVE` нет) метод MUST поднимать `MailRuntimeError` без fallback на папочный `EXPUNGE`. Ответ `NO`, похожий на отсутствие целевой папки, даёт `MailUsageError`; прочие `NO` (занятость/неизвестная ошибка) — `MailRuntimeError`.

#### Scenario: Сервер поддерживает MOVE
- **WHEN** capability соединения содержит `MOVE` и выполняется `move("INBOX", "5", "Archive")`
- **THEN** отправляется только `UID MOVE 5 "Archive"`, `COPY`/`STORE`/папочный `EXPUNGE` не вызываются

#### Scenario: Сервер поддерживает UIDPLUS
- **WHEN** `MOVE` отсутствует, а `UIDPLUS` есть
- **THEN** выполняются `UID COPY`, `UID STORE +FLAGS (\Deleted)`, затем `UID EXPUNGE 5`; папочный `EXPUNGE` не вызывается и соседние `\Deleted`-письма не затрагиваются

#### Scenario: Безопасных возможностей нет
- **WHEN** сервер не поддерживает ни `MOVE`, ни `UIDPLUS`
- **THEN** `move` поднимает `MailUsageError` до `SELECT`, не выполняя ни одной мутации

#### Scenario: Частичный отказ и классификация NO
- **WHEN** `COPY` успешен, а `STORE`/`UID EXPUNGE` вернул ошибку, либо `MOVE` вернул `NO`
- **THEN** поднимается `MailRuntimeError` (или `MailUsageError` только при явном отсутствии папки), папочный `EXPUNGE` не вызывается
