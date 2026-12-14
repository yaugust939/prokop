"""Движки речи: OpenAI-совместимый HTTP и локальная команда (argv, без shell).

Два направления:

- **STT** — ``transcribe(audio, filename=...) -> str``;
- **TTS** — ``synthesize(text) -> bytes``.

HTTP-протокол (по плану G1):

- STT: ``POST {url}/audio/transcriptions``, ``multipart/form-data`` с полем
  ``file`` (имя, байты, MIME по расширению), полями ``language``,
  ``response_format=json`` и необязательным ``model``. Ответ —
  JSON ``{"text": "..."}`` (допустим ``text/plain`` как fallback).
- TTS: ``POST {url}/audio/speech``, JSON ``{"input": text,
  "response_format": format}`` + необязательные ``model``/``voice``; ответ —
  байты аудио.

Командный движок запускает argv через ``subprocess.Popen(..., shell=False)``:
плейсхолдеры подставляются в каждый элемент argv, текст TTS идёт на stdin в
UTF-8, временные файлы удаляются в ``finally``, таймаут завершает дерево
процессов через :func:`prokop.backends.execution.kill_tree`. Дочерний процесс
получает только allowlist-окружение (:func:`engine_env`): секреты родителя
(токены провайдеров и голоса) в него не попадают.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

import httpx

from prokop.backends.execution import kill_tree
from prokop.voice.config import (
    DEFAULT_LANGUAGE,
    DEFAULT_TTS_FORMAT,
    SttConfig,
    TtsConfig,
    VoiceConfig,
)
from prokop.voice.errors import VoiceError, VoiceErrorCategory

#: Предел размера файла результата TTS — 50 MiB.
MAX_TTS_OUTPUT_BYTES = 50 * 1024 * 1024

#: MIME аудио по расширению (для поля ``file`` в multipart STT).
MIME_BY_EXTENSION: dict[str, str] = {
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}

#: MIME по умолчанию, если расширение не распознано.
DEFAULT_AUDIO_MIME = "application/octet-stream"

#: Allowlist переменных окружения для дочернего командного движка.
ENGINE_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SystemRoot",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)

#: UTF-8-флаги для Python-команд (как в бэкендах исполнения).
UTF8_ENV: dict[str, str] = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

#: MIME-типы TTS-ответа, которые считаются аудио (или общим бинарным потоком).
_TTS_AUDIO_TYPES = frozenset({"application/ogg", "application/octet-stream"})


@runtime_checkable
class SttEngine(Protocol):
    """Движок распознавания речи."""

    async def transcribe(self, audio: bytes, *, filename: str = "audio.ogg") -> str:
        """Распознать аудио и вернуть непустой текст."""
        ...


@runtime_checkable
class TtsEngine(Protocol):
    """Движок синтеза речи."""

    async def synthesize(self, text: str) -> bytes:
        """Синтезировать текст и вернуть байты аудио."""
        ...


def audio_mime_type(filename: str) -> str:
    """MIME аудио по расширению файла (неизвестное — octet-stream)."""
    return MIME_BY_EXTENSION.get(Path(filename or "").suffix.lower(), DEFAULT_AUDIO_MIME)


def _env_get(
    source: Mapping[str, str],
    name: str,
    *,
    case_insensitive: bool = False,
) -> Optional[str]:
    """Значение переменной окружения (точное или без учёта регистра)."""
    if name in source:
        value = source[name]
        return str(value) if value is not None else None
    if case_insensitive:
        low = name.lower()
        for key, value in source.items():
            if str(key).lower() == low and value is not None:
                return str(value)
    return None


def engine_env(env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Безопасное окружение дочернего командного движка.

    Копируются только переменные из :data:`ENGINE_ENV_ALLOWLIST` (если они
    заданы у родителя) и добавляются UTF-8-флаги. Секреты, ключи и токены
    из окружения родителя в процесс не передаются.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    result: dict[str, str] = {}
    for name in ENGINE_ENV_ALLOWLIST:
        value = _env_get(source, name, case_insensitive=(os.name == "nt"))
        if value is not None:
            result[name] = value
    result.update(UTF8_ENV)
    return result


def _resolve_token(token_env: Optional[str], env: Optional[Mapping[str, str]]) -> Optional[str]:
    """Значение токена из окружения по имени переменной (в ошибку не попадает)."""
    if not token_env:
        return None
    source: Mapping[str, str] = os.environ if env is None else env
    value = _env_get(source, token_env, case_insensitive=(os.name == "nt"))
    if value is None or not value.strip():
        raise VoiceError(
            VoiceErrorCategory.AUTH,
            f"не задана переменная окружения {token_env} (токен хранится только в окружении)",
        )
    return value.strip()


def _http_error_category(status: int) -> VoiceErrorCategory:
    """Категория ошибки по HTTP-статусу OpenAI-совместимого сервера."""
    if status in (401, 403):
        return VoiceErrorCategory.AUTH
    if status in (400, 404, 413, 415, 422):
        return VoiceErrorCategory.INVALID
    if status == 408:
        return VoiceErrorCategory.TIMEOUT
    # 429, 5xx и прочие не-2xx — ошибка движка (не ретраится автоматически).
    return VoiceErrorCategory.ENGINE


class _HttpEngineBase:
    """Общее для HTTP-движков: URL, таймаут, клиент, токен без утечек."""

    prefix = "HTTP"

    def __init__(
        self,
        url: str,
        *,
        timeout: float,
        token_env: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        base = str(url or "").strip().rstrip("/")
        if not base:
            raise VoiceError(
                VoiceErrorCategory.INVALID,
                f"{self.prefix}: не задан url движка",
            )
        self.base_url = base
        self.timeout = float(timeout)
        self._client = client
        self._owns_client = client is None
        # Токен резолвится один раз; в лог/ошибку попадает только имя переменной.
        self._token = _resolve_token(token_env, env)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    def _headers(self) -> dict[str, str]:
        if self._token:
            return {"Authorization": f"Bearer {self._token}"}
        return {}

    async def aclose(self) -> None:
        """Закрыть собственный HTTP-клиент (инжектированный не трогаем)."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _post(
        self,
        url: str,
        *,
        label: str,
        **kwargs: Any,
    ) -> httpx.Response:
        """POST с маппингом сетевых ошибок и не-2xx в ``VoiceError``."""
        try:
            response = await self._http().post(
                url, headers=self._headers(), timeout=self.timeout, **kwargs
            )
        except httpx.TimeoutException:
            raise VoiceError(
                VoiceErrorCategory.TIMEOUT, f"{label}: таймаут запроса"
            ) from None
        except httpx.HTTPError as exc:
            raise VoiceError(
                VoiceErrorCategory.NETWORK,
                f"{label}: сетевая ошибка ({type(exc).__name__})",
            ) from None
        if not 200 <= response.status_code < 300:
            category = _http_error_category(response.status_code)
            raise VoiceError(
                category, f"{label}: HTTP {response.status_code}"
            )
        return response


class HttpSttEngine(_HttpEngineBase):
    """STT через OpenAI-совместимый ``POST {url}/audio/transcriptions``."""

    prefix = "STT"

    def __init__(
        self,
        config: SttConfig,
        *,
        env: Optional[Mapping[str, str]] = None,
        client: Optional[httpx.AsyncClient] = None,
        language: Optional[str] = None,
    ) -> None:
        if not config.url:
            raise VoiceError(VoiceErrorCategory.INVALID, "STT: не задан url")
        super().__init__(
            config.url,
            timeout=config.timeout,
            token_env=config.token_env,
            env=env,
            client=client,
        )
        self.config = config
        self.language = config.language or language or DEFAULT_LANGUAGE

    async def transcribe(self, audio: bytes, *, filename: str = "audio.ogg") -> str:
        """Отправить аудио multipart-формой и вернуть текст ответа."""
        name = filename or "audio.ogg"
        data: dict[str, str] = {
            "language": self.language,
            "response_format": "json",
        }
        if self.config.model:
            data["model"] = self.config.model
        files = {
            "file": (name, bytes(audio), audio_mime_type(name)),
        }
        response = await self._post(
            f"{self.base_url}/audio/transcriptions",
            label="STT",
            data=data,
            files=files,
        )
        content_type = (
            (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()
            raise VoiceError(
                VoiceErrorCategory.ENGINE,
                "STT: в ответе нет непустого поля text",
            )
        if content_type == "text/plain":
            text = response.text.strip()
            if text:
                return text
            raise VoiceError(VoiceErrorCategory.ENGINE, "STT: пустой текстовый ответ")
        raise VoiceError(
            VoiceErrorCategory.ENGINE, "STT: некорректный ответ движка"
        )


class HttpTtsEngine(_HttpEngineBase):
    """TTS через OpenAI-совместимый ``POST {url}/audio/speech``."""

    prefix = "TTS"

    def __init__(
        self,
        config: TtsConfig,
        *,
        env: Optional[Mapping[str, str]] = None,
        client: Optional[httpx.AsyncClient] = None,
        language: Optional[str] = None,
    ) -> None:
        if not config.url:
            raise VoiceError(VoiceErrorCategory.INVALID, "TTS: не задан url")
        super().__init__(
            config.url,
            timeout=config.timeout,
            token_env=config.token_env,
            env=env,
            client=client,
        )
        self.config = config
        self.language = language or DEFAULT_LANGUAGE

    async def synthesize(self, text: str) -> bytes:
        """Отправить JSON-запрос синтеза и вернуть байты аудио."""
        payload: dict[str, Any] = {
            "input": text,
            "response_format": self.config.format or DEFAULT_TTS_FORMAT,
        }
        if self.config.model:
            payload["model"] = self.config.model
        if self.config.voice:
            payload["voice"] = self.config.voice
        response = await self._post(
            f"{self.base_url}/audio/speech",
            label="TTS",
            json=payload,
        )
        content_type = (
            (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        )
        if content_type and not (
            content_type.startswith("audio/") or content_type in _TTS_AUDIO_TYPES
        ):
            raise VoiceError(
                VoiceErrorCategory.ENGINE,
                f"TTS: неожиданный content-type {content_type}",
            )
        data = response.content
        if not data:
            raise VoiceError(VoiceErrorCategory.ENGINE, "TTS: пустой ответ движка")
        return bytes(data)


def _substitute(
    command: list[str],
    replacements: Mapping[str, str],
    *,
    append_if_missing: Optional[tuple[str, str]] = None,
) -> list[str]:
    """Подставить плейсхолдеры в каждый элемент argv (без shell)."""
    argv: list[str] = []
    present = False
    check_placeholder, append_value = (
        append_if_missing if append_if_missing is not None else (None, None)
    )
    for item in command:
        arg = item
        if check_placeholder and check_placeholder in arg:
            present = True
        for placeholder, value in replacements.items():
            if placeholder in arg:
                arg = arg.replace(placeholder, value)
        argv.append(arg)
    if append_value is not None and not present:
        argv.append(append_value)
    return argv


async def _run_command(
    argv: list[str],
    *,
    timeout: float,
    env: Mapping[str, str],
    stdin_text: Optional[str] = None,
) -> tuple[int, str]:
    """Запустить argv без shell; таймаут убивает дерево процессов."""
    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env),
            start_new_session=(os.name != "nt"),
        )
    except OSError as exc:
        raise VoiceError(
            VoiceErrorCategory.UNSUPPORTED,
            f"команда не запущена ({type(exc).__name__})",
        ) from None
    try:
        try:
            out, _err = proc.communicate(input=stdin_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                proc.communicate(timeout=1)
            except Exception:  # noqa: BLE001 — процесс уже убит
                pass
            raise VoiceError(
                VoiceErrorCategory.TIMEOUT, "команда превысила таймаут"
            ) from None
    finally:
        if proc.poll() is None:
            kill_tree(proc)
    code = proc.returncode if proc.returncode is not None else -1
    return code, out or ""


class CommandSttEngine:
    """STT через локальную команду: временный файл + stdout UTF-8."""

    def __init__(
        self,
        config: SttConfig,
        *,
        env: Optional[Mapping[str, str]] = None,
        language: Optional[str] = None,
    ) -> None:
        if not config.command:
            raise VoiceError(VoiceErrorCategory.INVALID, "STT: не задана команда")
        self.config = config
        self.command = [str(item) for item in config.command]
        self.timeout = float(config.timeout)
        self.language = config.language or language or DEFAULT_LANGUAGE
        self.env = engine_env(env)

    async def transcribe(self, audio: bytes, *, filename: str = "audio.ogg") -> str:
        """Записать аудио во временный файл и получить текст из stdout."""
        suffix = Path(filename or "audio.ogg").suffix.lower() or ".ogg"
        fd, tmp_name = tempfile.mkstemp(prefix="prokop-stt-", suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(bytes(audio))
            argv = _substitute(
                self.command,
                {"{input}": tmp_name, "{language}": self.language},
                append_if_missing=("{input}", tmp_name),
            )
            code, out = await _run_command(
                argv, timeout=self.timeout, env=self.env, stdin_text=None
            )
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        if code != 0:
            raise VoiceError(
                VoiceErrorCategory.ENGINE,
                f"STT: команда завершилась с кодом {code}",
            )
        text = (out or "").strip()
        if not text:
            raise VoiceError(VoiceErrorCategory.ENGINE, "STT: пустой вывод команды")
        return text


class CommandTtsEngine:
    """TTS через локальную команду: текст на stdin UTF-8, результат в файле."""

    def __init__(
        self,
        config: TtsConfig,
        *,
        env: Optional[Mapping[str, str]] = None,
        language: Optional[str] = None,
    ) -> None:
        if not config.command:
            raise VoiceError(VoiceErrorCategory.INVALID, "TTS: не задана команда")
        self.config = config
        self.command = [str(item) for item in config.command]
        self.timeout = float(config.timeout)
        self.format = config.format or DEFAULT_TTS_FORMAT
        self.language = language or DEFAULT_LANGUAGE
        self.env = engine_env(env)

    async def synthesize(self, text: str) -> bytes:
        """Передать текст на stdin и прочитать файл ``{output}``."""
        suffix = "." + self.format
        with tempfile.TemporaryDirectory(prefix="prokop-tts-") as tmp_dir:
            output_path = str(Path(tmp_dir) / f"output{suffix}")
            argv = _substitute(
                self.command,
                {"{output}": output_path, "{language}": self.language},
            )
            code, _out = await _run_command(
                argv, timeout=self.timeout, env=self.env, stdin_text=text
            )
            if code != 0:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE,
                    f"TTS: команда завершилась с кодом {code}",
                )
            path = Path(output_path)
            try:
                size = path.stat().st_size
            except OSError:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE,
                    "TTS: команда не создала файл результата",
                ) from None
            if size <= 0:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE, "TTS: пустой файл результата"
                )
            if size > MAX_TTS_OUTPUT_BYTES:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE,
                    "TTS: файл результата превышает допустимый размер",
                )
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE,
                    f"TTS: файл результата не прочитан ({type(exc).__name__})",
                ) from None
            if not data:
                raise VoiceError(
                    VoiceErrorCategory.ENGINE, "TTS: пустой файл результата"
                )
            return data


def build_stt_engine(
    config: SttConfig | VoiceConfig,
    env: Optional[Mapping[str, str]] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> SttEngine:
    """Собрать STT-движок по ``SttConfig`` или ``VoiceConfig``."""
    if isinstance(config, VoiceConfig):
        if config.stt is None:
            raise VoiceError(VoiceErrorCategory.UNSUPPORTED, "STT не настроен")
        stt = config.stt
        default_language = config.language or DEFAULT_LANGUAGE
    elif isinstance(config, SttConfig):
        stt = config
        default_language = stt.language or DEFAULT_LANGUAGE
    else:
        raise VoiceError(
            VoiceErrorCategory.INVALID, "STT: ожидается SttConfig или VoiceConfig"
        )
    language = stt.language or default_language or DEFAULT_LANGUAGE
    engine = (stt.engine or "").strip().lower()
    if engine == "http":
        return HttpSttEngine(stt, env=env, client=client, language=language)
    if engine == "command":
        return CommandSttEngine(stt, env=env, language=language)
    raise VoiceError(
        VoiceErrorCategory.INVALID, f"STT: неизвестный движок {stt.engine!r}"
    )


def build_tts_engine(
    config: TtsConfig | VoiceConfig,
    env: Optional[Mapping[str, str]] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> TtsEngine:
    """Собрать TTS-движок по ``TtsConfig`` или ``VoiceConfig``."""
    if isinstance(config, VoiceConfig):
        if config.tts is None:
            raise VoiceError(VoiceErrorCategory.UNSUPPORTED, "TTS не настроен")
        tts = config.tts
        default_language = config.language or DEFAULT_LANGUAGE
    elif isinstance(config, TtsConfig):
        tts = config
        default_language = DEFAULT_LANGUAGE
    else:
        raise VoiceError(
            VoiceErrorCategory.INVALID, "TTS: ожидается TtsConfig или VoiceConfig"
        )
    engine = (tts.engine or "").strip().lower()
    if engine == "http":
        return HttpTtsEngine(tts, env=env, client=client, language=default_language)
    if engine == "command":
        return CommandTtsEngine(tts, env=env, language=default_language)
    raise VoiceError(
        VoiceErrorCategory.INVALID, f"TTS: неизвестный движок {tts.engine!r}"
    )
