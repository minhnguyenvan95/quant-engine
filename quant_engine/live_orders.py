"""Persist each live order before sending and reconcile uncertain fills."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from .engine import RevisionConflict
from .error_logs import ErrorLogs
from .mt5_adapter import MT5Unavailable
from .mt5_execution import MAGIC, TradeBlocked, _quantity, broker_permissions, portfolio_order_comment, portfolio_tag, trade_comment
from .mt5_worker import MT5Busy
from .trading_blackouts import blackout_status


_UNRESOLVED = """(state IN ('PREPARED','UNKNOWN','PARTIAL') OR (
    state='DONE' AND json_extract(evidence,'$.source') IN ('portfolio_market','manual_sample')
    AND json_extract(evidence,'$.result.reconciled')=0
))"""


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


def _deal_order(deal):
    return (deal.get("time_msc") or (deal.get("time") or 0) * 1000, int(deal["ticket"]))


class LiveOrders:
    def __init__(self, storage):
        self.storage = storage
        self.error_logs = ErrorLogs(storage)

    @staticmethod
    def _result(row):
        evidence = json.loads(row["evidence"])
        request = evidence.get("request", {})
        tags = {key: request[key] for key in ("broker_comment", "portfolio_tags") if key in request}
        return {"id": row["intent_id"], "symbol": row["symbol"], "action": row["action"],
                "requested_volume": row["volume"], "status": row["state"], **tags, **evidence.get("result", {})}

    def manual_sample_positions(self, profile_id, positions):
        with self.storage.connect() as connection:
            rows = connection.execute(
                """SELECT action, symbol, evidence FROM broker_intents
                   WHERE account_id=? AND action IN ('buy','sell') AND state='DONE'
                     AND json_extract(evidence,'$.source')='manual_sample'
                     AND json_extract(evidence,'$.result.reconciled')=1""", (profile_id,),
            ).fetchall()
        openings = {}
        for row in rows:
            result = json.loads(row["evidence"])["result"]
            openings[result["order"]] = row["symbol"], 0 if row["action"] == "buy" else 1, _quantity(result["volume"])
        owned = []
        for position in positions:
            opening = openings.get(position.get("identifier"))
            if (opening and position.get("magic") == MAGIC and (position["symbol"], position["type"]) == opening[:2]
                    and _quantity(position["volume"]) <= opening[2]):
                owned.append(position)
        return owned

    def reconcile(self, profile_id, snapshot):
        positions, orders, deals = (snapshot.get(key) for key in ("positions", "orders", "deals"))
        if snapshot.get("history_complete") is not True or not all(map(_unique_tickets, (positions, orders, deals))):
            message = "MT5 returned an incomplete broker snapshot. Orders cannot be reconciled."
            self.error_logs.blockers("MT5 reconciliation", profile_id, None, {"snapshot": message})
            return {"current": False, "reason": message}
        unresolved = {}
        with self.storage.connect(write=True) as connection:
            pending = connection.execute(
                f"SELECT * FROM broker_intents WHERE account_id=? AND {_UNRESOLVED}",
                (profile_id,),
            ).fetchall()
            for row in pending:
                evidence = json.loads(row["evidence"])
                result, reason = self._reconcile_order(row, evidence, positions, orders, deals)
                if reason:
                    ticket = f" · ticket {row['ticket']}" if row["ticket"] else ""
                    unresolved[row["intent_id"]] = (
                        f"{row['symbol']} {row['action'].upper()} {row['volume']} lot{ticket} · {row['state']} · "
                        f"{reason} · request {row['intent_id']}"
                    )
                    continue
                connection.execute("UPDATE broker_intents SET state='DONE', evidence=? WHERE intent_id=?",
                                   (json.dumps({**evidence, "result": result}), row["intent_id"]))
        self.error_logs.blockers("MT5 reconciliation", profile_id, None, unresolved)
        return {
            "current": not unresolved, "unresolved_intents": len(unresolved),
            "positions": len(positions), "orders": len(orders), "deals": len(deals),
            "observed_at": snapshot["account"]["observed_at"],
            "reason": "An order outcome is unresolved in MT5." if unresolved else "Broker snapshot and order journal reconciled.",
        }

    def _reconcile_order(self, row, evidence, positions, orders, deals):
        if evidence.get("source") not in {"live_market", "risk_protection", "portfolio_market", "manual_sample"}:
            return None, "The journal does not identify this order source."
        request = evidence.get("request", {})
        if row["action"] == "cancel":
            if any(order["ticket"] == row["ticket"] for order in orders):
                return None, "The order is still pending at MT5."
            return {"reconciled": True, "pending_order_absent": True}, None
        receipt = evidence.get("result", {})
        order = receipt.get("order")
        comment = trade_comment(row["intent_id"], request)
        matches = [deal for deal in deals if deal.get("magic") == MAGIC
                   and (deal.get("order") == order if order not in (None, "0") else deal.get("comment") == comment)
                   and deal.get("symbol") == row["symbol"] and deal.get("type") in (0, 1)
                   and (not request.get("position_id") or deal.get("position_id") == request["position_id"])
                   and (row["action"] == "close" or deal["type"] == (0 if row["action"] == "buy" else 1))]
        if not matches:
            return None, "No matching deal is visible in the MT5 history."
        broker_order = matches[0].get("order")
        if broker_order in (None, "0") or any(deal.get("order") != broker_order for deal in matches):
            return None, "Matching deals do not have a unique broker order."
        if any(pending["ticket"] == broker_order for pending in orders):
            return None, f"Broker order {broker_order} is still pending."
        try:
            filled = sum((_quantity(deal.get("volume")) for deal in matches), Decimal(0))
        except TradeBlocked:
            return None, f"Broker order {broker_order} has an invalid fill volume."
        partial = (
            row["state"] == "PARTIAL" and order == broker_order
            and receipt.get("volume") is not None and 0 < Decimal(str(receipt["volume"])) <= filled < Decimal(row["volume"])
        )
        if filled != Decimal(row["volume"]) and not partial:
            return None, f"Broker order {broker_order} shows {filled} lot against {row['volume']} requested."
        if evidence["source"] in {"portfolio_market", "manual_sample"}:
            try:
                observed = self._portfolio_fill_observed(row["action"], request, positions, deals, matches, filled)
            except (KeyError, TradeBlocked):
                observed = False
            if not observed:
                return None, f"The current MT5 position does not confirm the fill for broker order {broker_order}."
        return {**receipt, "order": broker_order, "volume": float(filled), "reconciled": True, "partial": partial}, None

    @staticmethod
    def _portfolio_fill_observed(action, request, positions, deals, matches, filled):
        if action == "close":
            position_id = request.get("position_id")
            side = request.get("position_side")
            if not position_id or any(deal.get("entry") != 1 or (side is not None and deal["type"] == side)
                                      for deal in matches):
                return False
            last_fill = max(map(_deal_order, matches))
            later_exits = sum(
                (_quantity(deal["volume"]) for deal in deals if deal.get("position_id") == position_id
                 and deal.get("entry") in (1, 3) and deal.get("type") == matches[0]["type"]
                 and _deal_order(deal) > last_fill),
                Decimal(0),
            )
            remaining = _quantity(request["expected_volume"]) - filled - later_exits
            side = 1 - matches[0]["type"]
        else:
            position_id = matches[0]["order"]
            if any(deal.get("entry") != 0 or deal.get("position_id") != position_id for deal in matches):
                return False
            side = 0 if action == "buy" else 1
            exited = sum((_quantity(deal["volume"]) for deal in deals if deal.get("position_id") == position_id
                          and deal.get("entry") in (1, 3) and deal.get("type") == 1 - side), Decimal(0))
            remaining = filled - exited
        actual = [row for row in positions if row.get("identifier") == position_id]
        if len(actual) > 1 or remaining < 0:
            return False
        return (not actual if remaining == 0 else
                bool(actual) and actual[0].get("type") == side and _quantity(actual[0]["volume"]) == remaining)

    def submit(self, profile, intent, reader, snapshot, risk, *, protective=False, portfolio=False, sample=False):
        identity = profile["id"]
        account = snapshot["account"]
        source = ("manual_sample" if sample else "risk_protection" if protective else
                  "portfolio_market" if portfolio else "live_market")
        with self.storage.connect(write=True) as connection:
            existing = connection.execute("SELECT * FROM broker_intents WHERE intent_id=?", (intent["id"],)).fetchone()
            if existing:
                evidence = json.loads(existing["evidence"])
                if existing["account_id"] != identity or evidence.get("source") != source or (
                    not portfolio and not sample and evidence.get("request") != intent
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
            if sample and (protective or portfolio or not intent.get("execution_until")):
                raise TradeBlocked("A sample request requires a fresh execution snapshot.")
            if portfolio:
                members = sorted(intent.get("allocation_deltas") or [intent["allocation_id"]])
                intent = {**intent, "broker_comment": portfolio_order_comment(intent["id"], members),
                          "portfolio_tags": {key: portfolio_tag(key) for key in members}}
            if sample:
                intent = {**intent, "broker_comment": portfolio_order_comment(intent["id"], ["manual-sample"])}
            if portfolio and opens:
                revisions = intent.get("portfolio_shas", [intent.get("portfolio_sha")])
                if not revisions or any(connection.execute(
                    "SELECT 1 FROM portfolios WHERE sha256=? AND deleted_at IS NULL", (revision,),
                ).fetchone() is None for revision in revisions):
                    raise TradeBlocked("A portfolio was deleted before its order could be dispatched.")
            if connection.execute(
                f"SELECT 1 FROM broker_intents WHERE account_id=? AND symbol=? AND {_UNRESOLVED}",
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
                 json.dumps({"source": source, "request": intent})),
            )
        try:
            payload = intent
            if opens:
                observed_at = datetime.fromisoformat(account["observed_at"])
                expiry = min(observed_at + timedelta(seconds=15), datetime.fromisoformat(risk["reset_at_utc"]))
                if portfolio or sample:
                    expiry = min(expiry, datetime.fromisoformat(intent["execution_until"]))
                payload = {**intent, "balance": account["balance"], "risk_expires_at": expiry.isoformat(),
                           "equity_floor": risk["equity_floor"]}
            result = reader.trade(payload)
        except MT5Busy:
            result = {"status": "REJECTED", "stage": "connection", "message": "MT5 is busy. The order was not sent."}
        except MT5Unavailable:
            result = {"status": "UNKNOWN", "stage": "worker communication",
                      "message": "The MT5 worker did not return an order result."}
        except Exception as exc:
            self.error_logs.record("MT5 order", (
                f"{intent['action'].upper()} {intent['volume']} lot · {source} · Worker failed "
                f"({type(exc).__name__}) before the outcome could be verified · request {intent['id']}"
            ), profile_id=identity, symbol=intent["symbol"])
            raise
        status = result["status"]
        result = {key: value for key, value in result.items() if key != "status"}
        if (portfolio or sample) and status == "DONE":
            result["reconciled"] = False
        with self.storage.connect(write=True) as connection:
            connection.execute(
                "UPDATE broker_intents SET state=?, evidence=json_set(evidence, '$.result', json(?)) "
                "WHERE intent_id=? AND state='PREPARED'",
                (status, json.dumps(result), intent["id"]),
            )
            row = connection.execute("SELECT * FROM broker_intents WHERE intent_id=?", (intent["id"],)).fetchone()
            return self._result(row)
