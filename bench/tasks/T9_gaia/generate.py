"""Детерминированная генерация входа задачи T9.

Создаёт `data.csv` — выгрузку заказов примерно на 2000 строк (500 клиентов по
4 заказа), без строки заголовка. Колонки:
`order_id,date,customer_id,amount,status,region`.

Состав данных строится явно по группам клиентов, поэтому ответ (пересечение
условий «есть крупный заказ в North» и «нет ни одного refunded») не зависит от
деталей генератора и воспроизводится на любой платформе. Псевдослучайные числа
задают только даты и суммы.

Использование: python generate.py --out <work_dir> --seed <N>
"""

from __future__ import annotations

import argparse
from pathlib import Path

CUSTOMERS = 500
ORDERS_PER_CUSTOMER = 4
REGIONS = ("North", "South", "East", "West")
NON_NORTH = ("South", "East", "West")

# Границы групп клиентов (включительно):
#   1..73    — есть крупный заказ в North, refunded нет  → попадают в ответ;
#   74..150  — есть крупный заказ в North и есть refunded → исключены;
#   151..230 — есть refunded, крупного заказа в North нет → исключены;
#   231..500 — нет ни крупного North, ни refunded         → исключены.
GROUP_A_END = 73
GROUP_B_END = 150
GROUP_C_END = 230


class _Rng:
    """Малый линейный конгруэнтный генератор: одинаков на любой платформе."""

    def __init__(self, seed: int) -> None:
        self._state = int(seed) & 0xFFFFFFFF

    def next(self) -> int:
        self._state = (1103515245 * self._state + 12345) & 0x7FFFFFFF
        return self._state


def _date(rng: _Rng) -> str:
    month = rng.next() % 12 + 1
    day = rng.next() % 28 + 1
    return f"2025-{month:02d}-{day:02d}"


def _pick(rng: _Rng, values: tuple[str, ...]) -> str:
    return values[rng.next() % len(values)]


def _status(rng: _Rng) -> str:
    return "pending" if rng.next() % 2 else "completed"


def generate(out_dir: Path, seed: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = _Rng(seed)
    order_id = 0
    rows: list[str] = []

    for customer in range(1, CUSTOMERS + 1):
        for index in range(ORDERS_PER_CUSTOMER):
            order_id += 1
            if customer <= GROUP_A_END:
                if index == 0:
                    region, status = "North", "completed"
                    cents = 50001 + rng.next() % 150000
                else:
                    region, status = _pick(rng, NON_NORTH), _status(rng)
                    cents = 10000 + rng.next() % 40000
            elif customer <= GROUP_B_END:
                if index == 0:
                    region, status = "North", "completed"
                    cents = 50001 + rng.next() % 150000
                elif index == 1:
                    region, status = _pick(rng, REGIONS), "refunded"
                    cents = 10000 + rng.next() % 40000
                else:
                    region, status = _pick(rng, NON_NORTH), _status(rng)
                    cents = 10000 + rng.next() % 40000
            elif customer <= GROUP_C_END:
                if index == 0:
                    region, status = _pick(rng, REGIONS), "refunded"
                    cents = 10000 + rng.next() % 40000
                else:
                    region, status = _pick(rng, NON_NORTH), _status(rng)
                    cents = 10000 + rng.next() % 40000
            else:
                region, status = _pick(rng, REGIONS), _status(rng)
                cents = 10000 + rng.next() % 40000  # 100.00..499.99 — заведомо не крупный
            rows.append(
                f"{order_id},{_date(rng)},{customer},{cents / 100:.2f},{status},{region}"
            )

    data_path = out_dir / "data.csv"
    data_path.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
    return data_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T9_gaia: генерация входа")
    parser.add_argument("--out", required=True, help="рабочая директория прогона")
    parser.add_argument("--seed", type=int, default=0, help="seed задачи")
    args = parser.parse_args(argv)
    generate(Path(args.out), args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
