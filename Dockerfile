# Чистая установка prokop из текущего рабочего дерева.
# Стадия test ставит пакет с dev/docs-зависимостями и прогоняет тесты как
# проверку установки; финальная стадия runtime — только базовый пакет.

# --- стадия test -----------------------------------------------------------
FROM python:3.13-slim AS test

WORKDIR /opt/prokop

# Только исходники пакета. Лишнее отсекает .dockerignore
# (reference/, .git/, .github/, src/.env, кэши).
COPY src ./src

# Установка с зависимостями тестов и экспорта документов (reportlab, python-docx)
RUN pip install --no-cache-dir -e "src[dev,docs]" \
    && pip install --no-cache-dir pytest

# Проверка установки: полный прогон тестов
RUN python -m pytest src/tests -q

# --- стадия runtime --------------------------------------------------------
FROM python:3.13-slim AS runtime

WORKDIR /opt/prokop

COPY src ./src

# Базовый пакет без editable, dev/docs-зависимостей и тестов
RUN pip install --no-cache-dir ./src

# Зависимость от стадии test: `docker build .` прогоняет тесты
COPY --from=test /opt/prokop/src/tests /tmp/prokop-tests
RUN rm -rf /tmp/prokop-tests

# По умолчанию — сообщить установленную версию
CMD ["python", "-c", "import prokop; print('prokop', prokop.__version__)"]
