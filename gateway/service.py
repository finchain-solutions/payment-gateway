import hashlib
import json
import secrets
import time
from typing import Optional

from . import ledger
from .db import Database
from .providers import Instruction, Provider, ProviderTimeout, ProviderUnavailable, Result


class GatewayError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Gateway:
    """Every provider call follows the same three steps:

    1. commit the intent (an operation in state `pending`)
    2. call the provider with no database transaction open
    3. commit the outcome, together with its ledger journal

    A crash at any point leaves an operation that `resolve` can settle.
    """

    def __init__(self, db: Database, providers: list[Provider], grace_seconds: float = 60):
        self.db = db
        self.providers = {p.name: p for p in providers}
        # How long "the provider has no record" may still mean "not yet".
        self.grace_seconds = grace_seconds

    # ---- merchants ----

    def create_merchant(self, merchant_id: str, fee_bps: int) -> str:
        api_key = "sk_test_" + secrets.token_urlsafe(24)
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO merchants (id, api_key_hash, fee_bps) VALUES (?, ?, ?)",
                (merchant_id, _hash(api_key), fee_bps),
            )
        return api_key

    def authenticate(self, api_key: str) -> Optional[str]:
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT id FROM merchants WHERE api_key_hash = ?", (_hash(api_key),)
            ).fetchone()
        return row["id"] if row else None

    # ---- payments ----

    def create_payment(self, merchant_id, key, amount, currency, method, source) -> dict:
        request = {"amount": amount, "currency": currency, "method": method, "source": source}
        routes = self._routes(method, currency)
        payment_id = _id("pay")
        with self.db.tx() as conn:
            existing = self._claim_key(conn, merchant_id, key, "payment", request, payment_id)
            if existing:
                return self._view(conn, merchant_id, existing)
            if not routes:
                raise GatewayError(422, "no_route")
            conn.execute(
                "INSERT INTO payments (id, merchant_id, amount, currency, method, source, status,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, 'processing', ?)",
                (payment_id, merchant_id, amount, currency, method, source, time.time()),
            )
            operation_id = self._open(conn, payment_id, "authorize", amount, routes.pop(0))
        while operation_id:
            operation_id = self._execute(operation_id, fallbacks=routes)
        return self.get_payment(merchant_id, payment_id)

    def capture(self, merchant_id, payment_id) -> dict:
        with self.db.tx() as conn:
            payment = self._payment(conn, merchant_id, payment_id)
            if payment["status"] in ("captured", "capturing"):
                return self._view(conn, merchant_id, payment_id)
            if payment["status"] != "authorized":
                raise GatewayError(409, "payment_not_capturable")
            self._set_payment(conn, payment_id, "capturing")
            operation_id = self._open(
                conn, payment_id, "capture", payment["amount"], payment["provider"]
            )
        self._execute(operation_id)
        return self.get_payment(merchant_id, payment_id)

    def refund(self, merchant_id, payment_id, key, amount) -> dict:
        operation_id = _id("op")
        with self.db.tx() as conn:
            payment = self._payment(conn, merchant_id, payment_id)
            request = {"payment_id": payment_id, "amount": amount}
            if self._claim_key(conn, merchant_id, key, "refund", request, operation_id):
                return self._view(conn, merchant_id, payment_id)
            if payment["status"] != "captured":
                raise GatewayError(409, "payment_not_refundable")
            # Refunds still in flight reserve their amount, so parallel
            # requests cannot refund more than was captured.
            reserved = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM operations"
                " WHERE payment_id = ? AND kind = 'refund' AND state <> 'failed'",
                (payment_id,),
            ).fetchone()["total"]
            if reserved + amount > payment["amount"]:
                raise GatewayError(409, "refund_exceeds_captured_amount")
            self._open(conn, payment_id, "refund", amount, payment["provider"], operation_id)
        self._execute(operation_id)
        return self.get_payment(merchant_id, payment_id)

    def get_payment(self, merchant_id, payment_id) -> dict:
        with self.db.tx() as conn:
            return self._view(conn, merchant_id, payment_id)

    def balance(self, merchant_id) -> dict[str, int]:
        """What we owe the merchant. A liability is a credit, hence the sign."""
        with self.db.tx() as conn:
            owed = ledger.balances(conn, f"merchant_payable:{merchant_id}")
        return {currency: -total for currency, total in owed.items()}

    # ---- settling uncertain operations ----

    def resolve(self) -> dict[str, str]:
        """Settle operations whose outcome we never learned. Run on a schedule."""
        with self.db.tx() as conn:
            rows = conn.execute(
                "SELECT id, provider, state, created_at FROM operations"
                " WHERE state IN ('pending', 'unknown')"
            ).fetchall()
        settled = {}
        for row in rows:
            expired = time.time() - row["created_at"] >= self.grace_seconds
            if row["state"] == "pending" and not expired:
                continue  # its request is probably still running
            try:
                result = self.providers[row["provider"]].lookup(row["id"])
            except (ProviderTimeout, ProviderUnavailable):
                continue
            if result is None:
                if not expired:
                    continue
                result = Result(False, "not_received")
            with self.db.tx() as conn:
                settled[row["id"]] = self._settle(conn, row["id"], result)
        return settled

    def handle_event(self, provider: str, event: dict) -> str:
        """Apply a verified provider webhook. Safe to deliver any number of times."""
        with self.db.tx() as conn:
            seen = conn.execute(
                "SELECT 1 FROM webhook_events WHERE provider = ? AND event_id = ?",
                (provider, event["id"]),
            ).fetchone()
            if seen:
                return "duplicate"
            op = conn.execute(
                "SELECT o.*, p.currency FROM operations o JOIN payments p ON p.id = o.payment_id"
                " WHERE o.id = ? AND o.provider = ?",
                (event["operation_id"], provider),
            ).fetchone()
            if op is None:
                outcome = "unknown_operation"
            elif (op["amount"], op["currency"]) != (event["amount"], event["currency"]):
                outcome = "mismatch"
            else:
                outcome = self._settle(conn, op["id"], Result(event["succeeded"], event["code"]))
            conn.execute(
                "INSERT INTO webhook_events (provider, event_id, outcome) VALUES (?, ?, ?)",
                (provider, event["id"], outcome),
            )
        return outcome

    # ---- internals ----

    def _routes(self, method, currency) -> list[str]:
        """Names of the providers that can take this payment, cheapest first."""
        matching = [
            p for p in self.providers.values() if p.method == method and currency in p.currencies
        ]
        return [p.name for p in sorted(matching, key=lambda p: p.cost_bps)]

    def _claim_key(self, conn, merchant_id, key, scope, request, resource_id) -> Optional[str]:
        """Bind an idempotency key to a request. Returns the resource already
        bound to it, or None if the key is new."""
        digest = _hash(scope + json.dumps(request, sort_keys=True))
        row = conn.execute(
            "SELECT * FROM idempotency WHERE merchant_id = ? AND key = ?", (merchant_id, key)
        ).fetchone()
        if row:
            if row["request_hash"] != digest:
                raise GatewayError(422, "idempotency_key_reused")
            return row["resource_id"]
        conn.execute(
            "INSERT INTO idempotency (merchant_id, key, request_hash, resource_id)"
            " VALUES (?, ?, ?, ?)",
            (merchant_id, key, digest, resource_id),
        )
        return None

    def _open(self, conn, payment_id, kind, amount, provider, operation_id=None) -> str:
        operation_id = operation_id or _id("op")
        conn.execute(
            "INSERT INTO operations (id, payment_id, kind, amount, provider, state, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (operation_id, payment_id, kind, amount, provider, time.time()),
        )
        if kind == "authorize":
            conn.execute("UPDATE payments SET provider = ? WHERE id = ?", (provider, payment_id))
        return operation_id

    def _execute(self, operation_id, fallbacks=()) -> Optional[str]:
        """Send one operation. Returns the next operation to send if the
        provider was down and `fallbacks` offers another route, else None."""
        with self.db.tx() as conn:
            op = conn.execute(
                "SELECT o.*, p.currency, p.source FROM operations o"
                " JOIN payments p ON p.id = o.payment_id WHERE o.id = ?",
                (operation_id,),
            ).fetchone()
        instruction = Instruction(
            op["id"], op["payment_id"], op["kind"], op["amount"], op["currency"], op["source"]
        )
        try:
            result = self.providers[op["provider"]].submit(instruction)
        except ProviderTimeout:
            with self.db.tx() as conn:
                changed = conn.execute(
                    "UPDATE operations SET state = 'unknown' WHERE id = ? AND state = 'pending'",
                    (operation_id,),
                ).rowcount
                if changed and op["kind"] == "authorize":
                    self._set_payment(conn, op["payment_id"], "unknown")
            return None
        except ProviderUnavailable:
            # Nothing was charged, so another route is safe. Closing this
            # operation and opening the next one is a single transaction.
            with self.db.tx() as conn:
                settled = self._settle(conn, operation_id, Result(False, "provider_unavailable"))
                if settled != "failed" or not fallbacks:
                    return None
                self._set_payment(conn, op["payment_id"], "processing")
                return self._open(
                    conn, op["payment_id"], op["kind"], op["amount"], fallbacks.pop(0)
                )
        with self.db.tx() as conn:
            self._settle(conn, operation_id, result)
        return None

    def _settle(self, conn, operation_id, result: Result) -> str:
        """Move an operation to its final state exactly once and post its journal.
        The API call, the webhook and `resolve` may all race to get here."""
        target = "succeeded" if result.succeeded else "failed"
        op = conn.execute(
            "SELECT o.*, p.currency, p.merchant_id, m.fee_bps FROM operations o"
            " JOIN payments p ON p.id = o.payment_id"
            " JOIN merchants m ON m.id = p.merchant_id WHERE o.id = ?",
            (operation_id,),
        ).fetchone()
        if op["state"] in ("succeeded", "failed"):
            # A final state is never overwritten; a contradiction needs a person.
            return "already_settled" if op["state"] == target else "conflict"
        conn.execute(
            "UPDATE operations SET state = ?, code = ? WHERE id = ?",
            (target, result.code, operation_id),
        )

        payment_id, currency, amount = op["payment_id"], op["currency"], op["amount"]
        receivable = f"provider_receivable:{op['provider']}"
        payable = f"merchant_payable:{op['merchant_id']}"
        if op["kind"] == "authorize":
            if result.succeeded:
                self._set_payment(conn, payment_id, "authorized")
            else:
                self._set_payment(conn, payment_id, "failed", failure=result.code)
        elif op["kind"] == "capture":
            # A failed capture leaves the authorization usable.
            self._set_payment(conn, payment_id, "captured" if result.succeeded else "authorized")
            if result.succeeded:
                fee = amount * op["fee_bps"] // 10_000
                ledger.post(
                    conn,
                    operation_id,
                    [
                        (receivable, currency, amount),
                        (payable, currency, fee - amount),
                        ("fee_revenue", currency, -fee),
                    ],
                )
        elif result.succeeded:
            ledger.post(
                conn, operation_id, [(payable, currency, amount), (receivable, currency, -amount)]
            )
        return target

    def _set_payment(self, conn, payment_id, status, failure=None):
        conn.execute(
            "UPDATE payments SET status = ?, failure_code = ? WHERE id = ?",
            (status, failure, payment_id),
        )

    def _payment(self, conn, merchant_id, payment_id):
        row = conn.execute(
            "SELECT * FROM payments WHERE id = ? AND merchant_id = ?", (payment_id, merchant_id)
        ).fetchone()
        if row is None:
            raise GatewayError(404, "payment_not_found")
        return row

    def _view(self, conn, merchant_id, payment_id) -> dict:
        payment = self._payment(conn, merchant_id, payment_id)
        operations = conn.execute(
            "SELECT id, kind, amount, provider, state, code FROM operations"
            " WHERE payment_id = ? ORDER BY rowid",
            (payment_id,),
        ).fetchall()
        return {
            "id": payment["id"],
            "status": payment["status"],
            "amount": payment["amount"],
            "currency": payment["currency"],
            "method": payment["method"],
            "provider": payment["provider"],
            "failure_code": payment["failure_code"],
            "refunded": sum(
                o["amount"] for o in operations if o["kind"] == "refund" and o["state"] == "succeeded"
            ),
            "operations": [dict(o) for o in operations],
        }
