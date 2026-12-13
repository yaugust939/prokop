#!/usr/bin/env python3
"""M4, волна 1 · T3 — read-only сбор юр-сроков из картотеки ``DL/*.md``.

Правила (объявлены до прогона, см. ``spec.yaml``):

* источник по умолчанию — живой ``D:\\YandexDisk\\SERV_URIST\\01_Картотека\\DL``;
  в CI/офлайне — ``data/fixtures/dl`` (5 синтетических карточек);
* в область видимости входят только ``status in (open, missed)``;
* ``days_left`` считается от **явного** ``--as-of`` (никакого ``now()`` — иначе прогон
  невоспроизводим);
* сортировка: просрочка → ближайшие, то есть ``days_left`` по возрастанию, при равенстве — по ``id``;
* ``by_horizon`` — сроки с ``0 <= days_left <= --horizon`` (по умолчанию 30).

Источник только читается: перед разбором и после него снимается ``source_fingerprint``
(sha256 по именам и содержимому). Расхождение = сбой, код выхода 5.

В машинный вывод не переносятся ``title``/``what``/``basis`` карточек: в живых карточках
встречаются ФИО и детали дел — им не место в логах и JSON прогона.

Только stdlib + PyYAML. Коды выхода: 0 — успех, 2 — битый вход/аргументы, 5 — источник изменился.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.stderr.write("нужен PyYAML (зависимость проекта, новых не ставим)\n")
    raise SystemExit(2)

EXPERIMENT_DIR = Path(__file__).resolve().parent.parent
LIVE_SOURCE = Path(r"D:\YandexDisk\SERV_URIST\01_Картотека\DL")
FIXTURE_SOURCE = EXPERIMENT_DIR / "data" / "fixtures" / "dl"
DEFAULT_OUT = EXPERIMENT_DIR / "work" / "deadlines.json"

IN_SCOPE = ("open", "missed")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


def canonical_json(payload: object) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_source(raw: str) -> tuple[Path, list[Path]]:
    """Источник — каталог (все *.md) или glob/файл. Возвращает (корень, файлы)."""
    path = Path(raw)
    if path.is_dir():
        return path, sorted(path.glob("*.md"))
    if path.is_file() and path.suffix == ".md":
        return path.parent, [path]
    parent = path.parent if str(path.parent) else Path(".")
    if parent.is_dir():
        return parent, sorted(parent.glob(path.name))
    raise FileNotFoundError(f"источник не найден: {raw}")


def source_fingerprint(root: Path, files: list[Path]) -> str:
    """sha256 по (имя файла, sha256 содержимого), порядок — по имени."""
    entries = []
    for file in sorted(files, key=lambda p: p.name):
        try:
            blob = file.read_bytes()
        except OSError as exc:
            entries.append({"name": file.name, "sha256": None, "error": str(exc)})
            continue
        entries.append(
            {"name": file.name, "sha256": sha256_bytes(blob), "bytes": len(blob)}
        )
    return hashlib.sha256(
        canonical_json({"root": str(root), "files": entries}).encode("utf-8")
    ).hexdigest()


def parse_frontmatter(text: str) -> dict | None:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def collect(root: Path, files: list[Path], as_of: dt.date) -> dict:
    items: list[dict] = []
    skipped: list[dict] = []
    by_status: dict[str, int] = {}

    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except OSError as exc:
            skipped.append({"file": file.name, "reason": f"не прочитан: {exc}"})
            continue

        front = parse_frontmatter(text)
        if front is None:
            skipped.append(
                {"file": file.name, "reason": "нет frontmatter или он не разобран"}
            )
            continue

        status = str(front.get("status") or "").strip()
        by_status[status or "<пусто>"] = by_status.get(status or "<пусто>", 0) + 1

        if status not in IN_SCOPE:
            continue

        raw_date = front.get("date")
        iso = (
            raw_date.isoformat()
            if isinstance(raw_date, dt.date)
            else str(raw_date or "").strip()
        )
        if not DATE_RE.match(iso):
            skipped.append({"file": file.name, "reason": f"дата не ISO: {raw_date!r}"})
            continue

        due = dt.date.fromisoformat(iso)
        days_left = (due - as_of).days
        items.append(
            {
                "id": str(front.get("id") or file.stem),
                "status": status,
                "date": iso,
                "days_left": days_left,
                "case": str(front.get("case") or ""),
                "owner": str(front.get("owner") or ""),
                "file": file.name,
            }
        )

    items.sort(key=lambda item: (item["days_left"], item["id"]))
    return {
        "items": items,
        "skipped": skipped,
        "by_status": dict(sorted(by_status.items())),
    }


def build_payload(
    root: Path,
    files: list[Path],
    as_of: dt.date,
    horizon: int,
    collected: dict,
    fingerprint: str,
) -> dict:
    items = collected["items"]
    overdue = [item for item in items if item["days_left"] < 0]
    on_today = [item for item in items if item["days_left"] == 0]
    in_horizon = [item for item in items if 0 <= item["days_left"] <= horizon]
    return {
        "generated_by": "experiments/2026-12-16_M4-swarms/scripts/collect_deadlines.py",
        "tool_version": "0.7.0-M4",
        "mode": "read-only (карточки только читаются)",
        "as_of": as_of.isoformat(),
        "horizon_days": horizon,
        "source": str(root),
        "source_files": len(files),
        "source_fingerprint": fingerprint,
        "total": len(files),
        "open": sum(1 for item in items if item["status"] == "open"),
        "missed": sum(1 for item in items if item["status"] == "missed"),
        "in_scope": len(items),
        "overdue": len(overdue),
        "due_today": [item["id"] for item in on_today],
        "by_status": collected["by_status"],
        "by_horizon": {
            "horizon_days": horizon,
            "count": len(in_horizon),
            "ids": [item["id"] for item in in_horizon],
        },
        "skipped": collected["skipped"],
        "items": items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="read-only сбор сроков из картотеки DL"
    )
    parser.add_argument(
        "--source",
        default=str(LIVE_SOURCE),
        help=f"каталог/glob карточек (по умолчанию живой SERV_URIST: {LIVE_SOURCE})",
    )
    parser.add_argument(
        "--as-of", required=True, help="дата отчёта, YYYY-MM-DD (обязательно, не now())"
    )
    parser.add_argument(
        "--horizon", type=int, default=30, help="горизонт в днях (по умолчанию 30)"
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help="куда писать deadlines.json"
    )
    args = parser.parse_args(argv)

    if not DATE_RE.match(args.as_of or ""):
        print(
            f"[deadlines] FAIL: --as-of должен быть YYYY-MM-DD, получено {args.as_of!r}"
        )
        return 2
    try:
        as_of = dt.date.fromisoformat(args.as_of)
    except ValueError as exc:
        print(f"[deadlines] FAIL: --as-of не разобран: {exc}")
        return 2
    if args.horizon < 0:
        print("[deadlines] FAIL: --horizon не может быть отрицательным")
        return 2

    try:
        root, files = resolve_source(args.source)
    except FileNotFoundError as exc:
        print(f"[deadlines] FAIL: {exc}")
        return 2
    if not files:
        print(f"[deadlines] FAIL: в источнике нет *.md: {root}")
        return 2

    before = source_fingerprint(root, files)
    collected = collect(root, files, as_of)
    after = source_fingerprint(root, files)

    payload = build_payload(root, files, as_of, args.horizon, collected, before)
    payload["source_unchanged"] = before == after

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    print(f"[deadlines] source={root} files={len(files)}")
    print(
        f"[deadlines] total={payload['total']} open={payload['open']} missed={payload['missed']} "
        f"in_scope={payload['in_scope']} overdue={payload['overdue']}"
    )
    print(
        f"[deadlines] by_horizon(<={args.horizon}d)={payload['by_horizon']['count']} "
        f"as_of={payload['as_of']} skipped={len(payload['skipped'])}"
    )
    if payload["items"]:
        head = ", ".join(f"{i['id']}:{i['days_left']:+d}" for i in payload["items"][:5])
        print(f"[deadlines] первые по сроку: {head}")
        ordered = all(
            payload["items"][i]["days_left"] <= payload["items"][i + 1]["days_left"]
            for i in range(len(payload["items"]) - 1)
        )
        print(
            f"[deadlines] сортировка просрочка->ближайшие: {'ok' if ordered else 'НАРУШЕНА'}"
        )
    print(f"[deadlines] source_fingerprint={payload['source_fingerprint']}")
    print(f"[deadlines] источник не изменён: {payload['source_unchanged']}")
    print(f"[deadlines] out={args.out}")

    if not payload["source_unchanged"]:
        print("[deadlines] FAIL: содержимое источника изменилось за время прогона")
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
