"""Liquidate only MT5 exposure traced to this engine's order journal."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from uuid import uuid4

from .live_readiness import allowed_reduction_until, verified_ftmo_policy
from .mt5_execution import MAGIC, TradeBlocked, _quantity, broker_permissions, portfolio_order_comment, portfolio_tag


class ConnectedProtection:
    def __init__(self, storage, live_orders):
        self.storage = storage
        self.live_orders = live_orders

    def state(self, profile_id):
        with self.storage.connect() as db:
            row = db.execute("SELECT state FROM protection_state WHERE account_id=?", ("mt5:" + profile_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _save(self, profile_id, state, now):
        with self.storage.connect(write=True) as db:
            db.execute(
                "INSERT INTO protection_state VALUES (?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at",
                ("mt5:" + profile_id, json.dumps(state), now.isoformat()),
            )

    def _owned(self, profile_id, snapshot):
        with self.storage.connect() as db:
            rows = db.execute(
                "SELECT intent_id, symbol, action, evidence FROM broker_intents "
                "WHERE account_id=? AND state IN ('DONE','PARTIAL','UNKNOWN') AND action IN ('buy','sell')",
                (profile_id,),
            ).fetchall()
            saved_entries = db.execute(
                "SELECT position_id, ticket, opening FROM live_portfolio_deals WHERE account_id=? AND opening IS NOT NULL",
                (profile_id,),
            ).fetchall()
        known_tickets = {deal.get("ticket") for deal in snapshot["deals"]}
        deals = [*snapshot["deals"], *(json.loads(row["opening"]) for row in saved_entries if row["ticket"] not in known_tickets)]
        receipts = {}
        for row in rows:
            evidence = json.loads(row["evidence"])
            result = evidence.get("result", {})
            if evidence.get("source") in {"live_market", "portfolio_market", "manual_sample"} and result.get("order") not in (None, "0"):
                receipts[result["order"]] = {**row, "payload": evidence}
        positions, orders = [], []
        unattributed = 0
        for position in snapshot["positions"]:
            if position.get("magic") != MAGIC:
                continue
            position_id = position.get("identifier")
            receipt = receipts.get(position_id)
            entries = [deal for deal in deals if deal.get("position_id") == position_id
                       and deal.get("type") in (0, 1) and deal.get("entry") in (0, 2)]
            if not (
                receipt is not None and receipt["symbol"] == position["symbol"]
                and position.get("type") == (0 if receipt["action"] == "buy" else 1)
                and entries and all(
                    deal.get("entry") == 0 and deal.get("order") == position_id and deal.get("magic") == MAGIC
                    and deal.get("symbol") == position["symbol"] and deal.get("type") == position["type"]
                    and deal.get("volume") is not None
                    for deal in entries
                )
            ):
                unattributed += 1
                continue
            try:
                lots = _quantity(position.get("volume"))
                filled = sum((_quantity(deal["volume"]) for deal in entries), Decimal(0))
            except TradeBlocked:
                unattributed += 1
                continue
            if lots > filled:
                unattributed += 1
                continue
            request = receipt["payload"].get("request", {})
            members = list(request.get("allocation_deltas") or request.get("portfolio_tags") or ())
            if not members and receipt["payload"]["source"] == "portfolio_market" and request.get("allocation_id"):
                members = [request["allocation_id"]]
            positions.append({**position, "portfolio_members": members})
        for order in snapshot["orders"]:
            if order.get("magic") != MAGIC:
                continue
            receipt = receipts.get(order["ticket"])
            if receipt is not None and receipt["symbol"] == order["symbol"]:
                orders.append(order)
            else:
                unattributed += 1
        return positions, orders, unattributed

    def observe(self, profile, snapshot, risk, reconciliation, reader, *, now=None):
        now = now or datetime.now(timezone.utc)
        identity, account = profile["id"], snapshot["account"]
        observed = datetime.fromisoformat(account["observed_at"])
        previous = self.state(identity)
        has_window = allowed_reduction_until(profile, "US100.cash", now) is not None
        approved = (
            verified_ftmo_policy(profile) in {"ftmo_2_step", "ftmo_2_step_swing_3pct"}
            and has_window
            and broker_permissions(account) and account.get("account_mode") == "hedging"
            and risk.get("data_verified") is True and bool(risk.get("ftmo_equity_floors"))
            and 0 <= (now - observed).total_seconds() < 15
        )
        if not approved or reconciliation.get("current") is not True:
            return {"ready": False, "phase": previous.get("phase", "unverified"),
                    "reason": "Verified FTMO terms, fresh risk data and reconciled hedging exposure are required."}
        triggered = risk.get("phase") in {"paused_daily_loss", "paused_maximum_loss"}
        if not triggered and previous.get("phase") != "flattening":
            return {"ready": True, "phase": "monitoring"}
        positions, orders, unattributed = self._owned(identity, snapshot)
        pending = {"ready": unattributed == 0, "phase": "flattening", "positions": len(positions),
                   "orders": len(orders), "unattributed": unattributed}
        if not positions and not orders and not unattributed:
            result = {"ready": True, "phase": "verified_flattened", "positions": 0, "orders": 0}
            if previous != result:
                self._save(identity, result, now)
            return result
        retry_at = previous.get("retry_at")
        if (retry_at and now < datetime.fromisoformat(retry_at)) or not (positions or orders):
            result = {**pending, "retry_at": retry_at}
            if previous != result:
                self._save(identity, result, now)
            return result
        self._save(identity, pending, now)
        action = "cancel" if orders else "close"
        target = min(orders or positions, key=lambda row: (row["symbol"], int(row["ticket"])))
        context = {"action": action, "ticket": target["ticket"], "symbol": target["symbol"],
                   "volume": str(target["volume"]) if action == "close" else "0"}
        allowed_until = allowed_reduction_until(profile, target["symbol"], now)
        if allowed_until is None:
            return {**pending, "ready": False, "blocked_order": context,
                    "reason": "The verified FTMO window does not cover the protected symbol."}
        intent = {
            **context, "id": uuid4().hex, "revision": profile["revision"], "position_id": target.get("identifier"),
            "protect_until": min(observed + timedelta(seconds=15), allowed_until).isoformat(),
        }
        if action == "close" and target["portfolio_members"]:
            members = target["portfolio_members"]
            intent["broker_comment"] = portfolio_order_comment(intent["id"], members)
            intent["portfolio_tags"] = {key: portfolio_tag(key) for key in members}
        try:
            sent = self.live_orders.submit(profile, intent, reader, snapshot, risk, protective=True)
            result = {**pending, "last_outcome": sent["status"],
                      "retry_at": (now + timedelta(seconds=30)).isoformat() if sent["status"] == "REJECTED" else None}
        except TradeBlocked as exc:
            result = {**pending, "ready": False, "reason": str(exc), "blocked_order": context,
                      "retry_at": (now + timedelta(seconds=30)).isoformat()}
        self._save(identity, result, now)
        return result
