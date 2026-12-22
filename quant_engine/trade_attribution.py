"""Attach verified portfolio allocations to broker fills."""

import json
from decimal import DecimalException

from .ledger import decimal
from .live_feed import SYMBOL
from .live_netting import NET_ALLOCATION
from .mt5_execution import MAGIC


def attribute_deals(storage, profile, deals):
    """Match confirmed position origins and exact, attributed shared fills."""
    if not deals:
        return deals
    with storage.connect() as db:
        intents = db.execute(
            """SELECT intent_id, symbol, action, evidence FROM broker_intents
               WHERE account_id=? AND state='DONE' AND json_extract(evidence,'$.result.reconciled')=1
                 AND json_extract(evidence,'$.source') IN ('portfolio_market','manual_sample')""", (profile["id"],),
        ).fetchall()
        openings = db.execute(
            "SELECT opening FROM live_portfolio_deals WHERE account_id=? AND opening IS NOT NULL", (profile["id"],),
        ).fetchall()
        events = db.execute(
            "SELECT event_id, evidence FROM live_net_events WHERE account_id=? AND event_id LIKE 'deal:%'", (profile["id"],),
        ).fetchall()
        shared = db.execute("SELECT state FROM live_net_books WHERE account_id=?", (profile["id"],)).fetchone()
        names = {row["sha256"]: row["portfolio_id"] for row in db.execute("SELECT sha256, portfolio_id FROM portfolios")}

    members = {row["allocation_id"]: {"portfolio_id": row.get("portfolio_id") or names.get(row["sha256"]),
                                      "sha256": row["sha256"]}
               for row in profile["allocations"] if row.get("allocation_id")}
    receipts, closes = {}, {}
    for row in intents:
        evidence = json.loads(row["evidence"])
        request = evidence["request"]
        for key, member in request.get("allocation_members", {}).items():
            members.setdefault(key, member)
        key, sha = request.get("allocation_id"), request.get("portfolio_sha")
        if key and sha:
            members.setdefault(key, {"portfolio_id": names.get(sha), "sha256": sha})
        order = evidence["result"].get("order")
        if row["action"] in ("buy", "sell") and order not in (None, "0"):
            receipts[order] = (row, "manual-sample" if evidence["source"] == "manual_sample" else key)
        elif row["action"] == "close" and order not in (None, "0") and key and not request.get("allocation_deltas"):
            closes[order] = (key, request.get("position_id"))

    origins = {}
    for deal in (*deals, *(json.loads(row["opening"]) for row in openings)):
        order = deal.get("order")
        if order not in receipts or order != deal.get("position_id") or deal.get("entry") != 0:
            continue
        row, key = receipts[order]
        if deal.get("magic") == MAGIC and deal.get("symbol") == row["symbol"] and deal.get("type") == (row["action"] == "sell"):
            origins[order] = key, row["symbol"]

    binding = [profile.get(field) for field in ("login", "server", "currency")]
    shared_fills = ({row["event_id"][5:]: json.loads(row["evidence"]) for row in events}
                    if shared and json.loads(shared["state"])["binding"] == binding else {})
    for deal in deals:
        if deal.get("entry") not in (0, 1, 3) or deal.get("type") not in (0, 1):
            continue
        position = deal.get("position_id")
        key, symbol = origins.get(position, (None, None))
        event = shared_fills.get(deal.get("ticket"), {})
        if event.get("parts") and deal.get("symbol") == SYMBOL:
            portions = event["parts"]
        elif key not in (None, NET_ALLOCATION) and deal.get("symbol") == symbol:
            direct_close = deal.get("magic") == MAGIC and closes.get(deal.get("order")) == (key, position)
            opening = deal.get("entry") == 0
            if opening and (deal.get("order") != position or deal.get("magic") != MAGIC):
                continue
            if not (opening or direct_close or not shared or event.get("legacy") or key == "manual-sample"):
                continue
            try:
                portions = {key: decimal(deal.get("volume")) * (1 if deal["type"] == 0 else -1)}
            except (DecimalException, ValueError):
                continue
        else:
            continue
        deal["portfolio_allocations"] = [
            {"allocation_id": member, **members.get(member, {}), "lots": float(lots)}
            for member, value in portions.items() if (lots := decimal(value))
        ]
        for portion in deal["portfolio_allocations"]:
            if portion["allocation_id"] == "manual-sample":
                portion["portfolio_id"] = "Manual Portfolio Sample"
            elif not portion.get("portfolio_id"):
                portion["portfolio_id"] = names.get(portion.get("sha256"))
    return deals
