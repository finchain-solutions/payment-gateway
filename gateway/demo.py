"""Local demo server: python -m gateway.demo"""
import os
import secrets
import tempfile
import threading
import time

import uvicorn

from .api import create_app
from .db import Database
from .providers import SimulatedProvider
from .service import Gateway


def demo_providers() -> list[SimulatedProvider]:
    return [
        SimulatedProvider("acquirer_a", "card", {"EUR", "USD"}, cost_bps=120),
        SimulatedProvider("acquirer_b", "card", {"EUR", "USD"}, cost_bps=180),
        SimulatedProvider("chain_sim", "stablecoin", {"USDC"}, cost_bps=30),
    ]


def main():
    # Simulated providers live in memory, so the demo database is temporary too.
    path = os.path.join(tempfile.mkdtemp(prefix="gateway-demo-"), "gateway.db")
    providers = demo_providers()
    gateway = Gateway(Database(path), providers, grace_seconds=10)
    print("Demo API key:", gateway.create_merchant("demo", fee_bps=250), flush=True)

    def resolver():
        while True:
            time.sleep(5)
            gateway.resolve()

    threading.Thread(target=resolver, daemon=True).start()
    app = create_app(gateway, {p.name: secrets.token_hex(32) for p in providers})
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
