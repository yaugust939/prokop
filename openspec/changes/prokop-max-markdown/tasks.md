# Tasks — prokop-max-markdown (0.18.1)

- [x] T1. **Код и тесты (S).** `src/prokop/gateway/max.py`: константа
  `TEXT_FORMAT = "markdown"`, payload `{"text": part, "format": TEXT_FORMAT}`
  в `MaxAdapter.send_text` для каждой части (включая первую с `link`/reply),
  docstring модуля и метода; `split_text`, лимит 4000, `send_media` и команды
  не тронуты. Тесты: `src/tests/test_max_adapter.py` (`format` в
  `test_send_text_success`, на всех частях `test_send_text_splits_long_text`,
  в `test_send_text_reply_only_on_first_part`, полный payload в
  `test_send_text_payload_is_markdown_with_reply`),
  `src/tests/test_gateway_max_groups.py` (`body["format"] == "markdown"` в
  ответе агента в группе, в разбитом ответе и в канале). Проверка:
  `python -m pytest tests/test_max_adapter.py tests/test_gateway_max_groups.py -q`
  (121 passed).

- [x] T2. **Доки и версия (S).** `src/prokop/__init__.py` и
  `src/pyproject.toml` → `0.18.1`; `CHANGELOG.md` — раздел
  `## [0.18.1] - 2026-12-16`; `docs/GUIDE.md` и `README.md` — абзац про
  `format: markdown` в MAX; `docs/EVOLUTION.md` — запись 18.1 / 0.18.1;
  актуальные счётчики тестов в `README.md`, `docs/GUIDE.md`,
  `docs/PRODUCT_SPEC.md`, `docs/FAQ.md`, `docs/PARITY.md` (3906 passed,
  3 skipped, собрано 3909; исторические записи 0.18.0 не менялись).
  Проверка: `python -m pytest tests -q`,
  `python -m compileall -q prokop`,
  `python -m prokop.cli.main --version`,
  `openspec validate --all --strict`, `bench/tests`,
  `python -m bench gate --agent fake,prokop --compare-baseline`.
