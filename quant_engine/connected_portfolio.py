"""Background M1 portfolio decisions, using the same journal and broker checks as live orders."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from threading import Lock

import pandas as pd

from .execution import Instrument
from .ledger import decimal
from .live_feed import LiveFeed, SYMBOL, contract_snapshot
from .live_readiness import reviewed_execution_window
from .mt5_adapter import MT5Unavailable
from .mt5_execution import MAGIC, TradeBlocked, _quantity


LOG = logging.getLogger(__name__)
ACTION_RESERVE = timedelta(minutes=5)


def _money(deal):
    return sum((decimal(deal[field]) for field in ("profit", "commission", "fee", "swap")), Decimal(0))


def portfolio_book(storage, profile, snapshot):
    """Sync acknowledged openings and portfolio cash flows from the complete broker window."""
    identity = profile["id"]
    observed = snapshot["account"]["observed_at"]
    with storage.connect(write=True) as db:
        past = db.execute("SELECT observed_at FROM live_portfolio_coverage WHERE account_id=?", (identity,)).fetchone()
        records = db.execute(
            """SELECT intent_id, action, symbol, evidence FROM broker_intents
               WHERE account_id=? AND action IN ('buy','sell') AND state IN ('DONE','PARTIAL') 
                 AND json_extract(evidence,'$.source')='portfolio_market'""", (identity,),
        ).fetchall()
        if records and (past is None or past[0] < snapshot["history_from_utc"]):
            raise TradeBlocked("The portfolio deal ledger has a coverage gap and needs broker reconciliation.")
        receipts = {}
        for row in records:
            payload = json.loads(row["evidence"])
            ticket = payload.get("result", {}).get("order")
            if ticket in (None, "0") or ticket in receipts:
                raise TradeBlocked("A portfolio opening is missing its unique broker order reference.")
            receipts[ticket] = (row, payload["request"]["allocation_id"])
        for deal in snapshot["deals"]:
            position_id = deal.get("position_id")
            if position_id not in receipts:
                if records and deal.get("symbol") == SYMBOL and deal.get("type") not in (0, 1) and _money(deal):
                    raise TradeBlocked("An instrument cash posting could not be attributed to a portfolio.")
                continue
            row, allocation_id = receipts[position_id]
            opening = None
            if deal.get("entry") in (0, 2) and deal.get("type") in (0, 1):
                if (deal["entry"] != 0 or deal.get("order") != position_id or deal.get("magic") != MAGIC
                        or deal.get("comment") != "QE-" + row["intent_id"][:24] or deal.get("symbol") != row["symbol"]
                        or deal.get("type") != (0 if row["action"] == "buy" else 1)):
                    raise TradeBlocked("The live position has an unverified opening deal.")
                opening = json.dumps({key: deal[key] for key in
                                      ("entry", "order", "position_id", "magic", "comment", "symbol", "type", "volume")})
            db.execute(
                """INSERT INTO live_portfolio_deals VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_id,ticket) DO UPDATE SET amount=excluded.amount,opening=excluded.opening""",
                (identity, deal["ticket"], position_id, allocation_id, str(_money(deal)), opening),
            )
        db.execute(
            """INSERT INTO live_portfolio_coverage VALUES (?,?)
               ON CONFLICT(account_id) DO UPDATE SET observed_at=excluded.observed_at
               WHERE excluded.observed_at>=live_portfolio_coverage.observed_at""", (identity, observed),
        )
        amounts = db.execute(
            "SELECT allocation_id, amount, position_id, opening FROM live_portfolio_deals WHERE account_id=?",
            (identity,),
        ).fetchall()
    equity, proof = {}, set()
    for entry in amounts:
        identity = entry["allocation_id"]
        equity[identity] = equity.get(identity, Decimal(0)) + decimal(entry["amount"])
        if entry["opening"]:
            proof.add(entry["position_id"])
    if set(receipts) - proof:
        raise TradeBlocked("A portfolio opening still awaits confirmation in broker deal history.")
    return {position_id: allocation for position_id, (_, allocation) in receipts.items()}, equity


def order_for_target(positions, desired, instrument):
    """Reduce existing hedging tickets before adding or reversing net exposure."""
    held = sum((_quantity(row["volume"]) * (1 if row["type"] == 0 else -1) for row in positions), Decimal(0))
    minimum = decimal(instrument.volume_min)
    opposite = [row for row in positions if desired == 0 or (row["type"] == 0) != (desired > 0)]
    if opposite:
        holding = min(opposite, key=lambda row: int(row["ticket"]))
        return "close", _quantity(holding["volume"]), holding
    change = desired - held
    if abs(change) < minimum:
        return None
    if abs(desired) > abs(held):
        return "buy" if change > 0 else "sell", abs(change), None
    holding = min(positions, key=lambda row: int(row["ticket"]))
    full = _quantity(holding["volume"])
    quantity = min(abs(change), full)
    if 0 < full - quantity < minimum:
        quantity = full
    return ("close", quantity, holding) if quantity >= minimum else None


class ConnectedPortfolio:
    def __init__(self, storage, registry, feed_directory, live_orders):
        self.storage = storage
        self.registry = registry
        self.feed_directory = feed_directory
        self.live_orders = live_orders
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mt5-signal")
        self.lock = Lock()
        self.pending = {}
        self.feeds = {}

    def close(self):
        with self.lock:
            self.stopping = True
        self.pool.shutdown(wait=True, cancel_futures=True)

    def _calculate(self, profile_id, archive_mapping, allocation, stamp, start, reader):
        artifact = self.registry.get(allocation["sha256"])
        adapter = self.registry.signal_adapter(allocation["sha256"])
        feed_key = profile_id, archive_mapping["archive_digest"], allocation["sha256"]
        with self.lock:
            feed = self.feeds.get(feed_key)
        if feed is None:
            feed = LiveFeed.open(self.feed_directory, archive_mapping, json.dumps(artifact["metadata"]))
            with self.lock:
                self.feeds = {key: value for key, value in self.feeds.items() if key[0] != profile_id}
                self.feeds[feed_key] = feed
        market = reader.instrument(SYMBOL)
        if contract_snapshot(market) != archive_mapping["contract"]:
            raise TradeBlocked("The live US100 contract changed after verification.")
        quote = market.get("quote")
        if not quote or not quote["current"] or market["contract"]["trade_mode"] != 4:
            raise TradeBlocked("MT5 did not confirm a fresh, tradable US100 quote.")
        bars = feed.completed(reader, stamp, start)
        target = adapter.target(bars, as_of_open=stamp, allocated_equity=1)
        spec = archive_mapping["contract"]
        instrument = Instrument(spec["trade_contract_size"], spec["volume_min"], spec["volume_step"], spec["volume_max"])
        return target["net_target"], instrument, quote

    def cycle(self, profile, snapshot, risk, reader, *, now=None, blackout=None):
        now = now or datetime.now(timezone.utc)
        identity = profile["id"]
        stamp = pd.Timestamp(now).floor("min")
        status = {"status": "blocked", "last_cycle_at": now.isoformat()}
        try:
            return self._cycle(profile, snapshot, risk, reader, now, stamp, status, blackout or {})
        except (KeyError, ValueError, MT5Unavailable, ArithmeticError, OSError) as exc:
            return {**status, "reason": str(exc) or "The portfolio evaluation could not be verified."}
        except Exception:
            LOG.exception("Live portfolio decision failed for %s", identity)
            return {**status, "reason": "The portfolio evaluation failed."}

    def _cycle(self, profile, snapshot, risk, reader, now, stamp, status, blackout):
        identity = profile["id"]
        intent_id = hashlib.sha256(f"portfolio:{identity}:{stamp.isoformat()}".encode()).hexdigest()[:32]
        allocations = [row for row in profile["allocations"] if row["enabled"]]
        if blackout.get("active_until"):
            raise TradeBlocked("The automated portfolio is inside a trading blackout.")
        window = reviewed_execution_window(profile, SYMBOL, now)
        manual_schedule = window is None and blackout.get("enabled") and profile.get("stage") in {"challenge", "verification"}
        if window is None and not manual_schedule:
            raise TradeBlocked("No reviewed US100 execution window is open.")
        origins, equity_by_allocation = portfolio_book(self.storage, profile, snapshot)
        book = [row for row in snapshot["positions"] if row["symbol"] == SYMBOL]
        owned = [row for row in book if row.get("identifier") in origins and row.get("magic") == MAGIC]
        if len(allocations) > 1:
            raise TradeBlocked("Live lot attribution supports one enabled allocation per account and symbol.")
        stopping = not allocations or (window is not None and window[1] - now <= ACTION_RESERVE)
        if stopping and not owned:
            return {**status, "status": "waiting", "reason": "No portfolio exposure to reduce in this window."}
        with self.storage.connect() as db:
            if db.execute("SELECT 1 FROM broker_intents WHERE account_id=? AND intent_id=?", (identity, intent_id)).fetchone():
                return {**status, "status": "tracking", "signal_at": stamp.isoformat()}
        if any(row["symbol"] == SYMBOL for row in snapshot["orders"]):
            raise TradeBlocked("A US100 pending order must be reconciled before changing portfolio exposure.")
        if any(row.get("type") not in (0, 1) for row in owned):
            raise TradeBlocked("The broker returned an unsupported US100 position side.")
        allocation = allocations[0] if allocations else None
        allocation_id = allocation.get("allocation_id") if allocation else origins[owned[0]["identifier"]]
        if not allocation_id:
            raise TradeBlocked("The portfolio allocation is missing its execution identity.")
        if not stopping and (len(owned) != len(book)
                             or any(origins[row["identifier"]] != allocation_id for row in owned)):
            raise TradeBlocked("Existing US100 exposure belongs to a different allocation or was entered outside this portfolio.")
        mapping = profile["mappings"]["US100"]
        if not stopping and mapping.get("portfolio_sha") != allocation["sha256"]:
            raise TradeBlocked("Attach an archive verified for this exact portfolio revision.")
        spec = mapping["contract"]
        instrument = Instrument(spec["trade_contract_size"], spec["volume_min"], spec["volume_step"], spec["volume_max"])
        desired = Decimal(0)
        if not stopping:
            key = (profile["revision"], stamp, allocation_id)
            with self.lock:
                item = self.pending.get(identity)
                if item and not item[1].done():
                    return {**status, "status": "calculating"}
                if not item or item[0] != key:
                    if not getattr(self, "stopping", False):
                        session_start = window[0] if window else stamp - pd.Timedelta(minutes=1)
                        job = self.pool.submit(self._calculate, identity, mapping, allocation, stamp, session_start, reader)
                        self.pending[identity] = key, job
                    return {**status, "status": "calculating"}
            fraction, instrument, quote = item[1].result()
            budget = decimal(allocation["initial_budget"])
            allocation_equity = budget + equity_by_allocation.get(allocation_id, Decimal(0))
            allocation_equity += sum((decimal(row["profit"]) + decimal(row["swap"]) for row in owned), Decimal(0))
            capital = max(Decimal(0), min(allocation_equity, decimal(snapshot["account"]["equity"])))
            mark = max(quote["ask"], quote["bid"])
            desired = decimal(instrument.lots_for_notional(float(capital) * fraction, mark))
        plan = order_for_target(owned, desired, instrument)
        if plan is None:
            return {**status, "status": "tracking", "signal_at": stamp.isoformat()}
        action, volume, position = plan
        if action != "close" and profile["stage"] == "ftmo_account" and len(owned) >= 4:
            raise TradeBlocked("Wait for a portfolio ticket to close before adding exposure in this FTMO window.")
        observed = datetime.fromisoformat(snapshot["account"]["observed_at"])
        expiry = min(observed + timedelta(seconds=15), (stamp + pd.Timedelta(minutes=1)).to_pydatetime())
        if window:
            expiry = min(expiry, window[1])
        if blackout.get("next_start"):
            expiry = min(expiry, blackout["next_start"])
        if not observed <= now < expiry:
            raise TradeBlocked("The account snapshot or M1 decision expired.")
        intent = {"id": intent_id, "revision": profile["revision"], "symbol": SYMBOL, "action": action,
                  "ticket": position["ticket"] if position else "", "volume": str(volume),
                  "execution_until": expiry.isoformat(),
                  "manual_blackout_schedule": bool(manual_schedule),
                  "allocation_id": origins[position["identifier"]] if position else allocation_id,
                  "portfolio_sha": allocation["sha256"] if allocation else None,
                  "expected_positions": sorted((row["identifier"], str(_quantity(row["volume"])), row["type"], row["magic"])
                                               for row in owned)}
        if position:
            intent.update(position_id=position["identifier"], expected_volume=str(_quantity(position["volume"])))
        result = self.live_orders.submit(profile, intent, reader, snapshot, risk, portfolio=True)
        return {**status, "status": "tracking", "signal_at": stamp.isoformat(), "order_status": result["status"]}
