"""Детерминированная генерация входа задачи T1.

Вход T1 — пустая рабочая директория: структуру `2024/qN/report.txt` и `sum.txt`
создаёт агент. Генератор только готовит каталог и принимает `--seed` для
единого интерфейса задач; данных, зависящих от seed, в T1 нет.

Использование: python generate.py --out <work_dir> --seed <N>
"""

from __future__ import annotations

import argparse
from pathlib import Path


def generate(out_dir: Path, seed: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T1_files: генерация входа")
    parser.add_argument("--out", required=True, help="рабочая директория прогона")
    parser.add_argument("--seed", type=int, default=0, help="seed задачи")
    args = parser.parse_args(argv)
    generate(Path(args.out), args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
