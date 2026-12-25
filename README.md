# Payment gateway: reference implementation

[![tests](https://github.com/finchain-solutions/payment-gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/finchain-solutions/payment-gateway/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%E2%80%933.13-blue)
![license](https://img.shields.io/badge/license-MIT-green)

[FinChain Solutions](https://finchain-solutions.com/) built this project to show how we handle the
hard parts of moving money: lost responses, retries, races and reconciliation.

**What this is not:** a production system or a client project. The card acquirers and the
stablecoin rail are simulated, and no real money moves.

## The problem it solves

A provider times out. Was the customer charged? Retrying may charge twice; giving up may lose a
paid order. This gateway treats "unknown" as a real state:

| Provider outcome | Meaning | What the gateway does |
|---|---|---|
| Approved or declined | Final | Records it, no failover |
| Unavailable | Certainly not charged | Tries the next cheapest provider |
| Timeout | Nobody knows | Marks it `unknown`, never retries elsewhere, then settles it by lookup or webhook |

## What is inside

- **Routing and failover** by method, currency and cost.
- **Double-entry ledger**: integer minor units, balanced per currency, append-only (enforced by
  database triggers).
- **Idempotency** for API requests, provider calls, webhooks and ledger journals.
- **Safe refunds**: refunds in flight reserve their amount, so parallel requests cannot exceed the
  captured total.
- **Crash recovery**: the intent is committed before every provider call, so an interrupted
  operation can always be settled later.
- **Signed webhooks**: HMAC-SHA256, replay window, and amount and currency checks.
- **Reconciliation** of provider settlement reports against our records.

## Flow

```mermaid
stateDiagram-v2
    [*] --> processing
    processing --> authorized: approved
    processing --> failed: declined, or no provider left
    processing --> unknown: timeout
    unknown --> authorized: lookup or webhook
    unknown --> failed: provider never received it
    authorized --> capturing
    capturing --> captured: journal posted
    capturing --> authorized: capture failed
```

Refunds are separate operations on a `captured` payment. A capture of 100.00 EUR with a 2.5% fee
posts:

| Account | Debit | Credit |
|---|---|---|
| `provider_receivable:acquirer_a` | 100.00 | |
| `merchant_payable:demo` | | 97.50 |
| `fee_revenue` | | 2.50 |

## Run it

Requires Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
python -m gateway.demo
```

The demo prints an API key. Interactive API docs are at http://127.0.0.1:8000/docs.

```bash
curl -X POST http://127.0.0.1:8000/v1/payments \
  -H "Authorization: Bearer $API_KEY" \
  -H "Idempotency-Key: order-1001" \
  -H "Content-Type: application/json" \
  -d '{"amount": 1250, "currency": "EUR", "method": "card", "source": "tok_timeout"}'
```

`tok_ok` is approved, `tok_decline` is declined, `tok_timeout` is charged but the response is lost,
and `tok_lost` never arrives. After a timeout the payment is `unknown`; request it again a few
seconds later and it is settled.

## Tests worth reading

- `test_random_traffic_with_faults_stays_consistent`: 200 random actions while providers fail, time
  out and lose requests. Afterwards the ledger must match the provider records exactly.
- `test_concurrent_refunds_never_exceed_capture`: 12 parallel refunds against one payment.
- `test_crash_after_provider_call_is_recovered`: the process dies after the provider has captured.

## Before production

- PostgreSQL instead of SQLite, with row locks instead of one writer lock.
- Real provider adapters. Card data stays with the provider; the API only accepts tokens.
- KYB/KYC, limits and transaction monitoring before funds move.
- Merchant payouts, partial captures, chargebacks and authorization expiry.
- Key rotation, rate limits, metrics, and alerts on `conflict`, `mismatch` and old `unknown`
  operations.
