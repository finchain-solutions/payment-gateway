from .db import Database


def reconcile(db: Database, provider: str, report: list[dict]) -> list[dict]:
    """Compare a provider settlement report with our settled operations.
    Returns the differences; an empty list means both sides agree."""
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT o.id, o.kind, o.amount, p.currency FROM operations o"
            " JOIN payments p ON p.id = o.payment_id"
            " WHERE o.provider = ? AND o.state = 'succeeded' AND o.kind <> 'authorize'",
            (provider,),
        ).fetchall()
    ours = {r["id"]: (r["kind"], r["amount"], r["currency"]) for r in rows}
    issues = []
    seen = set()
    for line in report:
        operation_id = line["operation_id"]
        theirs = (line["kind"], line["amount"], line["currency"])
        if operation_id in seen:
            issues.append({"operation_id": operation_id, "issue": "duplicate_in_report"})
        elif operation_id not in ours:
            issues.append({"operation_id": operation_id, "issue": "missing_in_ledger"})
        elif ours[operation_id] != theirs:
            issues.append({"operation_id": operation_id, "issue": "mismatch"})
        seen.add(operation_id)
    issues += [{"operation_id": i, "issue": "missing_at_provider"} for i in ours if i not in seen]
    return issues
