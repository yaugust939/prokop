"""Генератор входных данных задачи T5_live.

У T5_live нет входных данных: рабочая директория пустая, агент создаёт
`answer.txt` сам. Генератор детерминирован по seed (результат от seed не
зависит). Живой вариант в обычный прогон не входит.

Запуск: python generate.py --out <work_dir> --seed <N>
"""

from __future__ import annotations

import argparse
from pathlib import Path


def generate(out_dir: Path, seed: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T5_live: генерация входа")
    parser.add_argument("--out", required=True, help="рабочая директория прогона")
    parser.add_argument("--seed", type=int, default=0, help="seed генератора")
    args = parser.parse_args(argv)
    generate(Path(args.out), args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
