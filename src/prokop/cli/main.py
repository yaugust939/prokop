"""Точка входа командной строки `prokop`.

Разбор аргументов, диспетчеризация команд, форматы вывода и коды возврата.
Логика команд живёт в :mod:`prokop.cli.commands`; здесь только каркас.

Коды возврата: ``0`` — успех, ``1`` — ошибка пользователя или конфигурации,
``2`` — ошибка исполнения, ``3`` — ход встал на гейт (пауза, ждёт ответа).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional, Sequence

from prokop import __version__
from prokop.cli import backup_cmd, calendar_cmd, commands, docs_cmd, mail_cmd, tasks_cmd
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, CliError, Context, Result
from prokop.cli.stdio import configure_stdio
from prokop.config import ConfigError
from prokop.home import InvalidProfileError
from prokop.security.redact import mask_text

#: Код возврата при успехе.
EXIT_OK = 0


class _ArgumentParser(argparse.ArgumentParser):
    """Парсер, не завершающий процесс: ошибка ввода → код ``1``."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise CliError(f"{self.prog}: {message}", EXIT_USAGE)


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    """Флаг `--json` доступен и после подкоманды (глобальное значение важнее)."""
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="машиночитаемый вывод (JSON)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Собрать парсер команд."""
    parser = _ArgumentParser(
        prog="prokop",
        description="prokop — универсальное ядро агента: ход, сессии, планировщик, навыки.",
    )
    parser.add_argument(
        "--version", action="version", version=f"prokop {__version__}"
    )
    parser.add_argument(
        "--json", action="store_true", default=False,
        help="машиночитаемый вывод (JSON)",
    )
    sub = parser.add_subparsers(dest="command", metavar="<команда>")

    # doctor
    doctor_p = sub.add_parser("doctor", help="проверить окружение профиля")
    doctor_p.add_argument(
        "--live",
        action="store_true",
        help="пробный запрос к провайдеру (расходует токены; без флага сеть не используется)",
    )
    _add_json_flag(doctor_p)

    # config show
    config_p = sub.add_parser("config", help="конфигурация профиля")
    config_sub = config_p.add_subparsers(dest="config_command", metavar="<подкоманда>")
    config_show_p = config_sub.add_parser("show", help="показать конфигурацию")
    _add_json_flag(config_show_p)

    # sessions
    sessions_p = sub.add_parser("sessions", help="сессии профиля")
    sessions_sub = sessions_p.add_subparsers(dest="sessions_command", metavar="<подкоманда>")
    sessions_list_p = sessions_sub.add_parser("list", help="перечислить сессии")
    _add_json_flag(sessions_list_p)
    sessions_show_p = sessions_sub.add_parser("show", help="показать сессию")
    sessions_show_p.add_argument("session_id", help="идентификатор сессии")
    _add_json_flag(sessions_show_p)
    sessions_search_p = sessions_sub.add_parser("search", help="поиск по сообщениям")
    sessions_search_p.add_argument("query", help="поисковая строка")
    sessions_search_p.add_argument("--limit", type=int, default=20)
    _add_json_flag(sessions_search_p)
    sessions_summary_p = sessions_sub.add_parser(
        "summary", help="саммари сессии (собрать или обновить)"
    )
    sessions_summary_p.add_argument("session_id", help="идентификатор сессии")
    sessions_summary_p.add_argument(
        "--refresh", action="store_true", help="пересобрать саммари заново"
    )
    _add_json_flag(sessions_summary_p)
    sessions_recall_p = sessions_sub.add_parser(
        "recall", help="найти прошлые сессии (окно времени или FTS)"
    )
    sessions_recall_p.add_argument(
        "query", nargs="+", help="запрос (например: что делал 3 дня назад)"
    )
    sessions_recall_p.add_argument(
        "--limit", type=int, default=None, help="сколько сессий вернуть"
    )
    _add_json_flag(sessions_recall_p)
    sessions_prune_p = sessions_sub.add_parser(
        "prune", help="удалить старые сообщения журнала и саммари"
    )
    sessions_prune_p.add_argument(
        "--days", type=int, default=None, help="старше скольких дней"
    )
    _add_json_flag(sessions_prune_p)

    # skills list
    skills_p = sub.add_parser("skills", help="навыки профиля")
    skills_sub = skills_p.add_subparsers(dest="skills_command", metavar="<подкоманда>")
    skills_list_p = skills_sub.add_parser("list", help="перечислить навыки")
    _add_json_flag(skills_list_p)
    skills_candidates_p = skills_sub.add_parser(
        "candidates", help="кандидаты в навыки (learning loop)"
    )
    skills_candidates_p.add_argument(
        "--import-practices",
        action="store_true",
        help="перенести карточки практик SERV_PRACTICA в кандидатов",
    )
    skills_candidates_p.add_argument(
        "--path",
        help="корень PRACTICA (по умолчанию learning.practices_dir)",
    )
    _add_json_flag(skills_candidates_p)
    skills_promote_p = skills_sub.add_parser(
        "promote", help="опубликовать кандидата как навык"
    )
    skills_promote_p.add_argument("candidate_id", help="идентификатор кандидата")
    _add_json_flag(skills_promote_p)
    skills_curate_p = skills_sub.add_parser(
        "curate", help="архивировать устаревшие навыки агента"
    )
    skills_curate_p.add_argument(
        "--apply",
        action="store_true",
        help="применить архивацию (по умолчанию dry-run)",
    )
    _add_json_flag(skills_curate_p)

    # providers list
    providers_p = sub.add_parser("providers", help="провайдеры моделей")
    providers_sub = providers_p.add_subparsers(dest="providers_command", metavar="<подкоманда>")
    providers_list_p = providers_sub.add_parser("list", help="перечислить провайдеры")
    _add_json_flag(providers_list_p)
    providers_health_p = providers_sub.add_parser(
        "health", help="состояние кулдаунов и нерабочих ключей (без сети)"
    )
    _add_json_flag(providers_health_p)

    # trace: локальный просмотр и экспорт трассы хода (без сети и ключа)
    trace_p = sub.add_parser("trace", help="трасса хода: просмотр и экспорт")
    trace_sub = trace_p.add_subparsers(dest="trace_command", metavar="<подкоманда>")
    trace_show_p = trace_sub.add_parser("show", help="показать хронологию трассы")
    trace_show_p.add_argument("session_id", help="идентификатор сессии или хода")
    trace_show_p.add_argument("--type", dest="event_type", help="фильтр по типу события")
    trace_show_p.add_argument("--turn", dest="turn_id", help="фильтр по ходу (turn_id)")
    _add_json_flag(trace_show_p)
    trace_export_p = trace_sub.add_parser("export", help="выгрузить трассу")
    trace_export_p.add_argument("session_id", help="идентификатор сессии или хода")
    trace_export_p.add_argument(
        "--format",
        dest="format",
        choices=("md", "jsonl"),
        default="md",
        help="формат экспорта (по умолчанию md)",
    )
    _add_json_flag(trace_export_p)

    # models: каталог и предпросмотр маршрута (без сети и ключа)
    models_p = sub.add_parser("models", help="модельный роутер: модели и маршруты")
    models_sub = models_p.add_subparsers(dest="models_command", metavar="<подкоманда>")
    models_list_p = models_sub.add_parser("list", help="каталог моделей и маршрутов")
    _add_json_flag(models_list_p)
    models_route_p = models_sub.add_parser(
        "route", help="решение роутера для промпта"
    )
    models_route_p.add_argument("prompt", help="текст задачи")
    models_route_p.add_argument(
        "--tools", action="store_true", help="задача с инструментами"
    )
    models_route_p.add_argument(
        "--vision", action="store_true", help="задача со зрением"
    )
    models_route_p.add_argument(
        "--subagent", action="store_true", help="задача субагента"
    )
    models_route_p.add_argument(
        "--tokens", type=int, default=None, help="оценка контекста в токенах"
    )
    _add_json_flag(models_route_p)

    # usage: дневной ledger стоимости
    usage_p = sub.add_parser("usage", help="дневной расход стоимости (ledger)")
    _add_json_flag(usage_p)

    # cron
    cron_p = sub.add_parser("cron", help="планировщик")
    cron_sub = cron_p.add_subparsers(dest="cron_command", metavar="<подкоманда>")
    cron_list_p = cron_sub.add_parser("list", help="перечислить задания")
    _add_json_flag(cron_list_p)
    cron_add_p = cron_sub.add_parser("add", help="создать задание")
    cron_add_p.add_argument("--name", required=True, help="имя задания")
    cron_add_p.add_argument("--schedule", required=True, help="расписание")
    cron_add_p.add_argument("--prompt", help="промпт (задание с агентом)")
    cron_add_p.add_argument("--script", help="скрипт (задание без агента)")
    cron_add_p.add_argument("--no-agent", action="store_true", help="исполнять без агента")
    cron_add_p.add_argument(
        "--target",
        default="локально",
        help="цель доставки: локально (по умолчанию) или opencode[:проект]",
    )
    _add_json_flag(cron_add_p)
    cron_tick_p = cron_sub.add_parser("tick", help="исполнить наступившие задания")
    _add_json_flag(cron_tick_p)

    # mcp
    mcp_p = sub.add_parser("mcp", help="внешние MCP-серверы")
    mcp_sub = mcp_p.add_subparsers(dest="mcp_command", metavar="<подкоманда>")
    mcp_list_p = mcp_sub.add_parser("list", help="перечислить настроенные серверы")
    _add_json_flag(mcp_list_p)
    mcp_tools_p = mcp_sub.add_parser("tools", help="инструменты сервера")
    mcp_tools_p.add_argument("server", help="имя сервера")
    _add_json_flag(mcp_tools_p)
    mcp_call_p = mcp_sub.add_parser("call", help="вызвать инструмент сервера")
    mcp_call_p.add_argument("server", help="имя сервера")
    mcp_call_p.add_argument("tool", help="имя инструмента на сервере")
    mcp_call_p.add_argument("--args", help="аргументы вызова как JSON-объект")
    _add_json_flag(mcp_call_p)

    # memory
    mem_p = sub.add_parser("memory", help="постоянная память профиля")
    mem_sub = mem_p.add_subparsers(dest="memory_command", metavar="<подкоманда>")
    mem_list_p = mem_sub.add_parser("list", help="перечислить факты")
    _add_json_flag(mem_list_p)
    mem_search_p = mem_sub.add_parser("search", help="поиск по памяти")
    mem_search_p.add_argument("query", help="поисковый запрос")
    mem_search_p.add_argument("--limit", type=int, default=10)
    _add_json_flag(mem_search_p)
    mem_forget_p = mem_sub.add_parser(
        "forget", help="удалить факт по ключу или всю память (--all)"
    )
    mem_forget_p.add_argument(
        "key", nargs="?", help="ключ факта (не нужен вместе с --all)"
    )
    mem_forget_p.add_argument(
        "--all",
        action="store_true",
        help="удалить всю память профиля: файл, индекс и индексы сообщений",
    )
    mem_forget_p.add_argument(
        "--source",
        help="забыть источник (source_key или chat_id): память и журнал чата",
    )
    mem_forget_p.add_argument(
        "--platform", help="платформа для поиска источника по chat_id"
    )
    mem_forget_p.add_argument(
        "--purge",
        action="store_true",
        help="с --all: физически удалить журнальные сообщения и саммари",
    )
    _add_json_flag(mem_forget_p)
    mem_sources_p = mem_sub.add_parser(
        "sources", help="память источников (чаты и каналы)"
    )
    mem_sources_sub = mem_sources_p.add_subparsers(
        dest="memory_sources_command", metavar="<подкоманда>"
    )
    mem_sources_list_p = mem_sources_sub.add_parser(
        "list", help="перечислить источники"
    )
    mem_sources_list_p.add_argument("--platform", default=None, help="фильтр платформы")
    _add_json_flag(mem_sources_list_p)
    mem_sources_show_p = mem_sources_sub.add_parser(
        "show", help="показать источник, участников, заметки и события"
    )
    mem_sources_show_p.add_argument("target", help="source_key или chat_id")
    mem_sources_show_p.add_argument("--platform", default=None, help="платформа chat_id")
    _add_json_flag(mem_sources_show_p)
    mem_sources_note_p = mem_sources_sub.add_parser(
        "note", help="сохранить заметку об источнике"
    )
    mem_sources_note_p.add_argument("target", help="source_key или chat_id")
    mem_sources_note_p.add_argument("key", help="ключ заметки")
    mem_sources_note_p.add_argument("value", help="значение заметки")
    mem_sources_note_p.add_argument("--platform", default=None, help="платформа chat_id")
    _add_json_flag(mem_sources_note_p)

    # security
    sec_p = sub.add_parser("security", help="политики безопасности")
    sec_sub = sec_p.add_subparsers(dest="security_command", metavar="<подкоманда>")
    sec_show_p = sec_sub.add_parser("show", help="показать действующие правила")
    _add_json_flag(sec_show_p)
    sec_check_p = sec_sub.add_parser("check", help="проверить команду без выполнения")
    # Имя dest отличается от ``command``: иначе позиционный аргумент перетирает
    # dest верхнего парсера подкоманд.
    sec_check_p.add_argument("command_text", metavar="<команда>", help="команда для проверки")
    _add_json_flag(sec_check_p)
    sec_audit_p = sec_sub.add_parser("audit", help="журнал решений")
    sec_audit_p.add_argument("--limit", type=int, default=50, help="сколько записей")
    _add_json_flag(sec_audit_p)

    # backup
    bk_p = sub.add_parser("backup", help="резервные копии профиля")
    bk_sub = bk_p.add_subparsers(dest="backup_command", metavar="<подкоманда>")
    bk_create_p = bk_sub.add_parser("create", help="создать копию профиля")
    bk_create_p.add_argument("--out", default=None, help="файл .zip для копии")
    _add_json_flag(bk_create_p)
    bk_verify_p = bk_sub.add_parser("verify", help="проверить целостность копии")
    bk_verify_p.add_argument("path", help="файл резервной копии")
    _add_json_flag(bk_verify_p)
    bk_restore_p = bk_sub.add_parser(
        "restore", help="восстановить копию в новый каталог"
    )
    bk_restore_p.add_argument("path", help="файл резервной копии")
    bk_restore_p.add_argument("--to", required=True, help="новый пустой каталог")
    _add_json_flag(bk_restore_p)

    # checkpoints
    cp_p = sub.add_parser("checkpoints", help="снимки состояния и откат")
    cp_sub = cp_p.add_subparsers(dest="checkpoints_command", metavar="<подкоманда>")
    cp_list_p = cp_sub.add_parser("list", help="перечислить снимки")
    _add_json_flag(cp_list_p)
    cp_create_p = cp_sub.add_parser("create", help="создать снимок")
    cp_create_p.add_argument("paths", nargs="+", help="пути для снимка")
    cp_create_p.add_argument("--label", help="метка снимка")
    _add_json_flag(cp_create_p)
    cp_restore_p = cp_sub.add_parser("restore", help="восстановить из снимка")
    cp_restore_p.add_argument("checkpoint_id", help="идентификатор снимка")
    cp_restore_p.add_argument(
        "--remove-extra",
        action="store_true",
        help="удалить файлы, появившиеся после снимка",
    )
    _add_json_flag(cp_restore_p)
    cp_prune_p = cp_sub.add_parser("prune", help="удалить старые снимки")
    cp_prune_p.add_argument("--keep", type=int, help="сколько последних оставить")
    _add_json_flag(cp_prune_p)

    # turn
    turn_p = sub.add_parser("turn", help="один ход агента")
    turn_p.add_argument("prompt", help="запрос к агенту")
    turn_p.add_argument("--model", help="модель (иначе из конфигурации)")
    turn_p.add_argument("--provider", help="провайдер (иначе из конфигурации)")
    turn_p.add_argument(
        "--gate",
        dest="gate",
        action="store_true",
        default=None,
        help="пауза на подтверждение опасного инструмента (перекрывает gates.enabled)",
    )
    turn_p.add_argument(
        "--no-gate",
        dest="gate",
        action="store_false",
        help="не ставить ход на паузу даже при gates.enabled",
    )
    _add_json_flag(turn_p)

    # gates
    gates_p = sub.add_parser("gates", help="гейты подтверждения")
    gates_sub = gates_p.add_subparsers(dest="gates_command", metavar="<подкоманда>")
    gates_list_p = gates_sub.add_parser("list", help="перечислить гейты")
    gates_list_p.add_argument("--status", help="фильтр по статусу")
    gates_list_p.add_argument("--limit", type=int, default=50)
    _add_json_flag(gates_list_p)
    gates_show_p = gates_sub.add_parser("show", help="показать гейт")
    gates_show_p.add_argument("gate_id", help="идентификатор гейта")
    _add_json_flag(gates_show_p)
    gates_answer_p = gates_sub.add_parser("answer", help="ответить на гейт")
    gates_answer_p.add_argument("gate_id", help="идентификатор гейта")
    gates_answer_p.add_argument(
        "--deny", action="store_true", help="отклонить (по умолчанию — одобрить)"
    )
    gates_answer_p.add_argument("--note", default="", help="комментарий к ответу")
    gates_answer_p.add_argument("--by", default="cli", help="кто ответил")
    _add_json_flag(gates_answer_p)

    # turns
    turns_p = sub.add_parser("turns", help="ходы с паузой")
    turns_sub = turns_p.add_subparsers(dest="turns_command", metavar="<подкоманда>")
    turns_list_p = turns_sub.add_parser("list", help="перечислить ходы")
    turns_list_p.add_argument("--status", help="фильтр по статусу")
    turns_list_p.add_argument("--limit", type=int, default=50)
    _add_json_flag(turns_list_p)
    turns_show_p = turns_sub.add_parser("show", help="показать ход")
    turns_show_p.add_argument("turn_id", help="идентификатор хода")
    _add_json_flag(turns_show_p)
    turns_resume_p = turns_sub.add_parser("resume", help="продолжить ход с паузы")
    turns_resume_p.add_argument("turn_id", help="идентификатор хода")
    turns_resume_p.add_argument(
        "--deny", action="store_true", help="отклонить ожидающий вызов"
    )
    turns_resume_p.add_argument("--note", default="", help="комментарий к ответу")
    turns_resume_p.add_argument("--model", help="модель (иначе из конфигурации)")
    turns_resume_p.add_argument("--provider", help="провайдер (иначе из конфигурации)")
    _add_json_flag(turns_resume_p)

    # runs
    runs_p = sub.add_parser("runs", help="прогоны и их журналы")
    runs_sub = runs_p.add_subparsers(dest="runs_command", metavar="<подкоманда>")
    runs_list_p = runs_sub.add_parser("list", help="перечислить прогоны")
    runs_list_p.add_argument("--status", help="фильтр по статусу")
    runs_list_p.add_argument("--limit", type=int, default=50)
    _add_json_flag(runs_list_p)
    runs_show_p = runs_sub.add_parser("show", help="показать прогон")
    runs_show_p.add_argument("run_id", help="идентификатор прогона")
    _add_json_flag(runs_show_p)
    runs_export_p = runs_sub.add_parser("export", help="экспорт прогона")
    runs_export_p.add_argument("run_id", help="идентификатор прогона")
    runs_export_p.add_argument(
        "--to",
        choices=("journal", "handoff"),
        default="journal",
        help="куда экспортировать (по умолчанию journal)",
    )
    _add_json_flag(runs_export_p)

    # graph
    graph_p = sub.add_parser("graph", help="граф шагов: проверка, запуск, продолжение")
    graph_sub = graph_p.add_subparsers(dest="graph_command", metavar="<подкоманда>")
    graph_validate_p = graph_sub.add_parser("validate", help="проверить файл графа")
    graph_validate_p.add_argument("path", help="путь к файлу графа (build() -> Graph)")
    _add_json_flag(graph_validate_p)
    graph_run_p = graph_sub.add_parser("run", help="исполнить граф из файла")
    graph_run_p.add_argument("path", help="путь к файлу графа (build() -> Graph)")
    graph_run_p.add_argument("--run", dest="run_id", help="идентификатор прогона")
    _add_json_flag(graph_run_p)
    graph_resume_p = graph_sub.add_parser("resume", help="продолжить граф с паузы")
    graph_resume_p.add_argument("run_id", help="идентификатор прогона")
    graph_resume_p.add_argument(
        "path", nargs="?", help="путь к файлу графа (по умолчанию из снимка)"
    )
    _add_json_flag(graph_resume_p)
    graph_show_p = graph_sub.add_parser("show", help="показать прогон графа")
    graph_show_p.add_argument("run_id", help="идентификатор прогона")
    _add_json_flag(graph_show_p)

    # gateway
    gateway_p = sub.add_parser("gateway", help="гейтвей: опрос платформ и состояние")
    gateway_sub = gateway_p.add_subparsers(
        dest="gateway_command", metavar="<подкоманда>"
    )
    gateway_run_p = gateway_sub.add_parser(
        "run", help="запустить гейтвей (опрос платформ до остановки)"
    )
    gateway_run_p.add_argument(
        "--once", action="store_true", help="один проход опроса и дренаж"
    )
    gateway_run_p.add_argument(
        "--drain-seconds",
        type=float,
        default=None,
        help="окно дренажа активных ходов, секунд (иначе из конфигурации)",
    )
    _add_json_flag(gateway_run_p)
    gateway_status_p = gateway_sub.add_parser("status", help="состояние гейтвея")
    _add_json_flag(gateway_status_p)

    # ocr
    ocr_p = sub.add_parser("ocr", help="OCR: распознать текст с изображения/документа")
    ocr_p.add_argument("file", help="путь к файлу изображения или документа")
    ocr_p.add_argument(
        "--layout",
        action="store_true",
        help="режим разметки (синоним --purpose rich_layout_recognition)",
    )
    ocr_p.add_argument(
        "--purpose",
        choices=["text_recognition", "rich_layout_recognition"],
        default=None,
        help="режим распознавания (по умолчанию из ocr.purpose)",
    )
    ocr_p.add_argument(
        "--max-chars",
        type=int,
        default=None,
        dest="max_chars",
        help="максимум символов текста в результате",
    )
    _add_json_flag(ocr_p)

    # mail: почта (IMAP/SMTP, opt-in)
    mail_p = sub.add_parser("mail", help="почта: аккаунты, папки, письма, отправка")
    mail_sub = mail_p.add_subparsers(dest="mail_command", metavar="<подкоманда>")
    mail_accounts_p = mail_sub.add_parser(
        "accounts", help="аккаунты из mail.json (без сети)"
    )
    _add_json_flag(mail_accounts_p)
    mail_folders_p = mail_sub.add_parser("folders", help="папки IMAP-аккаунта")
    mail_folders_p.add_argument("--account", default=None, help="имя аккаунта")
    _add_json_flag(mail_folders_p)
    mail_list_p = mail_sub.add_parser("list", help="последние письма папки")
    mail_list_p.add_argument("--account", default=None, help="имя аккаунта")
    mail_list_p.add_argument(
        "--folder", default="INBOX", help="папка IMAP (по умолчанию INBOX)"
    )
    mail_list_p.add_argument(
        "--limit", type=int, default=None, help="сколько писем вернуть"
    )
    mail_list_p.add_argument(
        "--unread", action="store_true", help="только непрочитанные"
    )
    _add_json_flag(mail_list_p)
    mail_search_p = mail_sub.add_parser("search", help="поиск писем")
    mail_search_p.add_argument("--account", default=None, help="имя аккаунта")
    mail_search_p.add_argument(
        "--folder", default="INBOX", help="папка IMAP (по умолчанию INBOX)"
    )
    mail_search_p.add_argument("--text", default=None, help="поиск по тексту")
    mail_search_p.add_argument("--from", dest="from_addr", default=None, help="от кого")
    mail_search_p.add_argument("--to", dest="to_addr", default=None, help="кому")
    mail_search_p.add_argument("--subject", default=None, help="тема")
    mail_search_p.add_argument(
        "--since", default=None, help="письма с даты (YYYY-MM-DD)"
    )
    mail_search_p.add_argument(
        "--before", default=None, help="письма до даты (YYYY-MM-DD)"
    )
    mail_search_p.add_argument(
        "--unread", action="store_true", help="только непрочитанные"
    )
    mail_search_p.add_argument(
        "--flagged", action="store_true", help="только помеченные флажком"
    )
    mail_search_p.add_argument(
        "--limit", type=int, default=None, help="сколько писем вернуть"
    )
    _add_json_flag(mail_search_p)
    mail_read_p = mail_sub.add_parser("read", help="прочитать письмо (без \\Seen)")
    mail_read_p.add_argument("uid", help="UID письма")
    mail_read_p.add_argument("--account", default=None, help="имя аккаунта")
    mail_read_p.add_argument(
        "--folder", default="INBOX", help="папка IMAP (по умолчанию INBOX)"
    )
    mail_read_p.add_argument(
        "--max-chars", dest="max_chars", type=int, default=None,
        help="максимум символов текста",
    )
    _add_json_flag(mail_read_p)
    mail_flag_p = mail_sub.add_parser("flag", help="поставить/снять флаг письма")
    mail_flag_p.add_argument("uid", help="UID письма")
    mail_flag_p.add_argument(
        "flag", choices=("seen", "unseen", "flagged", "unflagged"),
        help="какой флаг изменить",
    )
    mail_flag_p.add_argument("--account", default=None, help="имя аккаунта")
    mail_flag_p.add_argument(
        "--folder", default="INBOX", help="папка IMAP (по умолчанию INBOX)"
    )
    _add_json_flag(mail_flag_p)
    mail_send_p = mail_sub.add_parser("send", help="отправить письмо")
    mail_send_p.add_argument("--to", required=True, help="адрес получателя")
    mail_send_p.add_argument("--cc", default="", help="копия")
    mail_send_p.add_argument("--bcc", default="", help="скрытая копия")
    mail_send_p.add_argument("--subject", required=True, help="тема письма")
    mail_send_body = mail_send_p.add_mutually_exclusive_group(required=True)
    mail_send_body.add_argument("--text", default=None, help="текст письма")
    mail_send_body.add_argument(
        "--text-file", dest="text_file", default=None,
        help="файл с текстом внутри рабочей области",
    )
    mail_send_p.add_argument(
        "--attach", action="append", default=None, metavar="PATH",
        help="вложение внутри рабочей области (можно несколько раз)",
    )
    mail_send_p.add_argument(
        "--reply-to-uid", dest="reply_to_uid", default=None,
        help="UID письма, на которое отвечаем",
    )
    mail_send_p.add_argument(
        "--folder", default="INBOX", help="папка исходного письма (по умолчанию INBOX)"
    )
    mail_send_p.add_argument("--account", default=None, help="имя аккаунта")
    _add_json_flag(mail_send_p)

    # calendar: Яндекс.Календарь (CalDAV, opt-in)
    calendar_p = sub.add_parser(
        "calendar", help="календарь: список, события, создание и правка (opt-in)"
    )
    calendar_sub = calendar_p.add_subparsers(
        dest="calendar_command", metavar="<подкоманда>"
    )
    calendar_list_p = calendar_sub.add_parser("list", help="календари событий")
    _add_json_flag(calendar_list_p)
    calendar_events_p = calendar_sub.add_parser("events", help="события за период")
    calendar_events_p.add_argument(
        "--calendar", default=None, help="имя или id календаря"
    )
    calendar_events_p.add_argument(
        "--from", dest="date_from", default=None, help="дата начала (YYYY-MM-DD)"
    )
    calendar_events_p.add_argument(
        "--to", dest="date_to", default=None, help="дата конца (YYYY-MM-DD)"
    )
    calendar_events_p.add_argument("--query", default="", help="подстрока поиска")
    calendar_events_p.add_argument(
        "--limit", type=int, default=None, help="сколько событий вернуть"
    )
    calendar_events_p.add_argument(
        "--full", action="store_true", help="полные поля, включая описание"
    )
    _add_json_flag(calendar_events_p)
    calendar_today_p = calendar_sub.add_parser("today", help="события на сегодня")
    _add_json_flag(calendar_today_p)
    calendar_week_p = calendar_sub.add_parser("week", help="события ближайших дней")
    calendar_week_p.add_argument(
        "--days", type=int, default=None, help="на сколько дней (1..60)"
    )
    _add_json_flag(calendar_week_p)
    calendar_create_p = calendar_sub.add_parser("create", help="создать событие")
    calendar_create_p.add_argument(
        "--calendar", required=True, help="имя или id календаря"
    )
    calendar_create_p.add_argument("--summary", required=True, help="название события")
    calendar_create_p.add_argument(
        "--start", required=True, help="начало (YYYY-MM-DD или YYYY-MM-DD HH:MM)"
    )
    calendar_create_p.add_argument("--end", default=None, help="конец события")
    calendar_create_p.add_argument(
        "--all-day", dest="all_day", action="store_true", help="событие на весь день"
    )
    calendar_create_p.add_argument("--description", default="", help="описание")
    calendar_create_p.add_argument("--location", default="", help="место")
    calendar_create_p.add_argument("--url", default="", help="ссылка")
    calendar_create_p.add_argument("--rrule", default="", help="правило повторения")
    calendar_create_p.add_argument(
        "--remind", dest="reminders", action="append", type=int, default=None,
        metavar="MIN", help="напомнить за N минут (можно несколько раз, до 5)",
    )
    calendar_create_p.add_argument("--uid", default=None, help="свой uid события")
    _add_json_flag(calendar_create_p)
    calendar_update_p = calendar_sub.add_parser("update", help="обновить событие")
    calendar_update_p.add_argument("uid", help="uid события")
    calendar_update_p.add_argument("--summary", default=None, help="название события")
    calendar_update_p.add_argument("--start", default=None, help="начало события")
    calendar_update_p.add_argument("--end", default=None, help="конец события")
    calendar_update_allday = calendar_update_p.add_mutually_exclusive_group()
    calendar_update_allday.add_argument(
        "--all-day", dest="all_day", action="store_true", default=None,
        help="сделать событие на весь день",
    )
    calendar_update_allday.add_argument(
        "--no-all-day", dest="all_day", action="store_false",
        help="сделать событие со временем",
    )
    calendar_update_p.add_argument("--description", default=None, help="описание")
    calendar_update_p.add_argument("--location", default=None, help="место")
    calendar_update_p.add_argument("--url", default=None, help="ссылка")
    calendar_update_p.add_argument("--rrule", default=None, help="правило повторения")
    calendar_update_p.add_argument(
        "--remind", dest="reminders", action="append", type=int, default=None,
        metavar="MIN", help="напомнить за N минут (можно несколько раз, до 5)",
    )
    _add_json_flag(calendar_update_p)
    calendar_delete_p = calendar_sub.add_parser("delete", help="удалить событие")
    calendar_delete_p.add_argument("uid", help="uid события")
    calendar_delete_p.add_argument(
        "--confirm", action="store_true", help="подтвердить необратимое удаление"
    )
    _add_json_flag(calendar_delete_p)

    # voice
    voice_p = sub.add_parser("voice", help="голос: распознавание и синтез речи (STT/TTS)")
    voice_sub = voice_p.add_subparsers(dest="voice_command", metavar="<подкоманда>")
    voice_transcribe_p = voice_sub.add_parser(
        "transcribe", help="распознать аудиофайл в текст (STT)"
    )
    voice_transcribe_p.add_argument("audio", help="путь к аудиофайлу")
    _add_json_flag(voice_transcribe_p)
    voice_say_p = voice_sub.add_parser(
        "say", help="синтезировать текст в аудиофайл (TTS)"
    )
    voice_say_p.add_argument("text", help="текст для синтеза")
    voice_say_p.add_argument("--out", default=None, help="файл результата (обязателен)")
    _add_json_flag(voice_say_p)

    # tasks: очередь задач профиля (Task Engine, opt-in)
    tasks_p = sub.add_parser("tasks", help="задачи: очередь Task Engine")
    tasks_sub = tasks_p.add_subparsers(dest="tasks_command", metavar="<подкоманда>")

    tasks_add_p = tasks_sub.add_parser("add", help="добавить задачу")
    tasks_add_p.add_argument("goal", help="цель задачи (текст хода)")
    tasks_add_p.add_argument("--id", dest="task_id", default=None, help="id задачи")
    tasks_add_p.add_argument("--title", default=None, help="заголовок задачи")
    tasks_add_p.add_argument("--priority", type=int, default=0, help="приоритет (больше — раньше)")
    tasks_add_p.add_argument("--needs", default=None, help="id зависимостей через запятую")
    tasks_add_p.add_argument("--deadline", default=None, help="дедлайн (ISO 8601)")
    tasks_add_p.add_argument(
        "--max-attempts", dest="max_attempts", type=int, default=None, help="попыток (1..10)"
    )
    tasks_add_p.add_argument(
        "--max-wall-s", dest="max_wall_s", type=int, default=None, help="потолок хода, секунд"
    )
    tasks_add_p.add_argument(
        "--max-cost", "--budget", dest="max_cost", type=float, default=None,
        help="потолок стоимости задачи",
    )
    tasks_add_p.add_argument(
        "--review", action="store_true", default=None, help="результат сначала на проверку"
    )
    tasks_add_p.add_argument("--acceptance", default=None, help="критерий приёмки")
    _add_json_flag(tasks_add_p)

    tasks_list_p = tasks_sub.add_parser("list", help="перечислить задачи")
    tasks_list_p.add_argument("--status", default=None, help="фильтр по статусу")
    tasks_list_p.add_argument("--limit", type=int, default=None, help="сколько показать")
    _add_json_flag(tasks_list_p)

    tasks_show_p = tasks_sub.add_parser("show", help="показать задачу")
    tasks_show_p.add_argument("task_id", help="идентификатор задачи")
    _add_json_flag(tasks_show_p)

    tasks_run_p = tasks_sub.add_parser("run", help="выполнить задачу одним ходом")
    tasks_run_p.add_argument("task_id", nargs="?", help="идентификатор задачи")
    tasks_run_p.add_argument(
        "--next", dest="next_task", action="store_true", help="взять следующую из очереди"
    )
    tasks_run_p.add_argument("--provider", default=None, help="провайдер (иначе из конфигурации)")
    tasks_run_p.add_argument("--model", default=None, help="модель (иначе из конфигурации)")
    tasks_run_p.add_argument(
        "--max-wall-s", dest="max_wall_s", type=int, default=None,
        help="перекрыть tasks.max_wall_s на этот запуск",
    )
    _add_json_flag(tasks_run_p)

    tasks_resume_p = tasks_sub.add_parser(
        "resume", help="продолжить waiting-задачу после гейта"
    )
    tasks_resume_p.add_argument("task_id", help="идентификатор задачи")
    tasks_resume_p.add_argument("--deny", action="store_true", help="отклонить ожидающий вызов")
    tasks_resume_p.add_argument("--note", default="", help="комментарий к ответу")
    tasks_resume_p.add_argument("--provider", default=None, help="провайдер (иначе из конфигурации)")
    tasks_resume_p.add_argument("--model", default=None, help="модель (иначе из конфигурации)")
    tasks_resume_p.add_argument(
        "--max-wall-s", dest="max_wall_s", type=int, default=None,
        help="перекрыть tasks.max_wall_s на этот запуск",
    )
    _add_json_flag(tasks_resume_p)

    tasks_accept_p = tasks_sub.add_parser("accept", help="принять задачу из review")
    tasks_accept_p.add_argument("task_id", help="идентификатор задачи")
    tasks_accept_p.add_argument("--note", default="", help="комментарий")
    _add_json_flag(tasks_accept_p)

    tasks_reject_p = tasks_sub.add_parser("reject", help="отклонить задачу из review")
    tasks_reject_p.add_argument("task_id", help="идентификатор задачи")
    tasks_reject_p.add_argument("--reason", default="", help="причина отказа")
    tasks_reject_p.add_argument("--note", default="", help="комментарий")
    _add_json_flag(tasks_reject_p)

    tasks_pause_p = tasks_sub.add_parser("pause", help="поставить задачу на паузу")
    tasks_pause_p.add_argument("task_id", help="идентификатор задачи")
    _add_json_flag(tasks_pause_p)

    tasks_cancel_p = tasks_sub.add_parser("cancel", help="отменить задачу")
    tasks_cancel_p.add_argument("task_id", help="идентификатор задачи")
    tasks_cancel_p.add_argument("--note", default="", help="комментарий")
    _add_json_flag(tasks_cancel_p)

    tasks_retry_p = tasks_sub.add_parser("retry", help="повторить failed-задачу")
    tasks_retry_p.add_argument("task_id", help="идентификатор задачи")
    _add_json_flag(tasks_retry_p)

    tasks_recover_p = tasks_sub.add_parser(
        "recover", help="восстановить зависшие running-задачи"
    )
    _add_json_flag(tasks_recover_p)

    tasks_prune_p = tasks_sub.add_parser("prune", help="удалить старые терминальные задачи")
    tasks_prune_p.add_argument("--days", type=int, default=None, help="старше скольких дней")
    _add_json_flag(tasks_prune_p)

    # docs: сборка документов из Markdown (HTML/PDF/DOCX)
    docs_p = sub.add_parser("docs", help="документы: сборка из Markdown (HTML/PDF/DOCX)")
    docs_sub = docs_p.add_subparsers(dest="docs_command", metavar="<подкоманда>")
    docs_build_p = docs_sub.add_parser(
        "build", help="собрать документ из Markdown-файла"
    )
    docs_build_p.add_argument(
        "--input", dest="input_path", required=True, help="входной Markdown-файл"
    )
    docs_build_p.add_argument(
        "--out",
        dest="out_path",
        required=True,
        help="путь результата (.html/.pdf/.docx)",
    )
    docs_build_p.add_argument(
        "--format",
        dest="format",
        choices=("html", "pdf", "docx"),
        required=True,
        help="формат результата",
    )
    docs_build_p.add_argument(
        "--template",
        choices=("report", "spec", "guide"),
        default="report",
        help="шаблон оформления (по умолчанию report)",
    )
    docs_build_p.add_argument(
        "--title",
        default=None,
        help="заголовок документа (по умолчанию — имя входного файла)",
    )
    docs_build_p.add_argument("--author", default="", help="автор документа")
    docs_build_p.add_argument(
        "--date", default="", help="дата документа (по умолчанию — сегодня)"
    )
    docs_build_p.add_argument("--version", default="", help="версия документа")
    docs_build_p.add_argument(
        "--lang",
        choices=("ru", "en"),
        default="ru",
        help="язык подписей (по умолчанию ru)",
    )
    _add_json_flag(docs_build_p)
    docs_templates_p = docs_sub.add_parser(
        "templates", help="перечислить шаблоны документов"
    )
    _add_json_flag(docs_templates_p)

    # chat
    chat_p = sub.add_parser("chat", help="интерактивный цикл ходов")
    chat_p.add_argument("--model", help="модель (иначе из конфигурации)")
    chat_p.add_argument("--provider", help="провайдер (иначе из конфигурации)")
    _add_json_flag(chat_p)

    # tui
    tui_p = sub.add_parser("tui", help="терминальный интерфейс (extra tui)")
    tui_p.add_argument("--model", help="модель (иначе из конфигурации)")
    tui_p.add_argument("--provider", help="провайдер (иначе из конфигурации)")
    _add_json_flag(tui_p)

    return parser


def _require_subcommand(value: Optional[str], command: str, options: str) -> str:
    if value:
        return value
    raise CliError(f"укажите подкоманду: {command} {options}", EXIT_USAGE)


def dispatch(args: argparse.Namespace, ctx: Context) -> Result:
    """Вызвать реализацию выбранной команды."""
    command = args.command

    if command == "doctor":
        return commands.doctor(ctx, live=bool(getattr(args, "live", False)))

    if command == "config":
        sub = _require_subcommand(args.config_command, "config", "show")
        if sub == "show":
            return commands.config_show(ctx)
        raise CliError(f"неизвестная подкоманда config {sub!r}", EXIT_USAGE)

    if command == "sessions":
        sub = _require_subcommand(
            args.sessions_command,
            "sessions",
            "list|show <id>|search <запрос>|summary <id>|recall <запрос>|prune",
        )
        if sub == "list":
            return commands.sessions_list(ctx)
        if sub == "show":
            return commands.sessions_show(ctx, args.session_id)
        if sub == "search":
            return commands.sessions_search(ctx, args.query, limit=args.limit)
        if sub == "summary":
            return commands.sessions_summary(
                ctx, args.session_id, refresh=bool(args.refresh)
            )
        if sub == "recall":
            return commands.sessions_recall(
                ctx, " ".join(args.query), limit=args.limit
            )
        if sub == "prune":
            return commands.sessions_prune(ctx, days=args.days)
        raise CliError(f"неизвестная подкоманда sessions {sub!r}", EXIT_USAGE)

    if command == "skills":
        sub = _require_subcommand(
            args.skills_command,
            "skills",
            "list|candidates|promote <id>|curate",
        )
        if sub == "list":
            return commands.skills_list(ctx)
        if sub == "candidates":
            return commands.skills_candidates(
                ctx,
                import_cards=bool(args.import_practices),
                path=args.path,
            )
        if sub == "promote":
            return commands.skills_promote(ctx, args.candidate_id)
        if sub == "curate":
            return commands.skills_curate(ctx, apply=bool(args.apply))
        raise CliError(f"неизвестная подкоманда skills {sub!r}", EXIT_USAGE)

    if command == "providers":
        sub = _require_subcommand(args.providers_command, "providers", "list|health")
        if sub == "list":
            return commands.providers_list(ctx)
        if sub == "health":
            return commands.providers_health(ctx)
        raise CliError(f"неизвестная подкоманда providers {sub!r}", EXIT_USAGE)

    if command == "trace":
        sub = _require_subcommand(
            args.trace_command, "trace", "show <id>|export <id> [--format md|jsonl]"
        )
        if sub == "show":
            return commands.trace_show(
                ctx,
                args.session_id,
                event_type=args.event_type,
                turn_id=getattr(args, "turn_id", None),
            )
        if sub == "export":
            return commands.trace_export(ctx, args.session_id, format=args.format)
        raise CliError(f"неизвестная подкоманда trace {sub!r}", EXIT_USAGE)

    if command == "models":
        sub = _require_subcommand(
            args.models_command, "models", "list|route <промпт>"
        )
        if sub == "list":
            return commands.models_list(ctx)
        if sub == "route":
            return commands.models_route(
                ctx,
                args.prompt,
                tools=bool(args.tools),
                vision=bool(args.vision),
                subagent=bool(args.subagent),
                tokens=args.tokens,
            )
        raise CliError(f"неизвестная подкоманда models {sub!r}", EXIT_USAGE)

    if command == "usage":
        return commands.usage_report(ctx)

    if command == "cron":
        sub = _require_subcommand(args.cron_command, "cron", "list|add|tick")
        if sub == "list":
            return commands.cron_list(ctx)
        if sub == "add":
            return commands.cron_add(
                ctx,
                name=args.name,
                schedule=args.schedule,
                prompt=args.prompt,
                script=args.script,
                no_agent=bool(args.no_agent),
                target=args.target,
            )
        if sub == "tick":
            return commands.cron_tick(ctx)
        raise CliError(f"неизвестная подкоманда cron {sub!r}", EXIT_USAGE)

    if command == "memory":
        sub = _require_subcommand(
            args.memory_command,
            "memory",
            "list|search <запрос>|forget <ключ>|forget --all|forget --source|sources",
        )
        if sub == "list":
            return commands.memory_list(ctx)
        if sub == "search":
            return commands.memory_search(ctx, args.query, limit=args.limit)
        if sub == "sources":
            source_sub = _require_subcommand(
                args.memory_sources_command,
                "memory sources",
                "list|show <id>|note <id> <ключ> <значение>",
            )
            if source_sub == "list":
                return commands.memory_sources_list(ctx, platform=args.platform)
            if source_sub == "show":
                return commands.memory_sources_show(
                    ctx, args.target, platform=args.platform
                )
            if source_sub == "note":
                return commands.memory_sources_note(
                    ctx,
                    args.target,
                    args.key,
                    args.value,
                    platform=args.platform,
                )
            raise CliError(
                f"неизвестная подкоманда memory sources {source_sub!r}", EXIT_USAGE
            )
        if sub == "forget":
            if args.source and args.all:
                raise CliError("--source и --all несовместимы", EXIT_USAGE)
            if args.purge and not args.all:
                raise CliError("--purge используется только с --all", EXIT_USAGE)
            if args.source:
                return commands.memory_forget(
                    ctx,
                    args.key or "",
                    all=False,
                    source=args.source,
                    platform=args.platform,
                )
            if not args.key and not args.all:
                raise CliError("укажите ключ или --all (либо --source)", EXIT_USAGE)
            return commands.memory_forget(
                ctx,
                args.key or "",
                all=bool(args.all),
                purge=bool(args.purge),
            )
        raise CliError(f"неизвестная подкоманда memory {sub!r}", EXIT_USAGE)

    if command == "security":
        sub = _require_subcommand(args.security_command, "security", "show|check <команда>|audit")
        if sub == "show":
            return commands.security_show(ctx)
        if sub == "check":
            return commands.security_check(ctx, args.command_text)
        if sub == "audit":
            return commands.security_audit(ctx, limit=args.limit)
        raise CliError(f"неизвестная подкоманда security {sub!r}", EXIT_USAGE)

    if command == "backup":
        sub = _require_subcommand(
            args.backup_command, "backup", "create|verify|restore"
        )
        if sub == "create":
            return backup_cmd.backup_create(ctx, out=args.out)
        if sub == "verify":
            return backup_cmd.backup_verify(args.path)
        if sub == "restore":
            return backup_cmd.backup_restore(ctx, args.path, to=args.to)
        raise CliError(f"неизвестная подкоманда backup {sub!r}", EXIT_USAGE)

    if command == "checkpoints":
        sub = _require_subcommand(
            args.checkpoints_command,
            "checkpoints",
            "list|create <пути>|restore <id>|prune",
        )
        if sub == "list":
            return commands.checkpoints_list(ctx)
        if sub == "create":
            return commands.checkpoints_create(ctx, args.paths, label=args.label)
        if sub == "restore":
            return commands.checkpoints_restore(
                ctx, args.checkpoint_id, remove_extra=bool(args.remove_extra)
            )
        if sub == "prune":
            return commands.checkpoints_prune(ctx, keep=args.keep)
        raise CliError(f"неизвестная подкоманда checkpoints {sub!r}", EXIT_USAGE)

    if command == "mcp":
        sub = _require_subcommand(args.mcp_command, "mcp", "list|tools <сервер>|call <сервер> <инструмент>")
        if sub == "list":
            return commands.mcp_list(ctx)
        if sub == "tools":
            return commands.mcp_tools(ctx, args.server)
        if sub == "call":
            return commands.mcp_call(ctx, args.server, args.tool, args.args)
        raise CliError(f"неизвестная подкоманда mcp {sub!r}", EXIT_USAGE)

    if command == "turn":
        return commands.turn(
            ctx,
            args.prompt,
            provider=args.provider,
            model=args.model,
            gate=args.gate,
        )

    if command == "gates":
        sub = _require_subcommand(
            args.gates_command, "gates", "list|show <id>|answer <id>"
        )
        if sub == "list":
            return commands.gates_list(ctx, status=args.status, limit=args.limit)
        if sub == "show":
            return commands.gates_show(ctx, args.gate_id)
        if sub == "answer":
            return commands.gates_answer(
                ctx,
                args.gate_id,
                approved=not args.deny,
                note=args.note,
                by=args.by,
            )
        raise CliError(f"неизвестная подкоманда gates {sub!r}", EXIT_USAGE)

    if command == "turns":
        sub = _require_subcommand(
            args.turns_command, "turns", "list|show <id>|resume <id>"
        )
        if sub == "list":
            return commands.turns_list(ctx, status=args.status, limit=args.limit)
        if sub == "show":
            return commands.turns_show(ctx, args.turn_id)
        if sub == "resume":
            return commands.turns_resume(
                ctx,
                args.turn_id,
                approved=not args.deny,
                note=args.note,
                provider=args.provider,
                model=args.model,
            )
        raise CliError(f"неизвестная подкоманда turns {sub!r}", EXIT_USAGE)

    if command == "runs":
        sub = _require_subcommand(args.runs_command, "runs", "list|show <id>|export <id>")
        if sub == "list":
            return commands.runs_list(ctx, status=args.status, limit=args.limit)
        if sub == "show":
            return commands.runs_show(ctx, args.run_id)
        if sub == "export":
            return commands.runs_export(ctx, args.run_id, to=args.to)
        raise CliError(f"неизвестная подкоманда runs {sub!r}", EXIT_USAGE)

    if command == "graph":
        sub = _require_subcommand(
            args.graph_command,
            "graph",
            "validate <файл>|run <файл>|resume <прогон>|show <прогон>",
        )
        if sub == "validate":
            return commands.graph_validate(ctx, args.path)
        if sub == "run":
            return commands.graph_run(ctx, args.path, run_id=args.run_id)
        if sub == "resume":
            return commands.graph_resume(ctx, args.run_id, path=args.path)
        if sub == "show":
            return commands.graph_show(ctx, args.run_id)
        raise CliError(f"неизвестная подкоманда graph {sub!r}", EXIT_USAGE)

    if command == "gateway":
        sub = _require_subcommand(args.gateway_command, "gateway", "run|status")
        if sub == "run":
            return commands.gateway_run(
                ctx,
                once=bool(args.once),
                drain_seconds=args.drain_seconds,
            )
        if sub == "status":
            return commands.gateway_status(ctx)
        raise CliError(f"неизвестная подкоманда gateway {sub!r}", EXIT_USAGE)

    if command == "ocr":
        return commands.ocr_recognize(
            ctx,
            args.file,
            purpose=args.purpose,
            layout=bool(args.layout),
            max_chars=args.max_chars,
        )

    if command == "mail":
        sub = _require_subcommand(
            args.mail_command,
            "mail",
            "accounts|folders|list|search|read <uid>|flag <uid> <флаг>|send",
        )
        if sub == "accounts":
            return mail_cmd.mail_accounts(ctx)
        if sub == "folders":
            return mail_cmd.mail_folders(ctx, account=args.account)
        if sub == "list":
            return mail_cmd.mail_list(
                ctx,
                account=args.account,
                folder=args.folder,
                limit=args.limit,
                unread=bool(args.unread),
            )
        if sub == "search":
            return mail_cmd.mail_search(
                ctx,
                account=args.account,
                folder=args.folder,
                text=args.text,
                from_addr=args.from_addr,
                to_addr=args.to_addr,
                subject=args.subject,
                since=args.since,
                before=args.before,
                unread=bool(args.unread),
                flagged=bool(args.flagged),
                limit=args.limit,
            )
        if sub == "read":
            return mail_cmd.mail_read(
                ctx,
                args.uid,
                account=args.account,
                folder=args.folder,
                max_chars=args.max_chars,
            )
        if sub == "flag":
            return mail_cmd.mail_flag(
                ctx,
                args.uid,
                args.flag,
                account=args.account,
                folder=args.folder,
            )
        if sub == "send":
            return mail_cmd.mail_send(
                ctx,
                to=args.to,
                subject=args.subject,
                text=args.text,
                text_file=args.text_file,
                cc=args.cc,
                bcc=args.bcc,
                attach=args.attach,
                reply_to_uid=args.reply_to_uid,
                folder=args.folder,
                account=args.account,
            )
        raise CliError(f"неизвестная подкоманда mail {sub!r}", EXIT_USAGE)

    if command == "calendar":
        sub = _require_subcommand(
            args.calendar_command,
            "calendar",
            "list|events|today|week|create|update <uid>|delete <uid> --confirm",
        )
        if sub == "list":
            return calendar_cmd.calendar_list(ctx)
        if sub == "events":
            return calendar_cmd.calendar_events(
                ctx,
                calendar=args.calendar,
                date_from=args.date_from,
                date_to=args.date_to,
                query=args.query,
                limit=args.limit,
                full=bool(args.full),
            )
        if sub == "today":
            return calendar_cmd.calendar_today(ctx)
        if sub == "week":
            return calendar_cmd.calendar_week(ctx, days=args.days)
        if sub == "create":
            return calendar_cmd.calendar_create(
                ctx,
                calendar=args.calendar,
                summary=args.summary,
                start=args.start,
                end=args.end,
                all_day=bool(args.all_day),
                description=args.description,
                location=args.location,
                url=args.url,
                rrule=args.rrule,
                reminders=args.reminders,
                uid=args.uid,
            )
        if sub == "update":
            return calendar_cmd.calendar_update(
                ctx,
                args.uid,
                summary=args.summary,
                start=args.start,
                end=args.end,
                all_day=args.all_day,
                description=args.description,
                location=args.location,
                url=args.url,
                rrule=args.rrule,
                reminders=args.reminders,
            )
        if sub == "delete":
            return calendar_cmd.calendar_delete(
                ctx, args.uid, confirm=bool(args.confirm)
            )
        raise CliError(f"неизвестная подкоманда calendar {sub!r}", EXIT_USAGE)

    if command == "voice":
        sub = _require_subcommand(
            args.voice_command,
            "voice",
            "transcribe <аудио>|say <текст> --out <файл>",
        )
        if sub == "transcribe":
            return commands.voice_transcribe(ctx, args.audio)
        if sub == "say":
            return commands.voice_say(ctx, args.text, out=args.out)
        raise CliError(f"неизвестная подкоманда voice {sub!r}", EXIT_USAGE)

    if command == "tasks":
        sub = _require_subcommand(
            args.tasks_command,
            "tasks",
            "add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune",
        )
        if sub == "add":
            return tasks_cmd.tasks_add(
                ctx,
                args.goal,
                task_id=args.task_id,
                title=args.title,
                priority=args.priority,
                needs=args.needs,
                deadline=args.deadline,
                max_attempts=args.max_attempts,
                max_wall_s=args.max_wall_s,
                max_cost=args.max_cost,
                review=args.review,
                acceptance=args.acceptance,
            )
        if sub == "list":
            return tasks_cmd.tasks_list(ctx, status=args.status, limit=args.limit)
        if sub == "show":
            return tasks_cmd.tasks_show(ctx, args.task_id)
        if sub == "run":
            if bool(args.task_id) == bool(args.next_task):
                raise CliError("укажите id задачи или --next", EXIT_USAGE)
            return tasks_cmd.tasks_run(
                ctx,
                args.task_id,
                next_task=bool(args.next_task),
                provider=args.provider,
                model=args.model,
                max_wall_s=args.max_wall_s,
            )
        if sub == "resume":
            return tasks_cmd.tasks_resume(
                ctx,
                args.task_id,
                approved=not args.deny,
                note=args.note,
                provider=args.provider,
                model=args.model,
                max_wall_s=args.max_wall_s,
            )
        if sub == "accept":
            return tasks_cmd.tasks_accept(ctx, args.task_id, note=args.note or None)
        if sub == "reject":
            return tasks_cmd.tasks_reject(
                ctx,
                args.task_id,
                reason=args.reason,
                note=args.note or None,
            )
        if sub == "pause":
            return tasks_cmd.tasks_pause(ctx, args.task_id)
        if sub == "cancel":
            return tasks_cmd.tasks_cancel(ctx, args.task_id, note=args.note or None)
        if sub == "retry":
            return tasks_cmd.tasks_retry(ctx, args.task_id)
        if sub == "recover":
            return tasks_cmd.tasks_recover(ctx)
        if sub == "prune":
            return tasks_cmd.tasks_prune(ctx, days=args.days)
        raise CliError(f"неизвестная подкоманда tasks {sub!r}", EXIT_USAGE)

    if command == "docs":
        sub = _require_subcommand(
            args.docs_command,
            "docs",
            "build --input <файл> --out <путь> --format html|pdf|docx | templates",
        )
        if sub == "build":
            return docs_cmd.docs_build(
                ctx,
                input_path=args.input_path,
                out_path=args.out_path,
                format=args.format,
                template=args.template,
                title=args.title,
                author=args.author,
                date=args.date,
                version=args.version,
                lang=args.lang,
            )
        if sub == "templates":
            return docs_cmd.docs_templates(ctx)
        raise CliError(f"неизвестная подкоманда docs {sub!r}", EXIT_USAGE)

    if command == "chat":
        return commands.chat(ctx, provider=args.provider, model=args.model)

    if command == "tui":
        return commands.tui_command(ctx, provider=args.provider, model=args.model)

    raise CliError(f"неизвестная команда: {command!r}", EXIT_USAGE)


def _emit(result: Result, *, as_json: bool, ctx: Context) -> None:
    """Напечатать результат в выбранном формате."""
    if as_json:
        payload: Any = result.data if result.data is not None else {}
        print(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            file=ctx.stdout,
        )
    elif result.text:
        print(result.text, file=ctx.stdout)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    context: Optional[Context] = None,
) -> int:
    """Точка входа CLI. Возвращает код возврата процесса."""
    configure_stdio()
    parser = build_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # --help/--version
        return int(exc.code or EXIT_OK)
    except CliError as exc:
        # Контекст создаётся только на ошибке разбора: `--version` и `--help`
        # не должны трогать профиль на диске.
        try:
            error_ctx = context if context is not None else commands.make_context()
            error_stream = error_ctx.stderr
        except InvalidProfileError as profile_exc:
            print(f"ошибка: {profile_exc}", file=sys.stderr)
            return EXIT_USAGE
        print(f"ошибка: {exc}", file=error_stream)
        return exc.code

    try:
        ctx = context if context is not None else commands.make_context()
    except InvalidProfileError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.command is None:
        parser.print_help(file=ctx.stdout)
        return EXIT_OK

    try:
        result = dispatch(args, ctx)
    except CliError as exc:
        print(f"ошибка: {exc}", file=ctx.stderr)
        return exc.code
    except ConfigError as exc:
        # Кривая форма секции конфигурации — ошибка пользователя (код 1), а не
        # сбой исполнения: профиль надо исправить, а не «дожать» умолчаниями.
        print(f"ошибка конфигурации: {mask_text(str(exc))}", file=ctx.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("прервано", file=ctx.stderr)
        return EXIT_RUNTIME
    except Exception as exc:  # noqa: BLE001 — ошибка исполнения не должна ронять CLI
        print(f"ошибка исполнения: {exc}", file=ctx.stderr)
        return EXIT_RUNTIME

    _emit(result, as_json=bool(getattr(args, "json", False)), ctx=ctx)
    return int(getattr(result, "code", EXIT_OK) or EXIT_OK)


if __name__ == "__main__":
    raise SystemExit(main())
