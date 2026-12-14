## 1. Требование и ядро верификации (волна 1)

- [x] 1.1 Change `prokop-verify-summary`: proposal, design, tasks и дельта
      `specs/subagents` с требованием «Верификация сводки» (три сценария:
      `off` без изменений, отказ `reviewer` не проходит молча, пропуск по
      бюджету дерева). `openspec/specs/**` не трогается — факт:
      `openspec validate prokop-verify-summary --strict` → valid.
- [x] 1.2 `src/prokop/subagents/verify.py`: режимы `off`/`self`/`reviewer`,
      `normalize_verify_mode` (регистр не важен, мусор → `off`),
      `VerifyVerdict` (`ok`/`issues`/`corrected`), `parse_verdict` (первый `{` …
      последний `}`, терпимый разбор, не разобралось → `None`),
      `build_reviewer_spec` (цель — инструкция, контекст ЗАДАЧА/МАТЕРИАЛ/
      СВОДКА, без инструментов, `purpose="verify"`, `verify="off"`, глубина
      как у проверяемого), `SELF_CHECK_PROMPT`, `REVIEWER_INSTRUCTIONS`,
      `format_verify_block`, `deterministic_precheck` — факт: 57 тестов
      `tests/test_subagents_verify.py`.
- [x] 1.3 `SubagentsConfig.verify` (`off|self|reviewer`, default `off`),
      `verify_model` (default `None`), нормализация в `__post_init__`, разбор и
      запись секции `from_dict`/`to_dict` (оба ключа появляются всегда) —
      факт: `SubagentsConfig().verify == "off"`, `"REVIEWER"` → `reviewer`,
      мусор → `off`; 61 тест `tests/test_subagents_config.py`.

## 2. Подключение к доставке (волна 2)

- [x] 2.1 Насос (`subagents/pump.py`): `format_completion` добавляет
      `format_verify_block`, режим берётся из снимка конфигурации; `off` не
      меняет текст ни на байт — факт: `tests/test_subagents_verify_usage.py`,
      golden `tests/test_subagents_verify_off.py`.
- [x] 2.2 Граф (`graph/runner.py`): блок верификации в отдельном поле
      `NodeResult` (в `to_dict` только при вердикте) и в контексте зависимого
      шага (`context_from`); `status` узла остаётся `done` — факт:
      `tests/test_graph_verify_context.py`.
- [x] 2.3 `reviewer`: порождение `leaf`-ребёнка без инструментов с
      `max_iterations=1` в границах `DelegationTree`; `self`: второй ход того же
      ребёнка с `SELF_CHECK_PROMPT` — факт: `tests/test_subagents_verify_child.py`,
      `tests/test_subagents_verify_engine.py`, `tests/test_subagents_verify_usage.py`.
- [x] 2.4 Пропуск при исчерпании бюджета дерева и по `deterministic_precheck`
      с причиной в журнале; отсутствие блокировки доставки — факт:
      `log_verify_skip` (логгер `prokop.subagents.verify`, оба режима),
      `verify.skipped_reasons` в `verify_stats()` и
      `usage.subagents.verify`, `tests/test_subagents_verify_{child,engine,usage}.py`.
- [x] 2.5 Тесты доставки: `off` байт-в-байт, `self`/`reviewer` reject,
      бюджет/предфильтр, отсутствие смены `status` — факт: 18 тестов в
      `test_subagents_verify_{off,usage}.py` и `test_graph_verify_context.py`.

## 3. Приёмка волны

- [x] 3.1 Полный прогон `python -m pytest tests -q` — не меньше 1571 passed,
      0 failed — факт: **1712 passed**, 1 skipped.
- [x] 3.2 `openspec validate --all --strict` — valid, факт: 26 passed, 0 failed.
- [x] 3.3 Бамп версии до 0.8.0 и запись в CHANGELOG — выполнено T8
      (`pyproject.toml`, `prokop.__version__`, `CHANGELOG.md`, доки).
