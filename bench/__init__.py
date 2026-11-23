"""Бенчмарк-каркас prokop-bench-v2.

Набор задач, раннер прогонов и отчёты живут вне ядра `prokop`:
ядро не импортирует `bench`, `bench` обращается к агентам через адаптеры
(см. `openspec/changes/prokop-bench-v2/design.md`, D1).
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
