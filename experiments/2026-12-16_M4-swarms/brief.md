# Бриф · M4 «свормы», волна 1 (0.7.0)

**Цель (один результат):** три внешних источника снимаются машинно и воспроизводимо —
13 хостов (DNS/TLS/HTTP), юр-сроки из картотеки `DL`, отпечаток «до/после» — при этом
ни один чужой файл не изменён. Критерий: все `checks` из `spec.yaml` вернули exit 0,
`red_hosts >= 5`, `fingerprint changed=0`, `pytest >= 1558 passed`.

**Контекст.** Репозиторий `D:\HARNESS\prokop`, ветка `feat/m4-swarms` от `main` (`f920fa4`,
версия 0.6.0). Каталог эксперимента: `experiments/2026-12-16_M4-swarms/`.
Внешние источники — только чтение:

- `D:\YandexDisk\SERV_WEB\00_Реестры\Домены.md` — 11 строк реестра доменов;
- `D:\YandexDisk\SERV_URIST\01_Картотека\DL\*.md` — 148 карточек сроков.

**Что в волне 1**

| Задача | Артефакт | Тип | Что проверяет приёмка |
|---|---|---|---|
| T1 | `data/domains.yaml`, `data/fixtures/dl/DL-2099-000{1..5}.md`, `spec.yaml`, `brief.md` | S | 13 хостов, слаги уникальны, строки реестра 11/11, sha256 входа = `spec.input.sha256` |
| T2 | `scripts/probe_domains.py` | M | `--check` без сети; проба: 13 записей, `tls_error` expired/mismatch, DNS-провалы, 404; wall ≤ 60 c |
| T3 | `scripts/collect_deadlines.py` | M | `status in (open, missed)`, `days_left` от явного `--as-of`, сортировка, источник не изменён |
| T4 | `scripts/fingerprint.py` | S | `--snapshot` / `--compare` → `changed=0` |

**Границы**

- не писать вне `work/` и `data/` эксперимента; `SERV_*`/`PRO_*`/`OBS_*`/`DB_*` — только чтение;
- `src/prokop/**`, `bench/**` — не трогать; версия 0.7.0 — T10, здесь не бампается;
- сетевая проба — read-only (DNS/TLS/GET), без авторизации и без изменения удалённых данных;
- секреты и ПДн не читать и не выводить: из карточек сроков в машинный вывод не идут
  `title`/`what`/`basis` (там бывают ФИО и детали дел);
- новые зависимости не ставить: только stdlib + PyYAML (уже зависимость проекта).

**Как проверяем** (полный список — `checks` в `spec.yaml`):

```powershell
cd D:\HARNESS\prokop
python experiments\2026-12-16_M4-swarms\scripts\probe_domains.py --check --data experiments\2026-12-16_M4-swarms\data\domains.yaml
python experiments\2026-12-16_M4-swarms\scripts\fingerprint.py --snapshot experiments\2026-12-16_M4-swarms\work\fp_before.json
python experiments\2026-12-16_M4-swarms\scripts\probe_domains.py --data experiments\2026-12-16_M4-swarms\data\domains.yaml --out experiments\2026-12-16_M4-swarms\work\probe.json
python experiments\2026-12-16_M4-swarms\scripts\collect_deadlines.py --source D:\YandexDisk\SERV_URIST\01_Картотека\DL --as-of 2026-12-13 --out experiments\2026-12-16_M4-swarms\work\deadlines.json
python experiments\2026-12-16_M4-swarms\scripts\fingerprint.py --snapshot experiments\2026-12-16_M4-swarms\work\fp_after.json --compare experiments\2026-12-16_M4-swarms\work\fp_before.json
cd src; python -m pytest tests -q
```

Офлайн-контур без живого `SERV_URIST` (CI): `collect_deadlines.py --source data\fixtures\dl --as-of 2026-12-13`.
Фикстура из 5 синтетических карточек даёт `total=5, in_scope=3, overdue=2, by_horizon=1` — этого достаточно,
чтобы поймать регресс в правилах отбора и сортировке.

**Формат ответа:** `handoff.md` по пяти блокам (цель / сделано / чем проверено / риски / приёмка) +
фактический вывод команд. Красные хосты — данные для `вебмастера`, а не провал волны: провал только если
проба скрывает красное или пишет в чужой контур.
