"""Тесты инструмента ``ocr_recognize`` и тулсета ``ocr``.

Сеть не используется: движок подменяется ``_make_engine``, конфиг —
``load_ocr_config``; путь ограничен ``PROKOP_WORKSPACE``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.config import Config, ConfigError
from prokop.ocr import OcrConfig, OcrResult
from prokop.tools import ocr_tool
from prokop.tools.registry import ToolRegistry, reset_registry
from prokop.tools.toolsets import (
    DEFAULT_ENABLED,
    DEFAULT_TOOLSETS,
    TOOL_REGISTRARS,
    build_toolbelt,
    discover_tools,
    resolve_toolset,
)

KEY_ENV = "OCR_TOOL_TEST_KEY"
KEY = "ocr-tool-key-SECRET"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _names(schemas):
    return [schema["function"]["name"] for schema in schemas]


class FakeEngine:
    def __init__(
        self,
        result: Any = None,
        *,
        error: Optional[Exception] = None,
        default_result: bool = True,
    ) -> None:
        if result is None and default_result:
            result = OcrResult(
                text="Текст с картинки",
                pages=("Текст с картинки",),
                purpose="text_recognition",
                page_count=1,
            )
        self.result = result
        self.error = error
        self.calls: list[tuple[bytes, dict[str, Any]]] = []
        self.closed = 0

    async def recognize(self, data: bytes, **kwargs: Any) -> Any:
        self.calls.append((data, dict(kwargs)))
        if self.error is not None:
            raise self.error
        return self.result

    async def aclose(self) -> None:
        self.closed += 1


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(ws))
    monkeypatch.setenv(KEY_ENV, KEY)
    return ws


def patch_config(monkeypatch, cfg: Optional[OcrConfig] = None) -> OcrConfig:
    config = cfg or OcrConfig(
        enabled=True,
        api_key_env=KEY_ENV,
        max_file_bytes=1024,
        max_chars=12000,
        purpose="text_recognition",
    )
    monkeypatch.setattr(ocr_tool, "load_ocr_config", lambda: config)
    return config


def patch_engine(monkeypatch, engine: FakeEngine, calls: Optional[list] = None):
    def maker(cfg: OcrConfig, *, api_key: str, purpose: str, max_chars: int) -> Any:
        if calls is not None:
            calls.append((cfg, api_key, purpose, max_chars))
        return engine

    monkeypatch.setattr(ocr_tool, "_make_engine", maker)


def parse(result: str) -> dict[str, Any]:
    return json.loads(result)


# --- тулсет -----------------------------------------------------------------


def test_ocr_toolset_registered_but_not_default():
    assert "ocr" not in DEFAULT_ENABLED
    toolset = DEFAULT_TOOLSETS["ocr"]
    assert toolset.name == "ocr"
    assert toolset.includes == ["core"]
    assert toolset.tools == ["ocr_recognize"]

    modules = [module for module, _func in TOOL_REGISTRARS]
    assert "prokop.tools.ocr_tool" in modules
    assert modules.index("prokop.tools.ocr_tool") < modules.index(
        "prokop.subagents.tool"
    )

    names = resolve_toolset("ocr")
    assert names == [
        "skills_list",
        "skill_view",
        "skill_manage",
        "ocr_recognize",
    ]

    _, schemas = build_toolbelt(Config())
    assert _names(schemas) == ["skills_list", "skill_view", "skill_manage"]

    config = Config.from_dict({"toolsets": {"enabled": ["core", "ocr"]}})
    _, schemas = build_toolbelt(config)
    assert "ocr_recognize" in _names(schemas)

    # Флаг ocr.enabled не включает набор сам по себе (в отличие от web).
    config = Config.from_dict(
        {"ocr": {"enabled": True}, "toolsets": {"enabled": ["core"]}}
    )
    _, schemas = build_toolbelt(config)
    assert "ocr_recognize" not in _names(schemas)


def test_discover_tools_registers_ocr_recognize():
    reset_registry()
    try:
        registry = discover_tools()
        assert "ocr_recognize" in registry.names()
    finally:
        reset_registry()


def test_register_tools_idempotent_and_schema():
    registry = ToolRegistry()
    ocr_tool.register_tools(registry)
    ocr_tool.register_tools(registry)
    tool = registry.get("ocr_recognize")
    assert tool is not None
    assert tool.toolset == "ocr"
    schema = tool.openai_schema()["function"]
    assert schema["name"] == "ocr_recognize"
    params = schema["parameters"]
    assert params["required"] == ["path"]
    assert set(params["properties"]) == {"path", "purpose", "max_chars"}
    assert params["properties"]["purpose"]["enum"] == [
        "text_recognition",
        "rich_layout_recognition",
    ]


# --- выключенный OCR и конфигурация ----------------------------------------


def test_disabled_ocr_returns_json_error(workspace, monkeypatch):
    (workspace / "photo.png").write_bytes(b"img")
    patch_config(monkeypatch, OcrConfig(enabled=False))
    result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.png")))
    assert result == {"error": "OCR выключен: ocr.enabled: false"}


def test_broken_config_returns_json_error(workspace, monkeypatch):
    (workspace / "photo.png").write_bytes(b"img")

    def boom():
        raise ConfigError("ocr.unknown: неизвестный ключ")

    monkeypatch.setattr(ocr_tool, "load_ocr_config", boom)
    result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.png")))
    assert "ocr.unknown" in result["error"]


def test_missing_key_returns_json_error_with_env_name(workspace, monkeypatch):
    (workspace / "photo.png").write_bytes(b"img")
    patch_config(monkeypatch)
    monkeypatch.delenv(KEY_ENV, raising=False)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)
    result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.png")))
    assert KEY_ENV in result["error"]
    assert "ключ" in result["error"]
    assert engine.calls == []


# --- путь, секреты, размер --------------------------------------------------


def test_path_outside_workspace_rejected(workspace, monkeypatch, tmp_path):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"img")
    patch_config(monkeypatch)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)

    for bad in (
        str(outside),
        "../outside.png",
        "sub/../../outside.png",
        "",
        "photo\x00.png",
    ):
        result = parse(run(ocr_tool.handle_ocr_recognize(path=bad)))
        assert "error" in result
    assert engine.calls == []


def test_missing_file_and_directory_rejected(workspace, monkeypatch):
    patch_config(monkeypatch)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)

    missing = parse(run(ocr_tool.handle_ocr_recognize(path="missing.png")))
    assert "не найден" in missing["error"]

    (workspace / "dir").mkdir()
    directory = parse(run(ocr_tool.handle_ocr_recognize(path="dir")))
    assert "обычным файлом" in directory["error"]
    assert engine.calls == []


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", "id_rsa", "id_rsa.pub", "auth.json", "my_secret.png", "passwd.txt"],
)
def test_secret_files_rejected(workspace, monkeypatch, name):
    (workspace / name).write_bytes(b"img")
    patch_config(monkeypatch)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)
    result = parse(run(ocr_tool.handle_ocr_recognize(path=name)))
    assert "секрет" in result["error"]
    assert engine.calls == []


def test_file_too_large_rejected(workspace, monkeypatch):
    (workspace / "big.png").write_bytes(b"x" * 1025)
    patch_config(monkeypatch)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)
    result = parse(run(ocr_tool.handle_ocr_recognize(path="big.png")))
    assert "лимита OCR" in result["error"]
    assert engine.calls == []


def test_missing_path_argument_returns_error(workspace):
    result = parse(run(ocr_tool.handle_ocr_recognize({})))
    assert "path" in result["error"]
    result = parse(run(ocr_tool.handle_ocr_recognize(args=123)))  # type: ignore[arg-type]
    assert "error" in result


# --- успех и аргументы ------------------------------------------------------


def test_success_returns_json_ok_and_calls_engine(workspace, monkeypatch):
    data = b"image-bytes"
    (workspace / "photo.webp").write_bytes(data)
    patch_config(monkeypatch)
    engine = FakeEngine()
    calls: list = []
    patch_engine(monkeypatch, engine, calls)

    result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.webp")))
    assert result["ok"] is True
    assert result["purpose"] == "text_recognition"
    assert result["page_count"] == 1
    assert result["text"] == "Текст с картинки"
    assert result["pages"] == ["Текст с картинки"]
    assert result["truncated"] is False
    assert engine.calls == [
        (
            data,
            {
                "filename": "photo.webp",
                "content_type": "image/webp",
                "purpose": "text_recognition",
            },
        )
    ]
    assert engine.closed == 1
    assert calls[0][1] == KEY
    assert calls[0][2] == "text_recognition"
    assert calls[0][3] == 12000


def test_args_dict_and_kwargs_forms_and_overrides(workspace, monkeypatch):
    (workspace / "doc.pdf").write_bytes(b"%PDF-data")
    patch_config(monkeypatch)
    engine = FakeEngine(
        OcrResult(
            text="обрезано…",
            pages=("обрезано…",),
            purpose="rich_layout_recognition",
            page_count=3,
            truncated=True,
        )
    )
    calls: list = []
    patch_engine(monkeypatch, engine, calls)

    result = parse(
        run(
            ocr_tool.handle_ocr_recognize(
                {"path": "doc.pdf", "purpose": "rich_layout_recognition", "max_chars": 50}
            )
        )
    )
    assert result["ok"] is True
    assert result["purpose"] == "rich_layout_recognition"
    assert result["truncated"] is True
    assert result["page_count"] == 3
    assert engine.calls[0][1]["content_type"] == "application/pdf"
    assert calls[0][2] == "rich_layout_recognition"
    assert calls[0][3] == 50


def test_truncated_result_pages_are_limited_by_max_chars(workspace, monkeypatch):
    (workspace / "doc.pdf").write_bytes(b"%PDF-data")
    patch_config(monkeypatch)
    pages = ("а" * 500, "б" * 500)
    engine = FakeEngine(
        OcrResult(
            text="а" * 49 + "…",
            pages=pages,
            purpose="text_recognition",
            page_count=2,
            truncated=True,
        )
    )
    patch_engine(monkeypatch, engine)
    result = parse(
        run(ocr_tool.handle_ocr_recognize({"path": "doc.pdf", "max_chars": 50}))
    )
    assert result["ok"] is True
    assert result["truncated"] is True
    joined = "\n\n".join(result["pages"])
    assert len(joined) <= 50
    assert joined.endswith("…")


@pytest.mark.parametrize(
    "payload",
    [
        {"purpose": "bad"},
        {"purpose": 1},
        {"max_chars": 0},
        {"max_chars": 200001},
        {"max_chars": "10"},
        {"max_chars": True},
    ],
)
def test_invalid_arguments_return_json_error(workspace, monkeypatch, payload):
    (workspace / "photo.png").write_bytes(b"img")
    patch_config(monkeypatch)
    engine = FakeEngine()
    patch_engine(monkeypatch, engine)
    body = {"path": "photo.png", **payload}
    result = parse(run(ocr_tool.handle_ocr_recognize(body)))
    assert "error" in result
    assert engine.calls == []


def test_engine_none_returns_json_error(workspace, monkeypatch):
    (workspace / "photo.png").write_bytes(b"img")
    patch_config(monkeypatch)
    engine = FakeEngine(result=None, default_result=False)
    patch_engine(monkeypatch, engine)
    result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.png")))
    assert "OCR не вернул текст" in result["error"]
    assert engine.closed == 1


def test_engine_exception_returns_json_error_without_secrets(
    workspace, monkeypatch, caplog
):
    (workspace / "photo.png").write_bytes(b"img")
    patch_config(monkeypatch)
    engine = FakeEngine(error=RuntimeError(f"boom {KEY}"))
    patch_engine(monkeypatch, engine)
    with caplog.at_level(logging.WARNING):
        result = parse(run(ocr_tool.handle_ocr_recognize(path="photo.png")))
    assert "error" in result
    assert KEY not in result["error"]
    assert KEY not in caplog.text
    assert "RuntimeError" in caplog.text
    assert engine.closed == 1


def test_load_ocr_config_reads_yaml_from_profile(workspace, monkeypatch, tmp_path):
    from prokop import home as home_mod
    from prokop.config import config_path

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "prokop_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    try:
        profile_home = home_mod.home_dir()
        config_path(profile_home).write_text(
            "ocr:\n  enabled: true\n  api_key_env: MY_OCR_KEY\n  max_chars: 500\n",
            encoding="utf-8",
        )
        cfg = ocr_tool.load_ocr_config()
        assert cfg.enabled is True
        assert cfg.api_key_env == "MY_OCR_KEY"
        assert cfg.max_chars == 500
    finally:
        home_mod.reset_cache()


def test_load_ocr_config_missing_yaml_returns_defaults(workspace, monkeypatch, tmp_path):
    from prokop import home as home_mod

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "empty_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    try:
        cfg = ocr_tool.load_ocr_config()
        assert cfg.enabled is False
    finally:
        home_mod.reset_cache()
