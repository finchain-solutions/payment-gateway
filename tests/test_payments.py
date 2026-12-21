from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway.service import GatewayError


def test_cheapest_route_then_capture(env):
    payment = env.pay()
    assert (payment["status"], payment["provider"]) == ("authorized", "acquirer_a")
    assert env.gw.balance("m1") == {}
    assert env.gw.capture("m1", payment["id"])["status"] == "captured"
    assert env.gw.balance("m1") == {"EUR": 9_750}


def test_fails_over_when_provider_is_down(env):
    env.a.next_fault = "down"
    payment = env.pay()
    assert (payment["status"], payment["provider"]) == ("authorized", "acquirer_b")
    assert [o["state"] for o in payment["operations"]] == ["failed", "succeeded"]


def test_refund_goes_to_the_provider_that_captured(env):
    env.a.next_fault = "down"
    payment = env.captured()
    assert env.gw.refund("m1", payment["id"], "refund-0001", 2_500)["refunded"] == 2_500
    assert [i.kind for i, _ in env.b.records.values()] == ["authorize", "capture", "refund"]
    assert env.a.records == {}


def test_all_providers_down(env):
    env.a.next_fault = env.b.next_fault = "down"
    payment = env.pay()
    assert (payment["status"], payment["failure_code"]) == ("failed", "provider_unavailable")


@pytest.mark.parametrize("source,status", [("tok_decline", "failed"), ("tok_timeout", "unknown")])
def test_no_failover_on_decline_or_timeout(env, source, status):
    assert env.pay(source=source)["status"] == status
    assert env.b.records == {}


def test_timeout_is_resolved_by_lookup(env):
    processed = env.pay(source="tok_timeout")
    lost = env.pay(key="key-00000002", source="tok_lost")
    env.gw.resolve()
    assert env.gw.get_payment("m1", processed["id"])["status"] == "authorized"
    assert env.gw.get_payment("m1", lost["id"])["failure_code"] == "not_received"


def test_missing_record_is_not_a_failure_during_grace_period(env):
    env.gw.grace_seconds = 60
    lost = env.pay(source="tok_lost")
    assert env.gw.resolve() == {}
    assert env.gw.get_payment("m1", lost["id"])["status"] == "unknown"


def test_crash_after_provider_call_is_recovered(env, monkeypatch):
    def crash(*_):
        raise RuntimeError("process died")

    payment = env.pay()
    with monkeypatch.context() as m:
        m.setattr(env.gw, "_settle", crash)
        with pytest.raises(RuntimeError):
            env.gw.capture("m1", payment["id"])
    assert env.gw.get_payment("m1", payment["id"])["status"] == "capturing"
    env.gw.resolve()
    assert env.gw.get_payment("m1", payment["id"])["status"] == "captured"
    assert env.gw.balance("m1") == {"EUR": 9_750}


def test_idempotency_key(env):
    assert env.pay()["id"] == env.pay()["id"]
    assert len(env.a.records) == 1
    with pytest.raises(GatewayError, match="idempotency_key_reused"):
        env.pay(amount=1)


def test_concurrent_requests_charge_once(env):
    with ThreadPoolExecutor(8) as pool:
        ids = {p["id"] for p in pool.map(lambda _: env.pay(), range(16))}
        payment_id = ids.pop()
        list(pool.map(lambda _: env.gw.capture("m1", payment_id), range(16)))
    assert not ids
    assert len(env.a.records) == 2  # one authorization, one capture
    assert env.gw.balance("m1") == {"EUR": 9_750}


def test_concurrent_refunds_never_exceed_capture(env):
    payment = env.captured()

    def refund(n):
        try:
            env.gw.refund("m1", payment["id"], f"refund-{n:04}", 3_000)
            return True
        except GatewayError as error:
            assert error.code == "refund_exceeds_captured_amount"
            return False

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(refund, range(12))) == 3
    assert env.gw.get_payment("m1", payment["id"])["refunded"] == 9_000


def test_unknown_refund_reserves_its_amount(env):
    payment = env.captured()
    env.a.next_fault = "lost"
    env.gw.refund("m1", payment["id"], "refund-0001", 10_000)
    with pytest.raises(GatewayError, match="refund_exceeds"):
        env.gw.refund("m1", payment["id"], "refund-0002", 1)
    env.gw.resolve()
    assert env.gw.refund("m1", payment["id"], "refund-0003", 10_000)["refunded"] == 10_000


def test_failed_capture_can_be_retried(env):
    payment = env.pay()
    env.a.next_fault = "down"
    assert env.gw.capture("m1", payment["id"])["status"] == "authorized"
    assert env.gw.capture("m1", payment["id"])["status"] == "captured"


def test_stablecoin_route(env):
    payment = env.captured(currency="USDC", method="stablecoin", amount=5_000_000)
    assert payment["provider"] == "chain_sim"
    assert env.gw.balance("m1") == {"USDC": 4_875_000}
