import pytest
from fastapi.testclient import TestClient

from gateway.api import create_app
from gateway.db import Database
from gateway.demo import demo_providers
from gateway.service import Gateway

SECRETS = {"acquirer_a": "whsec_a", "acquirer_b": "whsec_b"}


class Env:
    def __init__(self, path):
        self.a, self.b, self.chain = demo_providers()
        self.db = Database(str(path))
        self.gw = Gateway(self.db, [self.b, self.a, self.chain], grace_seconds=0)
        self.key = self.gw.create_merchant("m1", fee_bps=250)
        self.http = TestClient(create_app(self.gw, SECRETS))

    def pay(self, key="key-00000001", amount=10_000, source="tok_ok", currency="EUR", method="card"):
        return self.gw.create_payment("m1", key, amount, currency, method, source)

    def captured(self, **kw):
        return self.gw.capture("m1", self.pay(**kw)["id"])


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path / "test.db")
