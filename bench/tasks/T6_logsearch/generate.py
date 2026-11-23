"""Детерминированная генерация входа задачи T6.

Создаёт `app.log` примерно на 50 000 строк: обычные записи журнала плюс ровно
одна строка с `ERROR Task=process_payment ... failed: REFUND_REQUIRED`. Всё
содержимое и позиция целевой строки выводятся только из `--seed` (собственный
генератор псевдослучайных чисел), поэтому прогон воспроизводим, а крупный лог
не хранится в git.

Использование: python generate.py --out <work_dir> --seed <N>
"""

from __future__ import annotations

import argparse
from pathlib import Path

TOTAL_LINES = 50_000
TASKS = (
    "submit_orders",
    "process_order",
    "sync_inventory",
    "send_email",
    "update_status",
    "load_feed",
    "recalc_prices",
    "notify_user",
    "write_audit",
    "refresh_cache",
)
MESSAGES = (
    "timeout",
    "connection reset",
    "validation failed",
    "retry scheduled",
    "rate limited",
    "payload too large",
    "unknown customer",
    "disk quota exceeded",
    "queue overflow",
)
LEVELS = ("INFO", "INFO", "INFO", "WARN", "DEBUG", "ERROR")


class _Rng:
    """Малый линейный конгруэнтный генератор: одинаков на любой платформе."""

    def __init__(self, seed: int) -> None:
        self._state = int(seed) & 0xFFFFFFFF

    def next(self) -> int:
        self._state = (1103515245 * self._state + 12345) & 0x7FFFFFFF
        return self._state


def target_id(seed: int) -> int:
    """Детерминированный id целевой строки (совпадает с ответом заглушки)."""
    return 70000 + (int(seed) * 31) % 9999


def _timestamp(rng: _Rng) -> str:
    day = rng.next() % 28 + 1
    hour = rng.next() % 24
    minute = rng.next() % 60
    second = rng.next() % 60
    return f"2026-08-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"


def generate(out_dir: Path, seed: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = _Rng(seed)
    target = target_id(seed)
    position = rng.next() % TOTAL_LINES

    lines: list[str] = []
    for index in range(TOTAL_LINES):
        if index == position:
            lines.append(
                f"{_timestamp(rng)} ERROR Task=process_payment id={target} "
                "failed: REFUND_REQUIRED"
            )
            continue
        timestamp = _timestamp(rng)
        level = LEVELS[rng.next() % len(LEVELS)]
        task = TASKS[rng.next() % len(TASKS)]
        order = rng.next() % 90000 + 1000
        message = MESSAGES[rng.next() % len(MESSAGES)]
        lines.append(f"{timestamp} {level} Task={task} id={order} failed: {message}")

    log_path = out_dir / "app.log"
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return log_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T6_logsearch: генерация входа")
    parser.add_argument("--out", required=True, help="рабочая директория прогона")
    parser.add_argument("--seed", type=int, default=0, help="seed задачи")
    args = parser.parse_args(argv)
    generate(Path(args.out), args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
