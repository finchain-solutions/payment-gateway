from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool, StrictInt, ValidationError

from .service import Gateway, GatewayError
from .webhooks import verify

Amount = Annotated[StrictInt, Field(gt=0, le=10**15)]
IdempotencyKey = Annotated[str, Header(min_length=8, max_length=128)]


class PaymentRequest(BaseModel):
    amount: Amount = Field(description="Integer in minor units: 1250 is 12.50 EUR")
    currency: Literal["EUR", "USD", "USDC"]
    method: Literal["card", "stablecoin"]
    source: str = Field(
        pattern=r"^tok_[a-z0-9_]{1,64}$", description="Provider token. Card numbers are rejected."
    )


class RefundRequest(BaseModel):
    amount: Amount


class ProviderEvent(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    operation_id: str
    amount: StrictInt
    currency: str
    succeeded: StrictBool
    code: str = "ok"


def create_app(gateway: Gateway, webhook_secrets: dict[str, str]) -> FastAPI:
    app = FastAPI(title="Payment gateway (reference implementation)")

    @app.exception_handler(GatewayError)
    def on_gateway_error(_: Request, error: GatewayError):
        return JSONResponse({"error": error.code}, status_code=error.status)

    def merchant(authorization: Annotated[str, Header()] = "") -> str:
        scheme, _, api_key = authorization.partition(" ")
        merchant_id = gateway.authenticate(api_key) if scheme == "Bearer" else None
        if merchant_id is None:
            raise HTTPException(401, "invalid_api_key")
        return merchant_id

    Merchant = Annotated[str, Depends(merchant)]

    @app.post("/v1/payments", status_code=201)
    def create_payment(body: PaymentRequest, merchant_id: Merchant, idempotency_key: IdempotencyKey):
        return gateway.create_payment(
            merchant_id, idempotency_key, body.amount, body.currency, body.method, body.source
        )

    @app.get("/v1/payments/{payment_id}")
    def get_payment(payment_id: str, merchant_id: Merchant):
        return gateway.get_payment(merchant_id, payment_id)

    @app.post("/v1/payments/{payment_id}/capture")
    def capture(payment_id: str, merchant_id: Merchant):
        return gateway.capture(merchant_id, payment_id)

    @app.post("/v1/payments/{payment_id}/refunds", status_code=201)
    def refund(
        payment_id: str, body: RefundRequest, merchant_id: Merchant, idempotency_key: IdempotencyKey
    ):
        return gateway.refund(merchant_id, payment_id, idempotency_key, body.amount)

    @app.get("/v1/balance")
    def balance(merchant_id: Merchant):
        return gateway.balance(merchant_id)

    @app.post("/v1/webhooks/{provider}")
    async def webhook(provider: str, request: Request, signature: Annotated[str, Header()] = ""):
        body = await request.body()
        secret = webhook_secrets.get(provider)
        if secret is None or not verify(secret, body, signature):
            raise HTTPException(401, "invalid_signature")
        try:
            event = ProviderEvent.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "invalid_event")
        outcome = await run_in_threadpool(gateway.handle_event, provider, event.model_dump())
        return {"outcome": outcome}

    return app
