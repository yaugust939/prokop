"""Тесты промокодов: формат, сроки, повторная активация, отзыв, истечение."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from prokop_access.promo.codes import (
    ALPHABET,
    channel_of,
    generate_code,
    is_valid_code,
    normalize_code,
)
from prokop_access.promo.service import PromoService
from prokop_access.promo.store import PromoStore
from prokop_access.quota.policy import load_policy
from prokop_access.quota.store import QuotaStore

MSK = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=MSK)


@pytest.fixture()
def policy():
    return load_policy()


@pytest.fixture()
def env(tmp_path, policy):
    quota = QuotaStore(tmp_path, tz_name=policy.timezone)
    promo = PromoStore(tmp_path)
    service = PromoService(promo, quota_store=quota, policy=policy)
    yield service, promo, quota
    quota.close()
    promo.close()


def test_code_alphabet_has_no_ambiguous_characters():
    assert set("0O1I").isdisjoint(ALPHABET)
    for _ in range(50):
        code = generate_code("ART")
        assert is_valid_code(code)
        assert channel_of(code) == "ART"
        assert code.startswith("PRK-ART-")
        assert len(code.split("-")[2]) == 4


def test_normalize_ignores_case_spaces_and_dashes():
    assert normalize_code("prk-art-7k2q") == "PRK-ART-7K2Q"
    assert normalize_code("PRK ART 7K2Q") == "PRK-ART-7K2Q"
    assert normalize_code(" prkart7k2q ") == "PRK-ART-7K2Q"
    assert is_valid_code(normalize_code("PRK-PTR-9MX4"))


def test_issue_creates_batch_report(env):
    service, store, _ = env
    codes = service.issue("PTR", 3, batch="party-3-ptr", now=NOW)

    assert len(codes) == 3
    assert len(set(codes)) == 3
    report = store.batch_report()
    assert report[0]["batch"] == "party-3-ptr"
    assert report[0]["issued"] == 3
    assert report[0]["source"] == "ptr"


def test_activation_sets_plan_and_expiry(env):
    service, _, _ = env
    code = service.issue("ART", 1, batch="party-2-art", now=NOW)[0]

    result = service.activate(code.lower().replace("-", " "), "telegram", "u1", now=NOW)

    assert result.ok
    assert result.plan == "pro_beta"
    assert result.pro_until == NOW + timedelta(days=180)
    info = service.plan_for("telegram:u1", now=NOW)
    assert info.plan == "pro_beta"
    assert info.source == "art"


def test_activation_survives_30_days_but_not_more(env):
    service, _, _ = env
    issued_at = NOW - timedelta(days=29)
    code = service.issue("OWN", 1, batch="party-1-own", now=issued_at)[0]

    assert service.activate(code, "telegram", "on_time", now=NOW).ok

    late_code = service.issue("OWN", 1, batch="party-1-own", now=issued_at)[0]
    late = service.activate(late_code, "telegram", "late", now=NOW + timedelta(days=2))
    assert not late.ok
    assert late.reason == "activation_expired"


def test_one_code_one_account(env):
    service, _, _ = env
    code = service.issue("ART", 1, batch="party-2-art", now=NOW)[0]
    assert service.activate(code, "telegram", "u1", now=NOW).ok

    repeated = service.activate(code, "telegram", "u2", now=NOW)

    assert not repeated.ok
    assert repeated.reason == "already_used"


def test_one_account_one_code(env):
    service, _, _ = env
    first, second = service.issue("ART", 2, batch="party-2-art", now=NOW)
    assert service.activate(first, "telegram", "u1", now=NOW).ok

    repeated = service.activate(second, "telegram", "u1", now=NOW)

    assert not repeated.ok
    assert repeated.reason == "account_used"


def test_revoke_batch_disables_codes_and_redemptions(env):
    service, store, _ = env
    active, unused = service.issue("SPK", 2, batch="party-4-spk", now=NOW)
    assert service.activate(active, "telegram", "u1", now=NOW).ok

    result = service.revoke_batch("party-4-spk", reason="перепродажа", now=NOW)

    assert result == {"codes": 2, "redemptions": 1}
    assert not service.activate(unused, "telegram", "u2", now=NOW).ok
    assert service.plan_for("telegram:u1", now=NOW).plan == "free"
    assert all(code["revoked"] == 1 for code in store.list_codes(batch="party-4-spk"))


def test_plan_expires_after_180_days(env):
    service, _, _ = env
    code = service.issue("OWN", 1, batch="party-1-own", now=NOW)[0]
    assert service.activate(code, "telegram", "u1", now=NOW).ok

    assert service.plan_for("telegram:u1", now=NOW + timedelta(days=179)).plan == "pro_beta"
    expired = service.plan_for("telegram:u1", now=NOW + timedelta(days=180))
    assert expired.plan == "free"
    assert expired.expired


def test_revoked_redemption_still_holds_one_account_one_code(env):
    """Отозванная активация не открывает повторную: правило §4 сохраняется."""
    service, _, _ = env
    first, second = service.issue("ART", 2, batch="party-5-art", now=NOW)
    assert service.activate(first, "telegram", "u1", now=NOW).ok
    service.revoke_batch("party-5-art", reason="возврат", now=NOW)

    again = service.activate(second, "telegram", "u1", now=NOW)

    assert not again.ok
    assert again.reason in {"account_used", "revoked"}


def test_revoke_batch_is_written_to_security_audit(tmp_path, policy):
    """Отзыв партии попадает в журнал безопасности (§6)."""
    from prokop.security.audit import AuditLog

    quota = QuotaStore(tmp_path, tz_name=policy.timezone)
    promo = PromoStore(tmp_path)
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    service = PromoService(promo, quota_store=quota, policy=policy, audit=audit)
    try:
        service.issue("SPK", 2, batch="party-6-spk", now=NOW)
        service.revoke_batch("party-6-spk", reason="перепродажа", now=NOW)
    finally:
        quota.close()
        promo.close()

    lines = audit.path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    import json

    record = json.loads(lines[0])
    assert record["action"] == "promo.revoke_batch"
    assert record["subject"] == "party-6-spk"
    assert record["details"]["codes"] == 2


def test_promo_without_quota_store_fails_closed_by_default(tmp_path, policy, caplog):
    """Без ``quota_store`` кампания — fail-closed: ошибка, а не тишина."""
    from prokop_access.promo.service import QuotaConfigError

    promo = PromoStore(tmp_path)
    try:
        with pytest.raises(QuotaConfigError):
            PromoService(promo, policy=policy)

        # Осознанный fail-open возможен только явно и с предупреждением.
        with caplog.at_level("WARNING", logger="promo.service"):
            service = PromoService(promo, policy=policy, strict=False)
        assert service.campaign_status().spend == 0.0
        assert any("fail-open" in record.getMessage() for record in caplog.records)
    finally:
        promo.close()


def test_unknown_and_malformed_codes_are_refused(env):
    service, _, _ = env
    assert service.activate("PRK-ART-0000", "telegram", "u1", now=NOW).reason == "invalid_format"
    assert service.activate("PRK-ART-7K2Q", "telegram", "u1", now=NOW).reason == "not_found"
