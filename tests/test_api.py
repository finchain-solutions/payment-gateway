import json
import time

import pytest

from gateway.webhooks import sign, verify

BODY = {"amount": 10_000, "currency": "EUR", "method": "card", "source": "tok_ok"}


def headers(env, **extra):
    return {"Authorization": f"Bearer {env.key}", **extra}


def create(env, body=BODY, key="key-00000001"):
    return env.http.post("/v1/payments", json=body, headers=headers(env, **{"Idempotency-Key": key}))


def send(env, event, provider="acquirer_a", secret="whsec_a"):
    body = json.dumps(event).encode()
    return env.http.post(
        f"/v1/webhooks/{provider}", content=body, headers={"Signature": sign(secret, body)}
    )


def test_full_flow(env):
    pid = create(env).json()["id"]
    assert env.http.post(f"/v1/payments/{pid}/capture", headers=headers(env)).status_code == 200
    refund = env.http.post(
        f"/v1/payments/{pid}/refunds",
        json={"amount": 4_000},
        headers=headers(env, **{"Idempotency-Key": "refund-0001"}),
    )
    assert (refund.status_code, refund.json()["refunded"]) == (201, 4_000)
    assert env.http.get("/v1/balance", headers=headers(env)).json() == {"EUR": 5_750}


def test_authentication_and_merchant_isolation(env):
    assert env.http.get("/v1/balance").status_code == 401
    assert env.http.get("/v1/balance", headers={"Authorization": "Bearer nope"}).status_code == 401
    pid = create(env).json()["id"]
    other = env.gw.create_merchant("m2", fee_bps=0)
    response = env.http.get(f"/v1/payments/{pid}", headers={"Authorization": f"Bearer {other}"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    "change",
    [{"amount": 10.5}, {"amount": 0}, {"amount": "100"}, {"source": "4242424242424242"}],
)
def test_rejects_bad_input(env, change):
    assert create(env, {**BODY, **change}).status_code == 422


def test_idempotency_key_is_required(env):
    assert env.http.post("/v1/payments", json=BODY, headers=headers(env)).status_code == 422


def test_webhook_settles_unknown_payment_once(env):
    payment = create(env, {**BODY, "source": "tok_timeout"}).json()
    event = {
        "id": "evt_1",
        "operation_id": payment["operations"][0]["id"],
        "amount": 10_000,
        "currency": "EUR",
        "succeeded": True,
    }
    assert send(env, {**event, "id": "evt_0", "amount": 1}).json() == {"outcome": "mismatch"}
    assert send(env, event).json() == {"outcome": "succeeded"}
    assert send(env, event).json() == {"outcome": "duplicate"}
    assert send(env, {**event, "id": "evt_2"}).json() == {"outcome": "already_settled"}
    contradiction = {**event, "id": "evt_3", "succeeded": False}
    assert send(env, contradiction).json() == {"outcome": "conflict"}
    assert env.gw.get_payment("m1", payment["id"])["status"] == "authorized"


def test_webhook_rejects_wrong_secret_and_foreign_provider(env):
    event = {
        "id": "evt_1",
        "operation_id": create(env).json()["operations"][0]["id"],
        "amount": 10_000,
        "currency": "EUR",
        "succeeded": True,
    }
    assert send(env, event, secret="whsec_b").status_code == 401
    foreign = send(env, event, provider="acquirer_b", secret="whsec_b")
    assert foreign.json() == {"outcome": "unknown_operation"}


def test_signature_rejects_tampering_and_replay():
    header = sign("s", b"body")
    assert verify("s", b"body", header)
    assert not verify("s", b"other", header)
    assert not verify("s", b"body", sign("s", b"body", int(time.time()) - 301))
    assert not verify("s", b"body", "garbage")
