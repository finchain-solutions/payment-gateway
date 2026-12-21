import time
from collections import defaultdict


class UnbalancedJournal(ValueError):
    pass


def post(conn, reference: str, entries: list[tuple[str, str, int]]) -> None:
    """Write one balanced journal. `entries` is (account, currency, amount),
    debits positive and credits negative. `reference` is unique, so posting
    the same business event twice raises instead of double counting."""
    totals: dict[str, int] = defaultdict(int)
    for _, currency, amount in entries:
        if type(amount) is not int:
            raise TypeError("ledger amounts must be integers in minor units")
        totals[currency] += amount
    if not entries or any(totals.values()):
        raise UnbalancedJournal(reference)

    journal_id = conn.execute(
        "INSERT INTO journals (reference, created_at) VALUES (?, ?)", (reference, time.time())
    ).lastrowid
    conn.executemany(
        "INSERT INTO entries (journal_id, account, currency, amount) VALUES (?, ?, ?, ?)",
        [(journal_id, a, c, n) for a, c, n in entries if n != 0],
    )


def balances(conn, account: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT currency, SUM(amount) AS total FROM entries WHERE account = ? GROUP BY currency",
        (account,),
    )
    return {r["currency"]: r["total"] for r in rows}


def trial_balance(conn) -> dict[str, int]:
    """Sum of every entry per currency. Anything but zero is a bug."""
    rows = conn.execute("SELECT currency, SUM(amount) AS total FROM entries GROUP BY currency")
    return {r["currency"]: r["total"] for r in rows}
