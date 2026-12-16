"""Интерактивный терминальный интерфейс на `prompt_toolkit`.

Тонкий слой поверх ядра: цикл ввода, потоковый вывод ответа и запись хода в
хранилище сессий. Логика состояния и разбор команд — в
:mod:`prokop.tui.state`; здесь только рендеринг и ввод-вывод.

`prompt_toolkit` — опциональная зависимость (extra ``tui``): импорт ленивый,
при отсутствии пакета команда сообщает, как его установить, и предлагает
линейный режим.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from typing import Any, Optional, TextIO

from prokop.cli.commands import (
    EXIT_USAGE,
    CliError,
    Context,
    _cli_hooks,
    _memory_sessions,
    build_session_runtime,
    prepare_trace_writer,
    resolve_credentials,
    run_turn_once,
)
from prokop.hooks.events import SessionEndEvent
from prokop.loop.streaming import StreamCallbacks
from prokop.store.sessions import SessionStore
from prokop.subagents.pump import deliver_pending
from prokop.tui.state import (
    ACTION_HANDLED,
    ACTION_PROMPT,
    ACTION_QUIT,
    TuiState,
    handle_command,
)

#: Подсказка по установке опциональной зависимости.
INSTALL_HINT = "pip install prokop[tui]"

#: Сколько последних сессий показывать по `/sessions`.
SESSIONS_LIMIT = 20


def prompt_toolkit_available() -> bool:
    """Установлен ли `prompt_toolkit` (без исключений наружу)."""
    try:
        import prompt_toolkit  # noqa: F401
    except Exception:  # noqa: BLE001 — отсутствие пакета не ошибка импорта
        return False
    return True


def _is_tty(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    if isatty is None:
        return False
    try:
        return bool(isatty())
    except (ValueError, OSError):
        return False


def _print(ctx: Context, text: str) -> None:
    print(text, file=ctx.stdout, flush=True)


def _session_rows(store: SessionStore) -> list[dict[str, Any]]:
    try:
        return store.list_sessions()[:SESSIONS_LIMIT]
    except Exception:  # noqa: BLE001 — список сессий не критичен для цикла
        return []


def _ensure_session(store: SessionStore, state: TuiState) -> None:
    """Создать сессию, если её ещё нет (старт или после `/new`)."""
    if state.session_id:
        return
    state.session_id = store.create_session(
        source="tui",
        model=state.model,
        model_config={"provider": state.provider},
    )


def _resolve_hooks(ctx: Context, hooks: Any = None, lifecycle_hooks: Any = None) -> Any:
    """Выбрать диспетчер hooks: явный аргумент или источник на контексте."""
    candidate = hooks if hooks is not None else lifecycle_hooks
    if candidate is None:
        candidate = getattr(ctx, "lifecycle_hooks", None)
    if candidate is None:
        maybe = getattr(ctx, "hooks", None)
        if maybe is not None and callable(getattr(maybe, "emit", None)):
            candidate = maybe
    return candidate


async def _emit_lifecycle(hooks: Any, event: Any) -> None:
    """Отправить событие жизненного цикла; ошибка hooks не влияет на TUI."""
    if hooks is None:
        return
    try:
        emit = getattr(hooks, "emit", None)
        if not callable(emit):
            return
        result = emit(event)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:  # noqa: BLE001 — hooks не роняют TUI
        print(f"hooks: событие не доставлено: {exc}", file=sys.stderr)


def run_tui(
    ctx: Context,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    hooks: Any = None,
    lifecycle_hooks: Any = None,
) -> None:
    """Запустить интерактивный интерфейс.

    Бросает :class:`CliError`, если недоступна зависимость, нет терминала или
    не разрешаются провайдер и ключ модели.
    """
    # Порядок проверок: сначала терминал, потом зависимость. Без терминала
    # TUI невозможен независимо от того, установлен ли prompt_toolkit, и
    # подсказка про extra в этом случае вводила бы в заблуждение.
    if not _is_tty(ctx.stdin):
        raise CliError(
            "TUI требует интерактивный терминал. "
            "Для потокового ввода используйте `prokop chat`.",
            EXIT_USAGE,
        )
    if not prompt_toolkit_available():
        raise CliError(
            "TUI недоступен: не установлен prompt_toolkit. "
            f"Установите extra: {INSTALL_HINT}. "
            "Либо используйте линейный режим: prokop chat",
            EXIT_USAGE,
        )

    profile, api_key, model_name = resolve_credentials(
        ctx, provider=provider, model=model
    )
    _loop(
        ctx,
        profile,
        api_key,
        model_name,
        hooks=hooks,
        lifecycle_hooks=lifecycle_hooks,
    )


def _prompt_toolkit_reader():
    """Читатель строк на `prompt_toolkit` (импорт ленивый)."""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import InMemoryHistory

    session = PromptSession(history=InMemoryHistory())

    def read_line(state: TuiState) -> str:
        return session.prompt("prokop> ", bottom_toolbar=lambda: state.status_line())

    return read_line


def _loop(
    ctx: Context,
    profile: Any,
    api_key: str,
    model_name: str,
    *,
    read_line: Any = None,
    hooks: Any = None,
    lifecycle_hooks: Any = None,
) -> None:
    """Цикл интерфейса: один событийный цикл на всю сессию.

    Обёртка для совместимости: запускает :func:`_loop_async` через
    ``asyncio.run`` один раз. ``read_line`` принимает состояние и возвращает
    строку; конец ввода — исключение ``EOFError``. Параметр нужен тестам: цикл
    проверяется без терминала и без `prompt_toolkit`.
    """
    asyncio.run(
        _loop_async(
            ctx,
            profile,
            api_key,
            model_name,
            read_line=read_line,
            hooks=hooks,
            lifecycle_hooks=lifecycle_hooks,
        )
    )


async def _loop_async(
    ctx: Context,
    profile: Any,
    api_key: str,
    model_name: str,
    *,
    read_line: Any = None,
    hooks: Any = None,
    lifecycle_hooks: Any = None,
) -> None:
    """Тело TUI-цикла: ввод в рабочем потоке, ход и доставка — в одном цикле.

    Движок, дерево и очередь делегирования создаются один раз на сессию и не
    пересоздаются на ход; готовые сводки субагентов доставляются отдельными
    ходами после ответа.
    """
    reader = read_line if read_line is not None else _prompt_toolkit_reader()
    config = ctx.config_loader(ctx.home)
    sessions_enabled = bool(_memory_sessions(config).enabled)
    hook_sink = _resolve_hooks(ctx, hooks, lifecycle_hooks)
    own_hooks: Any = None
    own_hooks_cfg: Any = None
    if hook_sink is None:
        own_hooks, own_hooks_cfg = _cli_hooks(config)
        hook_sink = own_hooks

    registry = ctx.registry_factory()
    registry.discover()
    provider_names = registry.names()

    store = ctx.session_store_factory(ctx.home)
    state = TuiState(provider=profile.name, model=model_name)

    current_profile = profile
    current_key = api_key
    current_model = model_name

    trace_writer: Optional[Any] = None
    trace_session_id: Optional[str] = None

    def _ensure_trace(session_id: Optional[str]) -> Optional[Any]:
        nonlocal trace_writer, trace_session_id
        if not session_id:
            return trace_writer
        if trace_writer is not None and trace_session_id == session_id:
            return trace_writer
        if trace_writer is not None:
            try:
                trace_writer.close()
            except Exception:  # noqa: BLE001
                pass
            trace_writer = None
        writer, _, _ = prepare_trace_writer(ctx, config, session_id=session_id)
        trace_writer = writer
        trace_session_id = session_id if writer is not None else None
        return trace_writer

    def _close_trace() -> None:
        nonlocal trace_writer, trace_session_id
        if trace_writer is not None:
            try:
                trace_writer.close()
            except Exception:  # noqa: BLE001
                pass
        trace_writer = None
        trace_session_id = None

    runtime = build_session_runtime(
        ctx,
        config,
        current_profile,
        current_key,
        current_model,
        hooks=hook_sink,
    )

    try:
        while True:
            try:
                line = await asyncio.to_thread(reader, state)
            except (EOFError, KeyboardInterrupt):
                break

            previous_session = state.session_id
            previous_turns = state.turns
            outcome = handle_command(
                line,
                state,
                providers=provider_names,
                sessions=_session_rows(store),
            )

            if outcome.action == ACTION_QUIT:
                break

            if outcome.action == ACTION_HANDLED:
                if previous_session is not None and state.session_id is None:
                    _close_trace()
                    await _emit_lifecycle(
                        hook_sink,
                        SessionEndEvent(
                            session_id=previous_session,
                            reason="new",
                            turns=previous_turns,
                            source="tui",
                        ),
                    )
                if outcome.text:
                    _print(ctx, outcome.text)
                if state.provider != current_profile.name or state.model != current_model:
                    try:
                        current_profile, current_key, current_model = resolve_credentials(
                            ctx, provider=state.provider, model=state.model
                        )
                        if runtime is not None:
                            runtime.update_credentials(
                                profile=current_profile,
                                api_key=current_key,
                                parent_model=current_model,
                            )
                    except CliError as exc:
                        _print(ctx, f"ошибка: {exc}")
                        state.provider = current_profile.name
                        state.model = current_model
                continue

            if outcome.action != ACTION_PROMPT:
                continue

            _ensure_session(store, state)
            if state.session_id and not sessions_enabled:
                # При включённом журнале единственный писатель сообщений — TurnJournal.
                store.add_message(state.session_id, "user", outcome.text)
            writer = _ensure_trace(state.session_id)

            streamed: list[str] = []

            def on_text(delta: str) -> None:
                streamed.append(delta)
                _stream(ctx, delta)

            turn_extras: dict[str, Any] = {}
            if sessions_enabled:
                turn_extras["source"] = "tui"
            result = await run_turn_once(
                ctx,
                current_profile,
                current_key,
                current_model,
                outcome.text,
                history=state.history,
                callbacks=StreamCallbacks(on_text=on_text),
                runtime=runtime,
                session_id=state.session_id,
                trace_writer=writer,
                hooks=hook_sink,
                **turn_extras,
            )

            if result.failed:
                _print(ctx, f"\nошибка: {result.error or 'ход не завершён'}")
            else:
                text = result.final_response or ""
                if streamed:
                    _print(ctx, "")
                elif text:
                    # Провайдер без стриминга: печатаем готовый ответ.
                    _print(ctx, text)
                if state.session_id and not sessions_enabled:
                    store.add_message(state.session_id, "assistant", text)
                state.turns += 1

            state.history = list(result.messages or [])
            if runtime is not None:
                await _deliver_ready(
                    ctx,
                    runtime,
                    current_profile,
                    current_key,
                    current_model,
                    state,
                    trace_writer=writer,
                    hooks=hook_sink,
                    source="tui" if sessions_enabled else None,
                )
        if state.session_id is not None:
            await _emit_lifecycle(
                hook_sink,
                SessionEndEvent(
                    session_id=state.session_id,
                    reason="exit",
                    turns=state.turns,
                    source="tui",
                ),
            )
    finally:
        _close_trace()
        if runtime is not None:
            await runtime.aclose()
        store.close()
        if own_hooks is not None and own_hooks_cfg is not None:
            try:
                own_hooks.drain(own_hooks_cfg.drain_timeout_s)
            except Exception:  # noqa: BLE001
                pass
            try:
                own_hooks.close()
            except Exception:  # noqa: BLE001
                pass


async def _deliver_ready(
    ctx: Context,
    runtime: Any,
    profile: Any,
    api_key: str,
    model_name: str,
    state: TuiState,
    *,
    trace_writer: Optional[Any] = None,
    hooks: Optional[Any] = None,
    source: Optional[str] = None,
) -> None:
    """Доставить готовые сводки субагентов отдельными ходами."""

    async def run_turn(prompt: str, hist: list[Any]) -> Any:
        extras: dict[str, Any] = {}
        if source is not None:
            extras["source"] = source
        return await run_turn_once(
            ctx,
            profile,
            api_key,
            model_name,
            prompt,
            history=hist,
            runtime=runtime,
            session_id=state.session_id,
            trace_writer=trace_writer,
            hooks=hooks,
            **extras,
        )

    delivered = await deliver_pending(
        runtime,
        run_turn,
        state.history,
        getattr(runtime.subagents, "delivery_max_turns", 0),
    )
    for item in delivered:
        if getattr(item, "failed", False):
            _print(ctx, f"\nошибка доставки: {item.error or 'сводка не доставлена'}")
            continue
        text = getattr(item, "final_response", "") or ""
        if text:
            _print(ctx, text)


def _stream(ctx: Context, delta: str) -> None:
    """Напечатать дельту ответа без перевода строки."""
    print(delta, end="", file=ctx.stdout, flush=True)
