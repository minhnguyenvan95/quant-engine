"""Persist each live order before sending and reconcile uncertain fills."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from .engine import RevisionConflict
from .mt5_adapter import MT5Unavailable
from .mt5_execution import MAGIC, TradeBlocked, _quantity, broker_permissions
from .mt5_worker import MT5Busy
from .trading_blackouts import blackout_status


def order_input(body):
    intent_id, symbol, action = (body.get(key) for key in ("id", "symbol", "action"))
    ticket = body.get("ticket", "")
    revision = body.get("revision")
    if (not isinstance(intent_id, str) or not re.fullmatch(r"[a-f0-9]{32}", intent_id)
            or not isinstance(symbol, str) or not re.fullmatch(r"[\x21-\x7E]{1,32}", symbol)
            or action not in ("buy", "sell", "close") or type(revision) is not int
            or not isinstance(ticket, str) or (action == "close" and not re.fullmatch(r"[1-9][0-9]{0,19}", ticket))
            or (action != "close" and ticket) or body.get("confirmed") is not True):
        raise TradeBlocked("Review and confirm a valid market order for this account.")
    return {"id": intent_id, "symbol": symbol, "action": action, "ticket": ticket,
            "volume": format(_quantity(body.get("volume")).normalize(), "f"), "revision": revision}


def _unique_tickets(rows):
    if not isinstance(rows, list):
        return False
    tickets = [row.get("ticket") for row in rows if isinstance(row, dict)]
    return (
        len(tickets) == len(rows)
        and all(isinstance(ticket, str) and re.fullmatch(r"[1-9][0-9]{0,19}", ticket) for ticket in tickets)
        and len(set(tickets)) == len(rows)
    )


class LiveOrders:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def _result(row):
        return {"id": row["intent_id"], "symbol": row["symbol"], "action": row["action"],
                "requested_volume": row["volume"], "status": row["state"], **json.loads(row["evidence"]).get("result", {})}

    def reconcile(self, profile_id, snapshot):
        positions, orders, deals = (snapshot.get(key) for key in ("positions", "orders", "deals"))
        if snapshot.get("history_complete") is not True or not all(map(_unique_tickets, (positions, orders, deals))):
            return {"current": False, "reason": "MT5 returned an incomplete broker snapshot."}
        with self.storage.connect(write=True) as connection:
            pending = connection.execute(
                "SELECT * FROM broker_intents WHERE account_id=? AND state IN ('PREPARED','UNKNOWN','PARTIAL')",
                (profile_id,),
            ).fetchall()
            for row in pending:
                evidence = json.loads(row["evidence"])
                if evidence.get("source") not in {"live_market", "risk_protection", "portfolio_market"}:
                    continue
                request = evidence.get("request", {})
                if row["action"] == "cancel":
                    if not any(order["ticket"] == row["ticket"] for order in orders):
                        connection.execute(
                            "UPDATE broker_intents SET state='DONE', evidence=json_set(evidence,'$.result',json(?)) WHERE intent_id=?",
                            (json.dumps({"reconciled": True, "pending_order_absent": True}), row["intent_id"]),
                        )
                    continue
                matches = [deal for deal in deals if deal.get("magic") == MAGIC
                           and deal.get("comment") == "QE-" + row["intent_id"][:24]
                           and deal.get("symbol") == row["symbol"] and deal.get("type") in (0, 1)
                           and (not request.get("position_id") or deal.get("position_id") == request["position_id"])
                           and (row["action"] == "close" or deal["type"] == (0 if row["action"] == "buy" else 1))]
                if (not matches or len({deal.get("order") for deal in matches}) != 1
                        or matches[0].get("order") in (None, "0") or any(deal.get("volume") is None for deal in matches)):
                    continue
                filled = sum((Decimal(str(deal["volume"])) for deal in matches), Decimal(0))
                broker_order = matches[0]["order"]
                receipt = evidence.get("result", {})
                partial = (
                    row["state"] == "PARTIAL" and receipt.get("order") == broker_order
                    and receipt.get("volume") is not None and filled == Decimal(str(receipt["volume"]))
                    and 0 < filled < Decimal(row["volume"]) and not any(order["ticket"] == broker_order for order in orders)
                )
                if filled != Decimal(row["volume"]) and not partial:
                    continue
                result = {"order": broker_order, "volume": float(filled), "reconciled": True, "partial": partial}
                connection.execute("UPDATE broker_intents SET state='DONE', evidence=? WHERE intent_id=?",
                                   (json.dumps({**evidence, "result": result}), row["intent_id"]))
            unresolved = connection.execute(
                "SELECT count(*) FROM broker_intents WHERE account_id=? AND state IN ('PREPARED','UNKNOWN','PARTIAL')",
                (profile_id,),
            ).fetchone()[0]
        return {
            "current": unresolved == 0, "unresolved_intents": unresolved,
            "positions": len(positions), "orders": len(orders), "deals": len(deals),
            "observed_at": snapshot["account"]["observed_at"],
            "reason": "An order outcome is unresolved in MT5." if unresolved else "Broker snapshot and order journal reconciled.",
        }

    def submit(self, profile, intent, reader, snapshot, risk, *, protective=False, portfolio=False):
        identity = profile["id"]
        account = snapshot["account"]
        with self.storage.connect(write=True) as connection:
            existing = connection.execute("SELECT * FROM broker_intents WHERE intent_id=?", (intent["id"],)).fetchone()
            if existing:
                evidence = json.loads(existing["evidence"])
                if existing["account_id"] != identity or (portfolio and evidence.get("source") != "portfolio_market") or (
                    not portfolio and evidence.get("request") != intent
                ):
                    raise RevisionConflict("Order ID has already been used")
                return self._result(existing)
            if not broker_permissions(account):
                raise TradeBlocked("Enable Algo Trading and Python trading in MT5, then reconnect the real account.")
            opens = intent["action"] in ("buy", "sell")
            if opens and risk.get("phase") != "active":
                raise TradeBlocked(risk.get("reason") or "Daily risk must be verified before opening a trade.")
            if protective and (opens or not intent.get("protect_until")):
                raise TradeBlocked("A protective request must close exposure or cancel an order.")
            if portfolio and (protective or not intent.get("execution_until") or not intent.get("allocation_id")):
                raise TradeBlocked("A portfolio request requires a valid allocation and execution window.")
            if portfolio and opens and connection.execute(
                "SELECT 1 FROM portfolios WHERE sha256=? AND deleted_at IS NULL", (intent.get("portfolio_sha"),),
            ).fetchone() is None:
                raise TradeBlocked("The portfolio was deleted before its order could be dispatched.")
            if connection.execute(
                "SELECT 1 FROM broker_intents WHERE account_id=? AND symbol=? AND state IN ('PREPARED','UNKNOWN','PARTIAL')",
                (identity, intent["symbol"]),
            ).fetchone():
                raise TradeBlocked("An earlier order for this symbol is unresolved. Check its result in MT5 before sending another.")
            now = datetime.now(timezone.utc)
            if portfolio:
                blackout = blackout_status(connection, now)
                if blackout["active_until"] or (intent.get("manual_blackout_schedule") and not blackout["enabled"]):
                    raise TradeBlocked("The current manual blackout schedule pauses automated orders.")
                if blackout["next_start"] and blackout["next_start"] < datetime.fromisoformat(intent["execution_until"]):
                    intent = {**intent, "execution_until": blackout["next_start"].isoformat()}
            recent = connection.execute(
                "SELECT count(*) FROM broker_intents WHERE account_id=? AND prepared_at>=?",
                (identity, (now - timedelta(hours=24)).isoformat()),
            ).fetchone()[0]
            if recent >= (1900 if protective or not opens else 1500):
                raise TradeBlocked("The local rolling 24-hour trading request limit has been reached.")
            connection.execute(
                "INSERT INTO broker_intents VALUES (?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?, ?)",
                (intent["id"], identity, intent["symbol"], intent["action"], intent["ticket"], intent["volume"],
                 now.isoformat(), intent["revision"],
                 json.dumps({"source": "risk_protection" if protective else "portfolio_market" if portfolio else "live_market",
                             "request": intent})),
            )
        try:
            payload = intent
            if opens:
                observed_at = datetime.fromisoformat(account["observed_at"])
                expiry = min(observed_at + timedelta(seconds=15), datetime.fromisoformat(risk["reset_at_utc"]))
                if portfolio:
                    expiry = min(expiry, datetime.fromisoformat(intent["execution_until"]))
                payload = {**intent, "balance": account["balance"], "risk_expires_at": expiry.isoformat(),
                           "equity_floor": risk["equity_floor"]}
            result = reader.trade(payload)
        except MT5Busy:
            result = {"status": "REJECTED", "message": "MT5 is busy. The order was not sent."}
        except MT5Unavailable:
            result = {"status": "UNKNOWN"}
        status = result["status"]
        result = {key: value for key, value in result.items() if key != "status"}
        with self.storage.connect(write=True) as connection:
            connection.execute(
                "UPDATE broker_intents SET state=?, evidence=json_set(evidence, '$.result', json(?)) "
                "WHERE intent_id=? AND state='PREPARED'",
                (status, json.dumps(result), intent["id"]),
            )
            row = connection.execute("SELECT * FROM broker_intents WHERE intent_id=?", (intent["id"],)).fetchone()
            return self._result(row)
