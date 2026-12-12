"""Инвариант ядра: никаких связей с пакетом доступа.

Сканируется исходник ``src/prokop``: имя пакета доступа и старые модули
квот/промо не должны упоминаться даже в комментариях — иначе вынесенный
домен вернётся в ядро незаметно. Проверка дешёвая и постоянная.
"""

from pathlib import Path

#: Корень ядра (тест лежит в ``src/tests``).
CORE = Path(__file__).resolve().parents[1] / "prokop"

#: Что не должно встречаться в ядре ни в каком виде.
FORBIDDEN = ("prokop_access", "prokop.quota", "prokop.promo")


def test_core_does_not_reference_access_package():
    offenders: list[str] = []
    for path in sorted(CORE.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN:
            if token in text:
                offenders.append(f"{path.relative_to(CORE)} -> {token}")

    assert offenders == [], "ядро ссылается на пакет доступа: " + ", ".join(offenders)
