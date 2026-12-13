#!/usr/bin/env python3
"""M4, волна 1 · T4 — отпечаток внешних источников (read-only).

Зачем: прогон M4 читает чужие контуры (``SERV_URIST``, ``SERV_WEB``). Нужно машинно
доказать, что мы ничего там не изменили: снимок до и после, сравнение — ``changed=0``.

Что делает:

* берёт список корней/глобов (по умолчанию — картотека сроков и реестры доменов);
* для каждого файла считает ``sha256`` содержимого, размер и ``mtime``;
* ``--snapshot FILE`` пишет снимок: записи + сводный ``digest``;
* ``--compare FILE`` сравнивает **текущее состояние** с ранее снятым снимком и печатает
  ``changed / added / removed``; расхождение → код выхода 2.

Секретов и содержимого в снимок не попадает — только пути, размеры, время и хеши.

Только stdlib. Коды выхода: 0 — снимок снят / расхождений нет, 2 — расхождения, 3 — битый снимок.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

EXPERIMENT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_GLOBS = (
    r"D:\YandexDisk\SERV_URIST\01_Картотека\DL\*.md",
    r"D:\YandexDisk\SERV_WEB\00_Реестры\*.md",
)


def canonical_json(payload: object) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def expand(glob: str) -> list[Path]:
    """Раскрывает glob в файлы. Хвост пути (``*.md``) отделяем от каталога — он может не быть ASCII."""
    path = Path(glob)
    parent, pattern = path.parent, path.name
    if not parent.is_dir():
        return []
    return sorted(
        (p for p in parent.glob(pattern) if p.is_file()), key=lambda p: str(p).lower()
    )


def file_fact(path: Path) -> dict:
    stat = path.stat()
    blob = path.read_bytes()
    return {
        "sha256": hashlib.sha256(blob).hexdigest(),
        "bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def take_snapshot(globs: Iterable[str]) -> dict:
    entries: dict[str, dict] = {}
    roots: dict[str, int] = {}
    for glob in globs:
        files = expand(glob)
        roots[glob] = len(files)
        for file in files:
            key = str(file)
            entries[key] = {"glob": glob, **file_fact(file)}
    digest = hashlib.sha256(canonical_json(entries).encode("utf-8")).hexdigest()
    return {
        "generated_by": "experiments/2026-12-16_M4-swarms/scripts/fingerprint.py",
        "tool_version": "0.7.0-M4",
        "mode": "read-only (файлы только читаются)",
        "as_of": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "globs": list(globs),
        "counts": roots,
        "count": len(entries),
        "digest": digest,
        "entries": entries,
    }


def compare(before: dict, after: dict) -> dict:
    old = before.get("entries") or {}
    new = after.get("entries") or {}
    changed = sorted(
        key
        for key in old.keys() & new.keys()
        if old[key].get("sha256") != new[key].get("sha256")
    )
    added = sorted(new.keys() - old.keys())
    removed = sorted(old.keys() - new.keys())
    return {
        "changed": changed,
        "added": added,
        "removed": removed,
        "changed_n": len(changed),
        "added_n": len(added),
        "removed_n": len(removed),
        "before_digest": before.get("digest"),
        "after_digest": after.get("digest"),
        "identical": not (changed or added or removed),
    }


def load_snapshot(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise TypeError("снимок не содержит entries (ожидался объект с полем entries)")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="sha256-отпечаток внешних источников (read-only)"
    )
    parser.add_argument(
        "--glob",
        action="append",
        dest="globs",
        metavar="GLOB",
        help="корень/глоб файлов; можно повторять (по умолчанию DL картотеки + реестры SERV_WEB)",
    )
    parser.add_argument("--snapshot", type=Path, help="записать текущий снимок в файл")
    parser.add_argument(
        "--compare", type=Path, help="сравнить текущее состояние со снимком"
    )
    parser.add_argument(
        "--list", action="store_true", help="показать файлы снимка (без содержимого)"
    )
    args = parser.parse_args(argv)

    globs = tuple(args.globs) if args.globs else DEFAULT_GLOBS
    if not args.snapshot and not args.compare and not args.list:
        print("[fp] FAIL: нужен --snapshot, --compare или --list")
        return 2

    current = take_snapshot(globs)
    if current["count"] == 0:
        print("[fp] FAIL: ни одного файла по глобам — проверь пути")
        for glob, count in current["counts"].items():
            print(f"  - {glob}: {count}")
        return 3

    if args.snapshot:
        args.snapshot.parent.mkdir(parents=True, exist_ok=True)
        args.snapshot.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(
            f"[fp] снимок: {args.snapshot} файлов={current['count']} digest={current['digest']}"
        )

    if args.compare:
        try:
            before = load_snapshot(args.compare)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            print(f"[fp] FAIL: снимок не прочитан ({args.compare}): {exc}")
            return 3
        result = compare(before, current)
        print(
            f"[fp] сравнение с {args.compare}: changed={result['changed_n']} "
            f"added={result['added_n']} removed={result['removed_n']} "
            f"files={current['count']}"
        )
        for key in result["changed"]:
            print(f"[fp]   изменён: {key}")
        for key in result["added"]:
            print(f"[fp]   новый:   {key}")
        for key in result["removed"]:
            print(f"[fp]   пропал:  {key}")
        print(f"[fp] digest before={result['before_digest']}")
        print(f"[fp] digest after ={result['after_digest']}")
        print(
            f"[fp] changed={result['changed_n']}"
            + (" — источники не тронуты" if result["identical"] else "")
        )
        if not result["identical"]:
            return 2

    if args.list:
        for key, fact in sorted(current["entries"].items()):
            print(f"{fact.get('sha256')}  {fact.get('bytes'):>8}  {key}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
