"""Provider adapters.

An adapter must keep three outcomes apart, because each is handled differently:

* Result               the provider answered; the outcome is final
* ProviderUnavailable  the request was certainly not accepted; safe to fail over
* ProviderTimeout      nobody knows; never retry elsewhere, look it up instead
"""
from dataclasses import dataclass
from typing import Optional, Protocol


class ProviderUnavailable(Exception):
    pass


class ProviderTimeout(Exception):
    pass


@dataclass(frozen=True)
class Result:
    succeeded: bool
    code: str = "ok"


@dataclass(frozen=True)
class Instruction:
    operation_id: str
    payment_id: str
    kind: str
    amount: int
    currency: str
    source: str


class Provider(Protocol):
    name: str
    method: str
    currencies: frozenset
    cost_bps: int

    def submit(self, instruction: Instruction) -> Result: ...

    def lookup(self, operation_id: str) -> Optional[Result]:
        """Final result, or None if the provider has no record of it."""


class SimulatedProvider:
    """In-memory provider for the demo and tests. No real money moves.

    `source` selects the outcome of an authorization:
      tok_ok        approved
      tok_decline   declined
      tok_timeout   processed, but the response is lost
      tok_lost      the request itself is lost
    Set `next_fault` to 'down', 'timeout' or 'lost' to break the next call.
    """

    def __init__(self, name, method, currencies, cost_bps):
        self.name = name
        self.method = method
        self.currencies = frozenset(currencies)
        self.cost_bps = cost_bps
        self.next_fault: Optional[str] = None
        self.records: dict[str, tuple[Instruction, Result]] = {}

    def submit(self, instruction: Instruction) -> Result:
        fault, self.next_fault = self.next_fault, None
        if fault is None and instruction.kind == "authorize":
            fault = {"tok_timeout": "timeout", "tok_lost": "lost"}.get(instruction.source)
        if fault == "down":
            raise ProviderUnavailable(self.name)
        if fault == "lost":
            raise ProviderTimeout(self.name)

        if instruction.operation_id not in self.records:
            declined = instruction.kind == "authorize" and instruction.source == "tok_decline"
            result = Result(False, "card_declined") if declined else Result(True)
            self.records[instruction.operation_id] = (instruction, result)
        if fault == "timeout":
            raise ProviderTimeout(self.name)
        return self.records[instruction.operation_id][1]

    def lookup(self, operation_id: str) -> Optional[Result]:
        record = self.records.get(operation_id)
        return record[1] if record else None

    def settlement_report(self) -> list[dict]:
        return [
            {"operation_id": i.operation_id, "kind": i.kind, "amount": i.amount, "currency": i.currency}
            for i, r in self.records.values()
            if r.succeeded and i.kind != "authorize"
        ]
