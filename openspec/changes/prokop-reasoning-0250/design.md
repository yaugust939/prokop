# Design: prokop-reasoning-0250

## Context

В 0.24.0 `ModelConfig`/`AuxiliaryModelConfig` уже содержали
`reasoning_effort`, `TransportConfig` — поле, `http_transport` — разбор
`reasoning`/`reasoning_content`, но основной путь CLI не передавал параметр,
а вспомогательная vision-модель игнорировала `auxiliary.vision.reasoning_effort`.
Провайдерское поле отправлялось безусловно, без проверки поддержки.

## Goals / Non-Goals

**Goals**

1. Канонические уровни `low|medium|high`, строгая валидация во всех трёх
   местах конфигурации; None/пусто → не отправлять.
2. Сквозная передача: `model.reasoning_effort` → `run_turn_once` →
   `AgentTurn` → `TransportConfig` → `prepare_request`; `auxiliary.vision` →
   `OpenAIVisionDescriber`; суб-агенты — pass-through.
3. Провайдерский контракт `supports_reasoning`/`reasoning_effort_field`/
   `reasoning_effort_values`; fail-safe с warning для неподдерживающих.
4. Приоритет `router.models.<name>.reasoning_effort` над глобальным значением
   при включённом роутере; при None в спеке — глобальное значение.
5. Зафиксировать контракт хранения/редакции reasoning тестами.

**Non-Goals**

- Провайдерские форматы кроме OpenAI-совместимого поля; UI/стриминг
  reasoning; оценка качества на живых моделях.

## Decisions

### D1. Валидация уровней в `config.py`

`REASONING_EFFORTS = ("low", "medium", "high")`;
`normalize_reasoning_effort(value, *, label)` возвращает `None` для
`None`/пустой строки, `strip().lower()` для строки и проверяет membership;
иначе `ConfigError(f"{label}: ...")`. Применяется в `Config.from_dict` для
`model.reasoning_effort`, в `_parse_auxiliary` для
`auxiliary.<slot>.reasoning_effort` и в `routing/config.py` для
`router.models.<name>.reasoning_effort`. Прямые конструкторы dataclass
(`ModelConfig(...)`) нормализацию обходят — штатный путь конфигурации
безопасен.

### D2. Передача в ход и приоритет роутера

`AgentTurn.__init__` получает keyword-only `reasoning_effort: Optional[str] =
None`, сохраняет и передаёт в `TransportConfig` в `_call_model`.
`cli/commands.py::run_turn_once` добавляет `reasoning_effort` в `turn_kwargs`
только если `config.model.reasoning_effort` не None (обратная совместимость
FakeTurn). `RoutedTransport` перед вызовом делает `replace(call_config,
reasoning_effort=spec.reasoning_effort)` если у выбранной модели маршрута
значение задано; если None — оставляет значение из вызова. Суб-агенты
(`build_child_turn`/`SessionRuntime.run_child`) принимают опциональный
`reasoning_effort` и прокидывают его без ломки старых вызовов.

### D3. Провайдерский контракт

`ProviderProfile` получает `supports_reasoning=False`,
`reasoning_effort_field="reasoning_effort"`,
`reasoning_effort_values=("low","medium","high")`; в `__post_init__` поле
trim/непустое/не из reserved-набора (`model/messages/tools/max_tokens/temperature`),
значения нормализуются в tuple lower. Builtin: `openai-compatible`,
`openrouter`, `deepseek`, `gigachat` — `supports_reasoning=True`;
`anthropic-messages` (другой формат) и `ollama` — False.
`ModelTransport.prepare_request`: при `config.reasoning_effort` не None
нормализует значение; если профиль поддерживает и значение допустимо —
пишет `body[profile.reasoning_effort_field] = normalized`; иначе warning
(значение effort + имя профиля, без секретов/тела) и поле не отправляется.
`build_extra_body` применяется после.

### D4. Вспомогательная модель зрения

`OpenAIVisionDescriber.__init__(..., reasoning_effort: Optional[str] = None)`
(keyword-only в конце); пустая строка → None. В `describe` поле
`reasoning_effort` добавляется в payload только при непустом значении, при
None payload прежний. `_build_vision_describer` передаёт
`auxiliary.vision.reasoning_effort` (валидируется `Config.from_dict`).

### D5. Наблюдаемость и редакция

Новых изменений в trace/storage не требуется: `TraceWriter._clean` маскирует
секреты в `response.reasoning` для `full`/`redacted`; `metadata` вырезает
`response`/`reasoning` через `METADATA_DROP_FIELDS`; `redacted` усекает
длинный reasoning (`truncated/len/bytes/sha256/preview`). `store/journal.py`
reasoning не пишет (берёт только content/tool_calls). Поведение закреплено
тестами `test_trace_writer.py` и `test_store_journal.py`.

## Risks / Trade-offs

- Сужение: уровни только `low|medium|high`; `minimal`/иные строки в
  `router.models` теперь дают `ConfigError` (breaking-change для
  нестандартных профилей).
- `supports_reasoning` по умолчанию False: пользовательские entry-point
  плагины без явного флага перестанут получать поле (с warning). Builtin
  OpenAI-совместимые профили включены явно.
- На каждый неподдерживаемый вызов пишется warning (без throttling).
- Прямые конструкторы `ModelConfig`/`AgentTurn` обходят нормализацию.

## Migration Plan

1. Выкатить 0.25.0; при незаданном `reasoning_effort` payload байт-в-байт
   прежний.
2. В профиле с reasoning: указать `model.reasoning_effort: high` (или
   `router.models.<name>.reasoning_effort`); для `auxiliary.vision` —
   `auxiliary.vision.reasoning_effort`.
3. Откат: тег `v0.24.0` / `git revert`.

## Open Questions

- Нужны ли провайдерские адаптеры Anthropic `thinking`/`budget_tokens` и
  расширение списка уровней (`minimal`) под конкретные модели.
- Нужен ли показ/стриминг reasoning оператору и метрика стоимости reasoning.
