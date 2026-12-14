"""Цена модели и расчёт стоимости вызова (без валюты в ядре).

Единицы цены задаёт профиль: ``input_per_1k`` и ``output_per_1k`` — число
за 1000 токенов в любой валюте/единице, которую трактует потребитель
(ядро валюту не зашивает). Формула совпадает с ``PriceTable`` обвязки и
``AgentTurn._response_cost``: ``tokens_in * input_per_1k / 1000 +
tokens_out * output_per_1k / 1000``. Отсутствие пары цен — ``None``
(неизвестно), а не ``0``: ноль означал бы «бесплатно».
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Price:
    """Тариф модели: число за 1000 входных и 1000 выходных токенов."""

    input_per_1k: float
    output_per_1k: float

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        """Стоимость вызова по фактическим токенам (отрицательные — 0)."""
        return (
            max(0, int(tokens_in)) * float(self.input_per_1k) / 1000.0
            + max(0, int(tokens_out)) * float(self.output_per_1k) / 1000.0
        )


def price_of(spec: Any) -> Optional[Price]:
    """Цена из описания модели (``ModelSpecConfig``/словарь); ``None`` — нет пары.

    Принимает объект с атрибутами ``input_per_1k``/``output_per_1k`` или
    словарь с теми же ключами. Если хотя бы одно значение отсутствует
    (``None``), цена считается неизвестной — ``None``.
    """
    if spec is None:
        return None
    if isinstance(spec, Price):
        return spec
    if isinstance(spec, Mapping):
        input_val = spec.get("input_per_1k")
        output_val = spec.get("output_per_1k")
    else:
        input_val = getattr(spec, "input_per_1k", None)
        output_val = getattr(spec, "output_per_1k", None)
    if input_val is None or output_val is None:
        return None
    return Price(float(input_val), float(output_val))
