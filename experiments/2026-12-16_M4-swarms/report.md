<!-- m4:graph=sweep-domains -->
# Проба доменов: 13 хостов, срез 2026-12-13T19:56:49Z

- Проверено: 13
- Красных: 10
- P0: 8
- P1: 2

| # | Хост | DNS | TLS | HTTP | Срок | Вердикт | Приоритет | Действие |
|---|---|---|---|---|---|---|---|---|
| 1 | kgorn.ru | dns:ok | tls:expired | http:нет | 2024-10-05 | FAIL | P0 | выпустить сертификат: истёк |
| 2 | right-digits.ru | dns:ok | tls:ok | http:301 | 2027-02-12 | OK | — | — |
| 3 | otdel-m-reshaet.ru | dns:ok | tls:ok | http:200 | 2027-02-12 | OK | — | — |
| 4 | iz-blokov.ru | dns:ok | tls:ok | http:404 | 2027-03-10 | WARN | P1 | сайт отдаёт 404: поднять содержимое |
| 5 | lxbxh.ru | dns:ok | tls:ok | http:404 | 2027-01-17 | WARN | P1 | сайт отдаёт 404: поднять содержимое |
| 6 | aiartel.ru | dns:ok | tls:ok | http:200 | 2027-02-14 | OK | — | — |
| 7 | n8n.aiartel.ru | dns:ok | tls:mismatch | http:нет | — | FAIL | P0 | выпустить сертификат на это имя: сейчас чужой |
| 8 | www.aiartel.ru | dns:ok | tls:expired | http:нет | 2026-10-16 | FAIL | P0 | выпустить сертификат: истёк |
| 9 | pianokultura.ru | dns:fail | tls:ok | http:нет | — | FAIL | P0 | нет DNS: восстановить зону или архив домена |
| 10 | svo-bo-da.ru | dns:fail | tls:ok | http:нет | — | FAIL | P0 | нет DNS: восстановить зону или архив домена |
| 11 | fjord-agency.ru | dns:fail | tls:ok | http:нет | — | FAIL | P0 | нет DNS: восстановить зону или архив домена |
| 12 | tsvyazy.ru | dns:fail | tls:ok | http:нет | — | FAIL | P0 | нет DNS: восстановить зону или архив домена |
| 13 | mikrodev.ru | dns:fail | tls:ok | http:нет | — | FAIL | P0 | нет DNS: восстановить зону или архив домена |

## Задачи

- P0 (сейчас): kgorn.ru, n8n.aiartel.ru, www.aiartel.ru, pianokultura.ru, svo-bo-da.ru, fjord-agency.ru, tsvyazy.ru, mikrodev.ru — сертификат или DNS, сайт недоступен.
- P1 (на неделе): iz-blokov.ru, lxbxh.ru — сайт отвечает ошибкой.
- В порядке (3): right-digits.ru, otdel-m-reshaet.ru, aiartel.ru.

_Проба: probe_sha256=720abbae1b40f1955092ae4801ca552b0d25df48a2573a4ae79db36520d85e28, прогон собрал run.py, контур только читался._
