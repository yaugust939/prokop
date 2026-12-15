"""Тесты пула ключей (``prokop.providers.keypool``): ротация, кулдауны, секреты."""

from __future__ import annotations

import logging

from prokop.providers.config import ProviderSettings
from prokop.providers.errors import key_id_of
from prokop.providers.keypool import KeyPool, KeyRing
from prokop.providers.profile import ProviderProfile

CANARY_1 = "sk-canary-key-one-123456789"
CANARY_2 = "sk-canary-key-two-987654321"
CANARY_3 = "sk-canary-key-three-000000"


def _clock(start: float = 100.0):
    state = {"t": start}
    return state, lambda: state["t"]


def _pool(**kwargs):
    env = {"K1": CANARY_1, "K2": CANARY_2}
    env.update(kwargs.pop("env", {}))
    return KeyPool("deepseek", env, **kwargs)


def _ids(pool: KeyPool) -> list[str]:
    return [item["key_id"] for item in pool.snapshot()]


def test_fill_first_uses_first_key_until_failure():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], strategy="fill_first", now_fn=now_fn)
    assert len(pool) == 2
    assert pool.acquire() == CANARY_1
    assert pool.acquire() == CANARY_1
    assert pool.current_key_id() == key_id_of(CANARY_1)


def test_429_rotates_to_second_key_without_waiting():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], strategy="fill_first", now_fn=now_fn)
    first = pool.acquire()
    assert first == CANARY_1
    assert pool.mark_rate_limited(key_id_of(CANARY_1), 7) is True
    # Время не двигалось, но второй ключ берётся немедленно.
    assert pool.acquire() == CANARY_2
    assert pool.current_key_id() == key_id_of(CANARY_2)
    snapshot = pool.snapshot()
    assert snapshot[0] == {
        "key_id": key_id_of(CANARY_1),
        "state": "cooldown",
        "cooldown_until": 107.0,
    }
    assert snapshot[1]["state"] == "available"


def test_retry_after_is_respected_and_capped():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], retry_after_cap_s=60.0, now_fn=now_fn)
    pool.mark_rate_limited(key_id_of(CANARY_1), 999)
    assert pool.snapshot()[0]["cooldown_until"] == 160.0

    pool.mark_rate_limited(key_id_of(CANARY_2), 5)
    assert pool.acquire() is None, "оба ключа на кулдауне — None"
    state["t"] = 105.0
    assert pool.acquire() == CANARY_2
    state["t"] = 160.0
    assert pool.acquire() == CANARY_1


def test_cooldown_expires_and_fill_first_returns_to_first_key():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    pool.mark_rate_limited(key_id_of(CANARY_1), 7)
    assert pool.acquire() == CANARY_2
    assert pool.acquire() == CANARY_2
    state["t"] = 106.999
    assert pool.acquire() == CANARY_2
    state["t"] = 107.0
    assert pool.acquire() == CANARY_1


def test_default_rate_limit_cooldown_backs_off_from_30s():
    state, now_fn = _clock(10.0)
    pool = _pool(env_vars=["K1", "K2"], retry_after_cap_s=120.0, now_fn=now_fn)
    pool.mark_rate_limited(key_id_of(CANARY_1))
    assert pool.snapshot()[0]["cooldown_until"] == 40.0
    pool.mark_rate_limited(key_id_of(CANARY_1))
    assert pool.snapshot()[0]["cooldown_until"] == 70.0


def test_auth_failed_key_is_disabled_until_reset():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    assert pool.mark_auth_failed(key_id_of(CANARY_1)) is True
    assert pool.acquire() == CANARY_2
    state["t"] = 10_000_000.0
    assert pool.acquire() == CANARY_2, "401/403 не возвращается по времени"
    assert pool.snapshot()[0]["state"] == "disabled"
    assert pool.snapshot()[0]["cooldown_until"] is None

    pool.reset()
    assert pool.snapshot()[0]["state"] == "available"
    assert pool.acquire() == CANARY_1


def test_mark_rate_limited_accepts_value_as_fallback_and_unknown_id():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    assert pool.mark_rate_limited("no-such-id", 5) is False
    assert pool.mark_auth_failed("no-such-id") is False
    assert pool.mark_ok("no-such-id") is False
    # Значение ключа тоже приводит к нужному key_id (без раскрытия в логи).
    assert pool.mark_rate_limited(CANARY_1, 5) is True
    assert pool.snapshot()[0]["state"] == "cooldown"


def test_mark_ok_clears_cooldown_but_not_disabled():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    pool.mark_rate_limited(key_id_of(CANARY_1), 50)
    assert pool.mark_ok(key_id_of(CANARY_1)) is True
    assert pool.acquire() == CANARY_1
    pool.mark_auth_failed(key_id_of(CANARY_1))
    pool.mark_ok(key_id_of(CANARY_1))
    assert pool.snapshot()[0]["state"] == "disabled"


def test_round_robin_rotates_each_call():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], strategy="round_robin", now_fn=now_fn)
    assert pool.acquire() == CANARY_1
    assert pool.acquire() == CANARY_2
    assert pool.next() == CANARY_1
    assert pool.current_key_id() == key_id_of(CANARY_1)


def test_round_robin_skips_cooldown_and_disabled_keys():
    state, now_fn = _clock()
    pool = _pool(
        env_vars=["K1", "K2", "K3"],
        env={"K3": CANARY_3},
        strategy="round_robin",
        now_fn=now_fn,
    )
    assert pool.acquire() == CANARY_1
    pool.mark_auth_failed(key_id_of(CANARY_2))
    assert pool.acquire() == CANARY_3
    assert pool.acquire() == CANARY_1
    pool.mark_rate_limited(key_id_of(CANARY_1), 10)
    assert pool.acquire() == CANARY_3
    assert pool.acquire() == CANARY_3


def test_all_keys_unavailable_returns_none():
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    pool.mark_auth_failed(key_id_of(CANARY_1))
    pool.mark_rate_limited(key_id_of(CANARY_2), 60)
    assert pool.acquire() is None
    assert pool.next() is None


def test_single_key_is_pool_of_one():
    state, now_fn = _clock()
    pool = KeyPool("deepseek", {"DEEPSEEK_API_KEY": CANARY_1}, env_vars=["DEEPSEEK_API_KEY"], now_fn=now_fn)
    assert len(pool) == 1
    assert pool.acquire() == CANARY_1
    assert pool.acquire() == CANARY_1
    pool.mark_rate_limited(key_id_of(CANARY_1), 10)
    assert pool.acquire() is None
    state["t"] = 110.0
    assert pool.acquire() == CANARY_1


def test_empty_env_and_missing_vars_do_not_fail():
    pool = KeyPool("deepseek", {}, env_vars=["MISSING", "EMPTY"], now_fn=lambda: 1.0)
    assert len(pool) == 0
    assert pool.acquire() is None
    assert pool.snapshot() == []
    assert pool.key_ids() == ()
    assert pool.mark_rate_limited("abc", 5) is False
    assert "MISSING" not in repr(pool)


def test_profile_and_settings_combine_and_refs_normalize():
    profile = ProviderProfile(name="deepseek", env_vars=["DEEPSEEK_API_KEY"])
    settings = ProviderSettings(
        env_vars=("DEEPSEEK_API_KEY",),
        keys=("env:DEEPSEEK_API_KEY_2", "DEEPSEEK_API_KEY_3", "env:EMPTY"),
        key_strategy="fill_first",
    )
    env = {
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_API_KEY_2": CANARY_1,
        "DEEPSEEK_API_KEY_3": CANARY_2,
        "EMPTY": "",
    }
    pool = KeyPool.from_config(
        "deepseek", profile=profile, settings=settings, env=env, now_fn=lambda: 1.0
    )
    assert pool.provider == "deepseek"
    assert pool.strategy == "fill_first"
    assert pool.key_ids() == (key_id_of(CANARY_1), key_id_of(CANARY_2))
    assert pool.acquire() == CANARY_1
    assert pool.acquire() == CANARY_1


def test_duplicate_values_are_deduped():
    env = {"K1": CANARY_1, "K2": CANARY_1, "K3": CANARY_2}
    pool = KeyPool("deepseek", env, env_vars=["K1", "K2", "K3"], now_fn=lambda: 1.0)
    assert len(pool) == 2
    assert pool.key_ids() == (key_id_of(CANARY_1), key_id_of(CANARY_2))


def test_secret_never_appears_in_repr_snapshot_or_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="prokop.providers.keypool")
    state, now_fn = _clock()
    pool = _pool(env_vars=["K1", "K2"], now_fn=now_fn)
    assert CANARY_1 not in repr(pool)
    assert CANARY_1 not in str(pool)
    assert CANARY_2 not in repr(pool)
    snapshot_text = repr(pool.snapshot())
    assert CANARY_1 not in snapshot_text
    assert CANARY_2 not in snapshot_text
    pool.mark_rate_limited(key_id_of(CANARY_1), 7)
    pool.mark_auth_failed(key_id_of(CANARY_2))
    assert CANARY_1 not in caplog.text
    assert CANARY_2 not in caplog.text
    assert key_id_of(CANARY_1) in caplog.text
    assert set(pool.snapshot()[0]) == {"key_id", "state", "cooldown_until"}


def test_unknown_strategy_raises():
    try:
        KeyPool("deepseek", {"K1": CANARY_1}, env_vars=["K1"], strategy="random")
    except ValueError as exc:
        assert "round_robin" in str(exc) or "fill_first" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка неизвестной стратегии")


def test_keyring_alias():
    assert KeyRing is KeyPool
