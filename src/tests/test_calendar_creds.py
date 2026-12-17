"""Тесты кредов Яндекс.Календаря: загрузка, refresh токена, атомарная запись."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from prokop.calendar.config import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.creds import CredentialsStore

NOW = 1_000_000.0
VALID_TOKEN = "SECRET-ACCESS-TOKEN-123"
VALID_REFRESH = "SECRET-REFRESH-TOKEN-456"
VALID_CLIENT_SECRET = "SECRET-CLIENT-SECRET-789"


def _creds_data(**overrides):
    data = {
        "refresh_token": VALID_REFRESH,
        "client_id": "client-id-1",
        "client_secret": VALID_CLIENT_SECRET,
        "access_token": VALID_TOKEN,
        "expires_at": int(NOW) + 3600,
        "redirect_uri": "https://example.test/callback",
    }
    data.update(overrides)
    return data


def _write_creds(path: Path, data, *, bom: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    path.write_text(text, encoding="utf-8-sig" if bom else "utf-8")
    return path


def _store(path: Path, **kwargs) -> CredentialsStore:
    kwargs.setdefault("now_fn", lambda: NOW)
    return CredentialsStore(path, **kwargs)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _config(**overrides) -> CalendarConfig:
    base = {"enabled": True}
    base.update(overrides)
    return CalendarConfig(**base)


def test_load_valid_with_bom_and_extras(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(home="/h/"), bom=True)
    store = _store(path)
    data = store.load()
    assert data["access_token"] == VALID_TOKEN
    assert data["refresh_token"] == VALID_REFRESH
    assert data["redirect_uri"] == "https://example.test/callback"
    assert data["home"] == "/h/"
    assert store.validate(data) is data
    assert store.validate() is data


def test_load_missing_file(tmp_path: Path):
    store = _store(tmp_path / "missing.json")
    with pytest.raises(CalendarUsageError) as exc_info:
        store.load()
    assert "файл не найден" in str(exc_info.value)


def test_load_bad_json(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", "{not json SECRET")
    with pytest.raises(CalendarUsageError) as exc_info:
        _store(path).load()
    message = str(exc_info.value)
    assert "не удалось разобрать JSON" in message
    assert "SECRET" not in message


@pytest.mark.parametrize("value", [[], "x", 1, None])
def test_load_non_object(tmp_path: Path, value):
    path = _write_creds(tmp_path / "yandex_calendar.json", json.dumps(value))
    with pytest.raises(CalendarUsageError):
        _store(path).load()


@pytest.mark.parametrize(
    "overrides",
    [
        {"refresh_token": ""},
        {"refresh_token": "   "},
        {"refresh_token": 123},
        {"client_id": ""},
        {"client_secret": None},
        {"access_token": None},
        {"access_token": 5},
        {"expires_at": "123"},
        {"expires_at": True},
        {"expires_at": 1.5},
        {"expires_at": -1},
        {"home": 123},
    ],
)
def test_load_validation_errors_without_secret_values(tmp_path: Path, overrides):
    path = _write_creds(
        tmp_path / "yandex_calendar.json", _creds_data(**overrides)
    )
    with pytest.raises(CalendarUsageError) as exc_info:
        _store(path).load()
    message = str(exc_info.value)
    assert "yandex_calendar.json:" in message
    assert VALID_TOKEN not in message
    assert VALID_REFRESH not in message
    assert VALID_CLIENT_SECRET not in message


def test_expires_at_zero_allowed(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))
    assert _store(path).load()["expires_at"] == 0


def test_token_valid_no_http(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data())
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    store = _store(path)
    with _client(handler) as client:
        token = store.token(http_client=client, config=_config())
    assert token == VALID_TOKEN
    assert calls == []


def test_token_expired_triggers_refresh_and_atomic_write(tmp_path: Path):
    path = _write_creds(
        tmp_path / "yandex_calendar.json",
        _creds_data(expires_at=int(NOW) + 100),
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert str(request.url) == "https://oauth.yandex.ru/token"
        assert request.method == "POST"
        form = parse_qs(request.content.decode("utf-8"))
        assert form["grant_type"] == ["refresh_token"]
        assert form["refresh_token"] == [VALID_REFRESH]
        assert form["client_id"] == ["client-id-1"]
        assert form["client_secret"] == [VALID_CLIENT_SECRET]
        return httpx.Response(
            200,
            json={"access_token": "NEW-ACCESS", "expires_in": 7200},
        )

    store = _store(path)
    with _client(handler) as client:
        token = store.token(http_client=client, config=_config())
    assert token == "NEW-ACCESS"
    assert len(requests) == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "NEW-ACCESS"
    # старый refresh_token сохраняется, если нового нет
    assert saved["refresh_token"] == VALID_REFRESH
    assert saved["expires_at"] == int(NOW + 7200)
    assert saved["redirect_uri"] == "https://example.test/callback"
    assert saved["client_secret"] == VALID_CLIENT_SECRET
    assert list(tmp_path.glob("*.tmp")) == []


def test_token_refresh_saves_new_refresh_token(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "NEW-ACCESS",
                "refresh_token": "NEW-REFRESH",
                "expires_in": 100,
            },
        )

    store = _store(path)
    with _client(handler) as client:
        store.token(http_client=client, config=_config())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "NEW-REFRESH"
    assert saved["access_token"] == "NEW-ACCESS"
    assert saved["expires_at"] == int(NOW + 100)


def test_token_force_refreshes_even_if_valid(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data())
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"access_token": "FORCED", "expires_in": 60})

    store = _store(path)
    with _client(handler) as client:
        token = store.token(True, http_client=client, config=_config())
    assert token == "FORCED"
    assert len(calls) == 1


@pytest.mark.parametrize("status", [400, 401])
def test_token_rejected_usage_error(tmp_path: Path, status: int):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "invalid_grant", "hint": VALID_REFRESH})

    store = _store(path)
    with _client(handler) as client:
        with pytest.raises(CalendarUsageError) as exc_info:
            store.token(http_client=client, config=_config())
    message = str(exc_info.value)
    assert message == (
        "Yandex OAuth: refresh_token отклонён, нужна повторная авторизация"
    )
    assert VALID_REFRESH not in message
    assert VALID_TOKEN not in message


@pytest.mark.parametrize("status", [403, 500, 502])
def test_token_other_http_status(tmp_path: Path, status: int):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="body-with-secret " + VALID_REFRESH)

    store = _store(path)
    with _client(handler) as client:
        with pytest.raises(CalendarRuntimeError) as exc_info:
            store.token(http_client=client, config=_config())
    message = str(exc_info.value)
    assert message == f"Yandex OAuth refresh: HTTP {status}"
    assert VALID_REFRESH not in message


def test_token_network_error(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom " + VALID_CLIENT_SECRET, request=request)

    store = _store(path)
    with _client(handler) as client:
        with pytest.raises(CalendarRuntimeError) as exc_info:
            store.token(http_client=client, config=_config())
    message = str(exc_info.value)
    assert message.startswith("Yandex OAuth refresh:")
    assert VALID_CLIENT_SECRET not in message


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"access_token": ""},
        {"access_token": 5},
        {"access_token": "X", "expires_in": "bad"},
    ],
)
def test_token_bad_200_payload(tmp_path: Path, payload):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    store = _store(path)
    with _client(handler) as client:
        with pytest.raises(CalendarRuntimeError):
            store.token(http_client=client, config=_config())


def test_token_uses_lock_factory_with_lock_path(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))
    lock_paths: list[Path] = []

    class FakeLock:
        def __init__(self, lock_path):
            lock_paths.append(Path(lock_path))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "NEW", "expires_in": 60})

    store = _store(path, lock_factory=FakeLock)
    with _client(handler) as client:
        store.token(http_client=client, config=_config())
    assert lock_paths == [Path(str(path) + ".lock")]


def test_update_home_atomic_preserves_extras(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data())
    store = _store(path)
    store.update_home("/calends/1/")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["home"] == "/calends/1/"
    assert saved["refresh_token"] == VALID_REFRESH
    assert saved["redirect_uri"] == "https://example.test/callback"
    assert list(tmp_path.glob("*.tmp")) == []
    with pytest.raises(CalendarUsageError):
        store.update_home("")
    with pytest.raises(CalendarUsageError):
        store.update_home(None)


def test_scrubber_hides_all_secrets(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data())
    scrub = _store(path).scrubber()
    text = f"prefix|{VALID_TOKEN}|{VALID_REFRESH}|{VALID_CLIENT_SECRET}|suffix"
    scrubbed = scrub(text)
    assert VALID_TOKEN not in scrubbed
    assert VALID_REFRESH not in scrubbed
    assert VALID_CLIENT_SECRET not in scrubbed
    assert "***" in scrubbed
    assert "prefix" in scrubbed
    assert "suffix" in scrubbed


def test_token_does_not_write_tmp_on_failure(tmp_path: Path):
    path = _write_creds(tmp_path / "yandex_calendar.json", _creds_data(expires_at=0))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    store = _store(path)
    before = path.read_text(encoding="utf-8")
    with _client(handler) as client:
        with pytest.raises(CalendarRuntimeError):
            store.token(http_client=client, config=_config())
    assert path.read_text(encoding="utf-8") == before
    assert list(tmp_path.glob("*.tmp")) == []
