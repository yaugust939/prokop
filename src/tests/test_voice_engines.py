"""Тесты движков речи: HTTP (OpenAI-совместимый) и command (argv без shell).

Сети нет: HTTP проверяется через ``httpx.MockTransport``, command — через
временные python-скрипты в ``tmp_path``. Проверяются форма запроса
(multipart/JSON), токен из окружения, категории ошибок, отсутствие shell-
инъекций, allowlist окружения, таймаут и удаление временных файлов.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

import httpx
import pytest

from prokop.voice import (
    MAX_TTS_OUTPUT_BYTES,
    CommandSttEngine,
    CommandTtsEngine,
    HttpSttEngine,
    HttpTtsEngine,
    SttConfig,
    SttEngine,
    TtsConfig,
    TtsEngine,
    VoiceConfig,
    VoiceError,
    VoiceErrorCategory,
    audio_mime_type,
    build_stt_engine,
    build_tts_engine,
    engine_env,
)

SECRET = "sk-voice-secret-token-value"


def run(coro):
    return asyncio.run(coro)


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make_client(handler):
    recorder = Recorder(handler)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return client, recorder


def http_stt_config(**extra) -> SttConfig:
    base = {
        "engine": "http",
        "url": "http://127.0.0.1:8080",
        "timeout": 5,
    }
    base.update(extra)
    return SttConfig(**base)


def http_tts_config(**extra) -> TtsConfig:
    base = {
        "engine": "http",
        "url": "http://127.0.0.1:8080",
        "timeout": 5,
    }
    base.update(extra)
    return TtsConfig(**base)


# --- MIME и окружение ------------------------------------------------------


def test_audio_mime_type_mapping():
    assert audio_mime_type("voice.wav") == "audio/wav"
    assert audio_mime_type("voice.WAV") == "audio/wav"
    assert audio_mime_type("voice.ogg") == "audio/ogg"
    assert audio_mime_type("voice.oga") == "audio/ogg"
    assert audio_mime_type("voice.opus") == "audio/ogg"
    assert audio_mime_type("voice.mp3") == "audio/mpeg"
    assert audio_mime_type("voice.m4a") == "audio/mp4"
    assert audio_mime_type("voice.flac") == "audio/flac"
    assert audio_mime_type("voice.aac") == "application/octet-stream"
    assert audio_mime_type("noext") == "application/octet-stream"


def test_engine_env_allowlist_excludes_secrets():
    env = engine_env(
        {
            "PATH": "/usr/bin",
            "SystemRoot": r"C:\Windows",
            "LANG": "ru_RU.UTF-8",
            "PROKOP_STT_TOKEN": SECRET,
            "OPENAI_API_KEY": SECRET,
            "MY_SECRET": "nope",
        }
    )
    assert env["PATH"] == "/usr/bin"
    assert env["SystemRoot"] == r"C:\Windows"
    assert env["LANG"] == "ru_RU.UTF-8"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "PROKOP_STT_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert "MY_SECRET" not in env
    assert SECRET not in json.dumps(env)
    assert MAX_TTS_OUTPUT_BYTES == 50 * 1024 * 1024


# --- HTTP STT --------------------------------------------------------------


def test_http_stt_multipart_request_and_auth():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["headers"] = dict(request.headers)
        seen["body"] = request.content
        return httpx.Response(
            200,
            json={"text": "  привет  "},
            headers={"content-type": "application/json"},
        )

    client, recorder = make_client(handler)
    config = http_stt_config(
        url="http://127.0.0.1:8080/",
        token_env="STT_TOKEN",
        language="en",
        model="whisper-1",
    )
    engine = build_stt_engine(config, {"STT_TOKEN": SECRET}, client=client)
    assert isinstance(engine, HttpSttEngine)
    assert isinstance(engine, SttEngine)
    text = run(engine.transcribe(b"ID3-audio-bytes", filename="voice.mp3"))
    assert text == "привет"
    assert seen["url"] == "http://127.0.0.1:8080/audio/transcriptions"
    assert seen["method"] == "POST"
    assert seen["headers"]["authorization"] == f"Bearer {SECRET}"
    assert seen["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    body = seen["body"]
    assert b'name="file"' in body
    assert b'filename="voice.mp3"' in body
    assert b"Content-Type: audio/mpeg" in body
    assert b"ID3-audio-bytes" in body
    assert b'name="language"' in body and b"\r\n\r\nen\r\n" in body
    assert b'name="response_format"' in body and b"\r\n\r\njson\r\n" in body
    assert b'name="model"' in body and b"\r\n\r\nwhisper-1\r\n" in body
    assert len(recorder.requests) == 1


def test_http_stt_language_falls_back_to_voice_config_and_no_token_header():
    bodies: list[bytes] = []
    headers_seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        headers_seen.append(dict(request.headers))
        return httpx.Response(200, json={"text": "ок"})

    client, _ = make_client(handler)
    voice = VoiceConfig(
        enabled=True,
        language="ru",
        stt=SttConfig(engine="http", url="http://127.0.0.1:8080"),
    )
    engine = build_stt_engine(voice, {}, client=client)
    assert run(engine.transcribe(b"a", filename="a.ogg")) == "ок"
    assert b'name="language"' in bodies[0] and b"\r\n\r\nru\r\n" in bodies[0]
    assert "authorization" not in headers_seen[0]
    assert b'name="model"' not in bodies[0]


def test_http_stt_text_plain_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="распознано как текст",
            headers={"content-type": "text/plain; charset=utf-8"},
        )

    client, _ = make_client(handler)
    engine = build_stt_engine(http_stt_config(), {}, client=client)
    assert run(engine.transcribe(b"a")) == "распознано как текст"


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, VoiceErrorCategory.AUTH),
        (403, VoiceErrorCategory.AUTH),
        (400, VoiceErrorCategory.INVALID),
        (404, VoiceErrorCategory.INVALID),
        (413, VoiceErrorCategory.INVALID),
        (415, VoiceErrorCategory.INVALID),
        (422, VoiceErrorCategory.INVALID),
        (408, VoiceErrorCategory.TIMEOUT),
        (429, VoiceErrorCategory.ENGINE),
        (500, VoiceErrorCategory.ENGINE),
        (503, VoiceErrorCategory.ENGINE),
    ],
)
def test_http_stt_error_status_mapping(status, category, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": SECRET})

    client, _ = make_client(handler)
    config = http_stt_config(token_env="STT_TOKEN")
    engine = build_stt_engine(config, {"STT_TOKEN": SECRET}, client=client)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(VoiceError) as excinfo:
            run(engine.transcribe(b"a"))
    assert excinfo.value.category is category
    assert SECRET not in str(excinfo.value)
    assert SECRET not in caplog.text


def test_http_stt_timeout_and_network_exceptions(caplog):
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def network_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    for handler, category in (
        (timeout_handler, VoiceErrorCategory.TIMEOUT),
        (network_handler, VoiceErrorCategory.NETWORK),
    ):
        client, _ = make_client(handler)
        config = http_stt_config(token_env="STT_TOKEN")
        engine = build_stt_engine(config, {"STT_TOKEN": SECRET}, client=client)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(VoiceError) as excinfo:
                run(engine.transcribe(b"a"))
        assert excinfo.value.category is category
        assert SECRET not in str(excinfo.value)
        assert SECRET not in caplog.text


def test_http_stt_bad_json_and_missing_text_are_engine_errors():
    cases = [
        (b"not-json", {"content-type": "application/json"}),
        (b'{"foo": 1}', {"content-type": "application/json"}),
        (b'{"text": "   "}', {"content-type": "application/json"}),
        (b'[1, 2]', {"content-type": "application/json"}),
        (b"", {"content-type": "text/plain"}),
    ]
    for content, headers in cases:
        client, _ = make_client(
            lambda request, content=content, headers=headers: httpx.Response(
                200, content=content, headers=headers
            )
        )
        engine = build_stt_engine(http_stt_config(), {}, client=client)
        with pytest.raises(VoiceError) as excinfo:
            run(engine.transcribe(b"a"))
        assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_http_stt_missing_token_env_raises_auth_without_value():
    client, _ = make_client(lambda request: httpx.Response(200, json={"text": "x"}))
    config = http_stt_config(token_env="MISSING_STT_TOKEN_VAR")
    with pytest.raises(VoiceError) as excinfo:
        build_stt_engine(config, {}, client=client)
    assert excinfo.value.category is VoiceErrorCategory.AUTH
    assert "MISSING_STT_TOKEN_VAR" in str(excinfo.value)
    assert SECRET not in str(excinfo.value)


# --- HTTP TTS --------------------------------------------------------------


def test_http_tts_json_request_and_audio_response():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["headers"] = dict(request.headers)
        seen["json"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            content=b"RIFF-audio",
            headers={"content-type": "audio/mpeg"},
        )

    client, _ = make_client(handler)
    config = http_tts_config(
        url="http://127.0.0.1:9000/",
        token_env="TTS_TOKEN",
        format="mp3",
        model="tts-1",
        voice="alloy",
    )
    engine = build_tts_engine(config, {"TTS_TOKEN": SECRET}, client=client)
    assert isinstance(engine, HttpTtsEngine)
    assert isinstance(engine, TtsEngine)
    audio = run(engine.synthesize("Привет, мир!"))
    assert audio == b"RIFF-audio"
    assert seen["url"] == "http://127.0.0.1:9000/audio/speech"
    assert seen["method"] == "POST"
    assert seen["headers"]["authorization"] == f"Bearer {SECRET}"
    assert seen["headers"]["content-type"].startswith("application/json")
    assert seen["json"] == {
        "input": "Привет, мир!",
        "response_format": "mp3",
        "model": "tts-1",
        "voice": "alloy",
    }


def test_http_tts_minimal_json_omits_optional_fields():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200, content=b"OggS", headers={"content-type": "application/ogg"}
        )

    client, _ = make_client(handler)
    engine = build_tts_engine(http_tts_config(), {}, client=client)
    assert run(engine.synthesize("привет")) == b"OggS"
    assert seen[0] == {"input": "привет", "response_format": "wav"}


@pytest.mark.parametrize(
    "content_type",
    ["audio/wav", "audio/mpeg", "audio/ogg", "application/ogg", "application/octet-stream", ""],
)
def test_http_tts_accepts_audio_and_generic_content_types(content_type):
    headers = {"content-type": content_type} if content_type else {}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"AUDIO", headers=headers)

    client, _ = make_client(handler)
    engine = build_tts_engine(http_tts_config(), {}, client=client)
    assert run(engine.synthesize("x")) == b"AUDIO"


@pytest.mark.parametrize(
    "content_type",
    ["text/html", "application/json", "text/plain"],
)
def test_http_tts_rejects_non_audio_content_type(content_type):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>", headers={"content-type": content_type})

    client, _ = make_client(handler)
    engine = build_tts_engine(http_tts_config(), {}, client=client)
    with pytest.raises(VoiceError) as excinfo:
        run(engine.synthesize("x"))
    assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_http_tts_empty_body_is_engine_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"", headers={"content-type": "audio/wav"})

    client, _ = make_client(handler)
    engine = build_tts_engine(http_tts_config(), {}, client=client)
    with pytest.raises(VoiceError) as excinfo:
        run(engine.synthesize("x"))
    assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_http_tts_status_timeout_and_network_mapping():
    def status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": SECRET})

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def network_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    for handler, category in (
        (status_handler, VoiceErrorCategory.AUTH),
        (timeout_handler, VoiceErrorCategory.TIMEOUT),
        (network_handler, VoiceErrorCategory.NETWORK),
    ):
        client, _ = make_client(handler)
        config = http_tts_config(token_env="TTS_TOKEN")
        engine = build_tts_engine(config, {"TTS_TOKEN": SECRET}, client=client)
        with pytest.raises(VoiceError) as excinfo:
            run(engine.synthesize("x"))
        assert excinfo.value.category is category
        assert SECRET not in str(excinfo.value)


# --- Command engine helpers ------------------------------------------------


def write_script(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def stt_config(command: list[str], **extra) -> SttConfig:
    return SttConfig(
        engine="command",
        command=command,
        timeout=extra.pop("timeout", 10),
        **extra,
    )


def tts_config(command: list[str], **extra) -> TtsConfig:
    return TtsConfig(
        engine="command",
        command=command,
        timeout=extra.pop("timeout", 10),
        **extra,
    )


# --- Command STT -----------------------------------------------------------


def test_command_stt_placeholders_russian_text_and_injections(tmp_path):
    record = tmp_path / "record.json"
    script = write_script(
        tmp_path,
        "stt_ok.py",
        "import json, pathlib, sys\n"
        "record = pathlib.Path(sys.argv[1])\n"
        "payload = sys.argv[2:]\n"
        "data = pathlib.Path(payload[1]).read_bytes()\n"
        "record.write_text(json.dumps({'payload': payload, 'data': data.decode('utf-8')}, ensure_ascii=False), encoding='utf-8')\n"
        "print('  распознано по-русски  ')\n",
    )
    dangerous = [";", "$(echo INJECTED)", "a b", '"q"']
    command = [
        sys.executable,
        str(script),
        str(record),
        "{language}",
        "{input}",
        *dangerous,
    ]
    engine = build_stt_engine(
        stt_config(command, language="ru"), {}, client=None
    )
    assert isinstance(engine, CommandSttEngine)
    text = run(engine.transcribe(b"audio-bytes", filename="voice.oga"))
    assert text == "распознано по-русски"

    payload = json.loads(record.read_text(encoding="utf-8"))
    args = payload["payload"]
    assert payload["data"] == "audio-bytes"
    assert args[0] == "ru"
    assert args[1].endswith(".oga")
    assert args[2:] == dangerous
    assert not Path(args[1]).exists()
    assert not (tmp_path / "INJECTED").exists()


def test_command_stt_without_input_placeholder_appends_path_last(tmp_path):
    record = tmp_path / "record.json"
    script = write_script(
        tmp_path,
        "stt_argv.py",
        "import json, pathlib, sys\n"
        "payload = sys.argv[2:]\n"
        "data = pathlib.Path(payload[-1]).read_bytes()\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'payload': payload, 'data': data.decode('utf-8')}, ensure_ascii=False), encoding='utf-8')\n"
        "print('ок')\n",
    )
    command = [sys.executable, str(script), str(record), "{language}"]
    engine = build_stt_engine(stt_config(command, language="en"), {})
    text = run(engine.transcribe(b"abc", filename="voice.wav"))
    assert text == "ок"
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["payload"][0] == "en"
    assert payload["payload"][1].endswith(".wav")
    assert payload["data"] == "abc"
    assert not Path(payload["payload"][1]).exists()


def test_command_stt_language_falls_back_to_voice_config(tmp_path):
    record = tmp_path / "record.json"
    script = write_script(
        tmp_path,
        "stt_lang.py",
        "import json, pathlib, sys\n"
        "payload = sys.argv[2:]\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')\n"
        "print('ok')\n",
    )
    command = [sys.executable, str(script), str(record), "{language}", "{input}"]
    voice = VoiceConfig(
        enabled=True,
        language="ru",
        stt=SttConfig(engine="command", command=command, timeout=10),
    )
    engine = build_stt_engine(voice, {})
    assert run(engine.transcribe(b"a")) == "ok"
    assert json.loads(record.read_text(encoding="utf-8"))[0] == "ru"


def test_command_stt_nonzero_exit_and_empty_stdout_are_engine(tmp_path):
    fail = write_script(tmp_path, "fail.py", "import sys\nprint('частично')\nsys.exit(3)\n")
    empty = write_script(tmp_path, "empty.py", "print('   ')\n")
    for script in (fail, empty):
        engine = build_stt_engine(
            stt_config([sys.executable, str(script), "{input}"]), {}
        )
        with pytest.raises(VoiceError) as excinfo:
            run(engine.transcribe(b"a"))
        assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_command_stt_missing_binary_is_unsupported():
    engine = build_stt_engine(
        stt_config(["prokop-no-such-binary-xyz", "{input}"]), {}
    )
    with pytest.raises(VoiceError) as excinfo:
        run(engine.transcribe(b"a"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED


def test_command_stt_timeout_is_fast_and_timeout_category(tmp_path):
    script = write_script(tmp_path, "sleep.py", "import time\ntime.sleep(30)\n")
    engine = build_stt_engine(
        stt_config([sys.executable, str(script), "{input}"], timeout=0.3), {}
    )
    started = time.monotonic()
    with pytest.raises(VoiceError) as excinfo:
        run(engine.transcribe(b"a"))
    elapsed = time.monotonic() - started
    assert excinfo.value.category is VoiceErrorCategory.TIMEOUT
    assert elapsed < 5.0


def test_command_stt_env_allowlist_blocks_parent_secret(tmp_path):
    record = tmp_path / "record.json"
    script = write_script(
        tmp_path,
        "stt_env.py",
        "import json, os, pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({\n"
        "  'secret_present': 'PROKOP_TEST_SECRET' in os.environ,\n"
        "  'secret_value': os.environ.get('PROKOP_TEST_SECRET'),\n"
        "  'pythonutf8': os.environ.get('PYTHONUTF8'),\n"
        "  'pythonioencoding': os.environ.get('PYTHONIOENCODING'),\n"
        "  'lang': os.environ.get('LANG'),\n"
        "}, ensure_ascii=False), encoding='utf-8')\n"
        "print('env-ok')\n",
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SystemRoot": os.environ.get("SystemRoot", ""),
        "LANG": "ru_RU.UTF-8",
        "PROKOP_TEST_SECRET": SECRET,
    }
    engine = build_stt_engine(
        stt_config([sys.executable, str(script), str(record), "{input}"]), env
    )
    assert run(engine.transcribe(b"a")) == "env-ok"
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["secret_present"] is False
    assert data["secret_value"] is None
    assert data["pythonutf8"] == "1"
    assert data["pythonioencoding"] == "utf-8"
    assert data["lang"] == "ru_RU.UTF-8"


# --- Command TTS -----------------------------------------------------------


def test_command_tts_stdin_utf8_output_placeholder_and_cleanup(tmp_path):
    record = tmp_path / "record.json"
    script = write_script(
        tmp_path,
        "tts_ok.py",
        "import json, pathlib, sys\n"
        "payload = sys.argv[2:]\n"
        "text = sys.stdin.read()\n"
        "output = pathlib.Path(payload[1])\n"
        "output.write_bytes(b'RIFF' + text.encode('utf-8'))\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'payload': payload, 'text': text}, ensure_ascii=False), encoding='utf-8')\n",
    )
    command = [
        sys.executable,
        str(script),
        str(record),
        "{language}",
        "{output}",
    ]
    voice = VoiceConfig(
        enabled=True,
        language="ru",
        tts=TtsConfig(
            engine="command",
            command=command,
            timeout=10,
            format="wav",
            model="ignored-by-command",
            voice="ignored-by-command",
        ),
    )
    engine = build_tts_engine(voice, {})
    assert isinstance(engine, CommandTtsEngine)
    text = "Привет, мир! Ёжик"
    audio = run(engine.synthesize(text))
    assert audio == b"RIFF" + text.encode("utf-8")
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["text"] == text
    assert data["payload"][0] == "ru"
    assert data["payload"][1].endswith(".wav")
    assert not Path(data["payload"][1]).exists()


def test_command_tts_nonzero_exit_empty_and_missing_output_are_engine(tmp_path):
    fail = write_script(
        tmp_path,
        "tts_fail.py",
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'x')\n"
        "sys.exit(2)\n",
    )
    empty = write_script(
        tmp_path,
        "tts_empty.py",
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'')\n",
    )
    missing = write_script(tmp_path, "tts_missing.py", "print('ничего')\n")
    for script in (fail, empty, missing):
        engine = build_tts_engine(
            tts_config([sys.executable, str(script), "{output}"], format="wav"), {}
        )
        with pytest.raises(VoiceError) as excinfo:
            run(engine.synthesize("привет"))
        assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_command_tts_oversized_output_is_engine(tmp_path, monkeypatch):
    script = write_script(
        tmp_path,
        "tts_big.py",
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'0123456789')\n",
    )
    monkeypatch.setattr("prokop.voice.engines.MAX_TTS_OUTPUT_BYTES", 4)
    engine = build_tts_engine(
        tts_config([sys.executable, str(script), "{output}"], format="wav"), {}
    )
    with pytest.raises(VoiceError) as excinfo:
        run(engine.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_command_tts_timeout_and_missing_binary(tmp_path):
    sleep = write_script(tmp_path, "tts_sleep.py", "import time\ntime.sleep(30)\n")
    engine = build_tts_engine(
        tts_config([sys.executable, str(sleep), "{output}"], timeout=0.3), {}
    )
    started = time.monotonic()
    with pytest.raises(VoiceError) as excinfo:
        run(engine.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.TIMEOUT
    assert time.monotonic() - started < 5.0

    missing = build_tts_engine(
        tts_config(["prokop-no-such-binary-xyz", "{output}"]), {}
    )
    with pytest.raises(VoiceError) as excinfo:
        run(missing.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
