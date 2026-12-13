"""Оркестратор: кросс-проектное управление opencode (OpenSpec change `orchestrator`).

Слой поверх headless-режима opencode CLI: постановка задачи в очередь, запуск
headless-сессии в нужном проекте, сбор результата, отчётность в трекер.
Версия 0.3.0 — MVP W9; реестр проектов, роутер, семафор и sweeper — 0.3.1.

Подсистемы:

- ``spawn``   — запуск ``opencode run --format json`` в подпроцессе
  (список аргументов, ``CREATE_NO_WINDOW``/``start_new_session``);
- ``collect`` — построчный разбор NDJSON-событий и извлечение итога
  (``sessionId``/``cost``/``tokens``), таймауты по приоритету, retry ``--fork``;
- ``tasks``   — реестр задач ``orchestrator/tasks.json``: атомарная запись под
  ``_FileLock``, статусы ``queued|running|done|blocked|failed``, ``claim``;
- ``worker``  — detached-исполнение одной задачи: NDJSON-лог, ``done``/``blocked``;
- ``reporter`` — отчётность в трекер, режимы ``PROKOP_TRACKER_MODE``:

  * ``off``  — трекер не трогаем;
  * ``file`` — строка в ``tasks.md`` (``[~]``/``[x]``/``[!]``) под блокировкой;
  * ``mcp``  — трекер fin-memory (Accept ``application/json, text/event-stream``,
    ``Mcp-Session-Id``, статусы ``active|waiting|done|blocked``, id из ``OK: #<id>``).

  ``PROKOP_TRACKER_READONLY=1`` запрещает запись (зеркало только для чтения).
"""
