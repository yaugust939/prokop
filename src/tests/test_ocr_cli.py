"""Тесты CLI ``prokop ocr``: выключенный OCR, ключ, файл, JSON, режимы.

Сеть не используется: движок подменяется через ``ctx.ocr_engine_factory``.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli.commands import EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.ocr import OcrConfig, OcrResult

KEY_ENV = "OCR_TEST_KEY"
KEY = "ocr-key-SECRET-VALUE"


class FakeOcrEngine:
    def __init__(
        self,
        result: Any = None,
        *,
        error: Optional[Exception] = None,
        default_result: bool = True,
    ) -> None:
        if result is None and default_result:
            result = OcrResult(
                text="Распознанный текст",
                pages=("Распознанный текст",),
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


def make_ctx(
    tmp_path: Path,
    *,
    ocr: Any = None,
    env: Optional[dict[str, str]] = None,
    engine: Any = None,
    factory_calls: Optional[list] = None,
) -> Context:
    def loader(home: Path) -> Config:
        return Config.from_dict({"ocr": ocr if ocr is not None else {}})

    factory = None
    if engine is not None:
        def factory(cfg: OcrConfig, env_map: Any) -> Any:
            if factory_calls is not None:
                factory_calls.append((cfg, env_map))
            return engine

    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        ocr_engine_factory=factory,
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def enabled_ocr(**overrides: Any) -> dict[str, Any]:
    section: dict[str, Any] = {
        "enabled": True,
        "api_key_env": KEY_ENV,
        "max_chars": 12000,
        "max_file_bytes": 1048576,
    }
    section.update(overrides)
    return section


def make_file(tmp_path: Path, name: str = "photo.webp", data: bytes = b"webp-bytes") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


# --- ошибки конфигурации и ключа -------------------------------------------


def test_ocr_disabled_returns_code_1(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr={}, env={KEY_ENV: KEY})
    assert main(["ocr", str(path)], context=ctx) == EXIT_USAGE
    assert "OCR выключен" in err(ctx)
    assert "ocr.enabled: false" in err(ctx)
    assert out(ctx) == ""


def test_ocr_disabled_explicit_false(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr={"enabled": False}, env={KEY_ENV: KEY})
    assert main(["--json", "ocr", str(path)], context=ctx) == EXIT_USAGE
    assert "OCR выключен" in err(ctx)


def test_ocr_broken_section_is_config_error_code_1(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr={"enabled": True, "unknown": 1})
    assert main(["ocr", str(path)], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "ocr.unknown" in err(ctx)


def test_ocr_missing_key_reports_env_name_code_1(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={})
    assert main(["ocr", str(path)], context=ctx) == EXIT_USAGE
    assert KEY_ENV in err(ctx)
    assert "ключ" in err(ctx)
    assert out(ctx) == ""


def test_ocr_missing_file_code_1(tmp_path):
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    missing = tmp_path / "nope.png"
    assert main(["ocr", str(missing)], context=ctx) == EXIT_USAGE
    assert "файл не найден" in err(ctx)


def test_ocr_directory_instead_of_file_code_1(tmp_path):
    directory = tmp_path / "dir"
    directory.mkdir()
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    assert main(["ocr", str(directory)], context=ctx) == EXIT_USAGE
    assert "не является обычным файлом" in err(ctx)


def test_ocr_file_too_large_code_1(tmp_path):
    path = make_file(tmp_path, data=b"x" * 1048577)
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    assert main(["ocr", str(path)], context=ctx) == EXIT_USAGE
    assert "лимита OCR" in err(ctx)


# --- успех ------------------------------------------------------------------


def test_ocr_success_text_output_and_engine_call(tmp_path):
    data = b"webp-bytes-secret"
    path = make_file(tmp_path, "photo.webp", data)
    engine = FakeOcrEngine()
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        ocr=enabled_ocr(purpose="text_recognition"),
        env={KEY_ENV: KEY},
        engine=engine,
        factory_calls=calls,
    )

    assert main(["ocr", str(path)], context=ctx) == EXIT_OK
    assert out(ctx).strip() == "Распознанный текст"
    assert len(engine.calls) == 1
    sent_data, kwargs = engine.calls[0]
    assert sent_data == data
    assert kwargs["filename"] == "photo.webp"
    assert kwargs["content_type"] == "image/webp"
    assert kwargs["purpose"] == "text_recognition"
    assert engine.closed == 1
    assert len(calls) == 1
    effective_cfg, env_map = calls[0]
    assert isinstance(effective_cfg, OcrConfig)
    assert effective_cfg.purpose == "text_recognition"
    assert env_map is ctx.env
    assert KEY not in out(ctx)


def test_ocr_success_json_contract(tmp_path):
    path = make_file(tmp_path, "doc.pdf", b"%PDF")
    result = OcrResult(
        text="Строка 1\n\nСтрока 2",
        pages=("Строка 1", "Строка 2"),
        purpose="text_recognition",
        page_count=2,
        truncated=True,
        id="ocr-9",
    )
    engine = FakeOcrEngine(result)
    ctx = make_ctx(
        tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
    )

    assert main(["ocr", str(path), "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload == {
        "ok": True,
        "purpose": "text_recognition",
        "page_count": 2,
        "text": "Строка 1\n\nСтрока 2",
        "pages": ["Строка 1", "Строка 2"],
        "truncated": True,
    }
    assert "Строка 1" in out(ctx)
    assert engine.calls[0][1]["content_type"] == "application/pdf"
    assert KEY not in out(ctx)


def test_ocr_json_global_flag_before_command(tmp_path):
    path = make_file(tmp_path, "photo.png")
    engine = FakeOcrEngine()
    ctx = make_ctx(
        tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
    )
    assert main(["--json", "ocr", str(path)], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["ok"] is True
    assert engine.calls[0][1]["content_type"] == "image/png"


def test_ocr_layout_flag_sets_rich_layout_purpose(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine()
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        ocr=enabled_ocr(purpose="text_recognition"),
        env={KEY_ENV: KEY},
        engine=engine,
        factory_calls=calls,
    )
    assert main(["ocr", str(path), "--layout"], context=ctx) == EXIT_OK
    assert engine.calls[0][1]["purpose"] == "rich_layout_recognition"
    assert calls[0][0].purpose == "rich_layout_recognition"


def test_ocr_purpose_flag_overrides_config(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine()
    ctx = make_ctx(
        tmp_path,
        ocr=enabled_ocr(purpose="rich_layout_recognition"),
        env={KEY_ENV: KEY},
        engine=engine,
    )
    assert (
        main(["ocr", str(path), "--purpose", "text_recognition"], context=ctx)
        == EXIT_OK
    )
    assert engine.calls[0][1]["purpose"] == "text_recognition"


def test_ocr_invalid_purpose_rejected_by_parser(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    assert (
        main(["ocr", str(path), "--purpose", "bogus"], context=ctx) == EXIT_USAGE
    )
    assert "ошибка" in err(ctx)


def test_ocr_max_chars_override_reaches_engine_config(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine()
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        ocr=enabled_ocr(max_chars=12000),
        env={KEY_ENV: KEY},
        engine=engine,
        factory_calls=calls,
    )
    assert main(["ocr", str(path), "--max-chars", "555"], context=ctx) == EXIT_OK
    assert calls[0][0].max_chars == 555


def test_ocr_invalid_max_chars_code_1(tmp_path):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    assert main(["ocr", str(path), "--max-chars", "0"], context=ctx) == EXIT_USAGE
    assert "max-chars" in err(ctx)


@pytest.mark.parametrize("value", ["1", "199", "200001", "999999"])
def test_ocr_max_chars_outside_bounds_code_1(tmp_path, value):
    path = make_file(tmp_path)
    ctx = make_ctx(tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY})
    assert main(["ocr", str(path), "--max-chars", value], context=ctx) == EXIT_USAGE
    assert "max-chars" in err(ctx)
    assert "200..200000" in err(ctx)


# --- сбой движка ------------------------------------------------------------


def test_ocr_engine_none_gives_json_error_and_code_1(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine(result=None, default_result=False)
    ctx = make_ctx(
        tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
    )
    assert main(["ocr", str(path), "--json"], context=ctx) == EXIT_USAGE
    payload = json.loads(out(ctx))
    assert payload["ok"] is False
    assert "error" in payload and payload["error"]
    assert engine.closed == 1


def test_ocr_engine_none_text_mode_prints_error(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine(result=None, default_result=False)
    ctx = make_ctx(
        tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
    )
    assert main(["ocr", str(path)], context=ctx) == EXIT_USAGE
    assert "OCR не вернул текст" in out(ctx)


def test_ocr_engine_exception_gives_code_1_without_secrets(tmp_path):
    path = make_file(tmp_path)
    engine = FakeOcrEngine(error=RuntimeError(f"boom {KEY}"))
    ctx = make_ctx(
        tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
    )
    assert main(["ocr", str(path), "--json"], context=ctx) == EXIT_USAGE
    payload = json.loads(out(ctx))
    assert payload["ok"] is False
    assert KEY not in out(ctx)
    assert KEY not in err(ctx)
    assert engine.closed == 1


def test_ocr_content_type_mapping_by_extension(tmp_path):
    cases = {
        "a.webp": "image/webp",
        "a.jpg": "image/jpeg",
        "a.jpeg": "image/jpeg",
        "a.png": "image/png",
        "a.pdf": "application/pdf",
        "a.docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "a.bin": "application/octet-stream",
    }
    for name, expected in cases.items():
        path = make_file(tmp_path, name, b"data")
        engine = FakeOcrEngine()
        ctx = make_ctx(
            tmp_path, ocr=enabled_ocr(), env={KEY_ENV: KEY}, engine=engine
        )
        assert main(["ocr", str(path)], context=ctx) == EXIT_OK
        assert engine.calls[0][1]["content_type"] == expected
