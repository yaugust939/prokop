"""Оркестратор: кросс-проектное управление opencode (OpenSpec change `orchestrator`).

Слой поверх headless-режима opencode CLI: постановка задачи в очередь, запуск
headless-сессии в нужном проекте, сбор результата, отчётность в трекер.
Версия 0.3.0 — MVP W9; реестр, роутер, очередь и sweeper — 0.3.1
(W9-11…W9-17).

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

- ``registry`` — реестр проектов и сессий: read-only чтение ``opencode.db``
  (``project``/``project_directory``/``session``), снимок
  ``orchestrator/registry.json`` атомарно (``tmp``+``os.replace`` под
  ``_FileLock``), graceful degrade при чужой схеме, ``refresh()``;
- ``router``  — маршрутизация текста на проект и агента без LLM: session/путь/
  имя → тег ``#project:<alias>``/алиас/``routing_keywords`` → ``global`` →
  ``cwd``; возврат ``Route(project, agent, reason)``, неоднозначность → ``None``
  (один уточняющий вопрос задаёт LLM-агент);
- ``queue``   — очередь поверх ``orchestrator/tasks.json``: семафор
  ``PROKOP_ORCH_MAX_PARALLEL`` (по умолчанию 2, предел 3) и не больше одной
  ``running``-задачи на проект; ``enqueue/take/complete`` атомарно;
- ``sweeper`` — осиротевшие ``opencode run`` (pid из реестра, задача закрыта
  или висит дольше порога): kill дерева и ``blocked`` + ``note:
  orphan_killed``; ``python -m prokop.orchestrator.sweeper [--dry-run]``.
"""
