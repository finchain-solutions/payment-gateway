import random
import sqlite3

import pytest

from gateway import ledger
from gateway.reconcile import reconcile
from gateway.service import GatewayError


def test_rejects_unbalanced_float_and_repeated_journals(env):
    good = [("a", "EUR", 5), ("b", "EUR", -5)]
    with env.db.tx() as conn:
        with pytest.raises(ledger.UnbalancedJournal):
            ledger.post(conn, "r1", [("a", "EUR", 5), ("b", "USD", -5)])
        with pytest.raises(TypeError):
            ledger.post(conn, "r2", [("a", "EUR", 0.5), ("b", "EUR", -0.5)])
        ledger.post(conn, "r3", good)
        with pytest.raises(sqlite3.IntegrityError):
            ledger.post(conn, "r3", good)


@pytest.mark.parametrize("sql", ["UPDATE entries SET amount = 1", "DELETE FROM entries"])
def test_entries_are_append_only(env, sql):
    env.captured()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with env.db.tx() as conn:
            conn.execute(sql)


def test_random_traffic_with_faults_stays_consistent(env):
    """Break providers at random, then check that every cent is accounted for."""
    rng = random.Random(7)
    payments = []
    for n in range(200):
        action = rng.choice(["pay", "capture", "capture", "refund", "refund"])
        for provider in (env.a, env.b):
            provider.next_fault = rng.choice([None, None, "down", "timeout", "lost"])
        try:
            if action == "pay" or not payments:
                source = rng.choice(["tok_ok", "tok_ok", "tok_decline"])
                payments.append(env.pay(f"payment-{n:04}", rng.randint(1, 99_999), source)["id"])
            elif action == "capture":
                env.gw.capture("m1", rng.choice(payments[-6:]))
            else:
                target, amount = rng.choice(payments[-6:]), rng.randint(1, 50_000)
                env.gw.refund("m1", target, f"refund-{n:04}", amount)
        except GatewayError:
            pass
        if n % 10 == 0:
            env.gw.resolve()
    env.gw.resolve()

    kinds = set()
    with env.db.tx() as conn:
        assert set(ledger.trial_balance(conn).values()) == {0}
        open_ops = "SELECT COUNT(*) FROM operations WHERE state IN ('pending', 'unknown')"
        assert conn.execute(open_ops).fetchone()[0] == 0
        for provider in (env.a, env.b):
            report = provider.settlement_report()
            kinds |= {(provider.name, line["kind"]) for line in report}
            net = sum(r["amount"] * (1 if r["kind"] == "capture" else -1) for r in report)
            held = ledger.balances(conn, f"provider_receivable:{provider.name}")
            assert held.get("EUR", 0) == net
    assert len(kinds) == 4  # both providers really captured and refunded
    for provider in (env.a, env.b):
        assert reconcile(env.db, provider.name, provider.settlement_report()) == []


def test_reconciliation_finds_differences(env):
    for n in range(3):
        env.captured(key=f"payment-{n:04}")
    report = env.a.settlement_report()
    report[0]["amount"] += 1
    missing = report.pop(1)["operation_id"]
    report.append({**report[1], "operation_id": "op_stranger"})
    report.append(dict(report[1]))
    assert {(i["operation_id"], i["issue"]) for i in reconcile(env.db, "acquirer_a", report)} == {
        (report[0]["operation_id"], "mismatch"),
        (missing, "missing_at_provider"),
        ("op_stranger", "missing_in_ledger"),
        (report[1]["operation_id"], "duplicate_in_report"),
    }
