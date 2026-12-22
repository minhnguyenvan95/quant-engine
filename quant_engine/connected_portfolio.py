"""Background M1 portfolio decisions, using the same journal and broker checks as live orders."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import sqlite3
from threading import Lock

import pandas as pd

from .connected_allocations import live_capital
from .error_logs import ErrorLogs
from .execution import Instrument
from .frozen_signals import prepare_live_bars
from .ledger import ZERO, decimal, external_fill
from .live_feed import LiveFeed, SYMBOL, contract_snapshot, portfolio_feed
from .live_netting import NET_ALLOCATION, allocated_capital, load_net_book, marked_profit, net_targets
from .live_readiness import reviewed_execution_window
from .mt5_adapter import MT5Unavailable
from .mt5_execution import MAGIC, TradeBlocked, _quantity, opposite_signal_reason
from .portfolio_performance import record_equity, record_signals, sample_binding


LOG = logging.getLogger(__name__)
ACTION_RESERVE = timedelta(minutes=5)
TRADE_MODE_CLOSE_ONLY = 3
TRADE_MODE_FULL = 4


def _money(deal):
    return sum((decimal(deal[field]) for field in ("profit", "commission", "fee", "swap")), Decimal(0))


def _compatible_feed(mapping, sha256):
    feed = portfolio_feed(mapping, sha256)
    if feed and feed.get("contract") == mapping.get("contract") and feed.get("market_clock") == mapping.get("market_clock"):
        return feed
    return None


def portfolio_book(storage, profile, snapshot):
    """Sync acknowledged openings and portfolio cash flows from the complete broker window."""
    identity = profile["id"]
    observed = snapshot["account"]["observed_at"]
    with storage.connect(write=True) as db:
        past = db.execute("SELECT observed_at FROM live_portfolio_coverage WHERE account_id=?", (identity,)).fetchone()
        if past and past[0] > observed:
            raise TradeBlocked("A newer MT5 snapshot already updated the portfolio deal ledger.")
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
                        or deal.get("symbol") != row["symbol"]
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


def _ticket_order(row):
    return (row.get("time_msc") or (row.get("time") or 0) * 1000, int(row["ticket"]))


def _held_lots(positions):
    return sum((_quantity(row["volume"]) * (1 if row["type"] == 0 else -1) for row in positions), Decimal(0))


def _fraction(value):
    value = decimal(value)
    if abs(value) > Decimal("1.000000000001"):
        raise TradeBlocked("The portfolio target exceeds its allocated exposure.")
    return min(Decimal(1), max(Decimal(-1), value))


def _record_signal_blocks(db, profile, stamp, blocks):
    identity = profile["id"]
    signal_at = stamp.isoformat()
    recorded = {row["allocation_id"]: row["reason"] for row in db.execute(
        "SELECT allocation_id, reason FROM live_portfolio_ignored_signals WHERE account_id=? AND signal_at=?",
        (identity, signal_at),
    )}
    names = {row.get("allocation_id"): row.get("portfolio_id") for row in profile["allocations"]}
    for allocation_id, reason in blocks.items():
        if recorded.get(allocation_id) == reason:
            continue
        label = names.get(allocation_id) or allocation_id
        ErrorLogs.insert(db, "Portfolio signal", f"{label} · {signal_at} · {reason}",
                         profile_id=identity, symbol=SYMBOL)
        db.execute(
            """INSERT INTO live_portfolio_ignored_signals VALUES (?, ?, ?, ?)
               ON CONFLICT(account_id,allocation_id) DO UPDATE SET signal_at=excluded.signal_at,reason=excluded.reason""",
            (identity, allocation_id, signal_at, reason),
        )


def order_for_target(positions, desired, instrument, *, fifo=False, over_capacity=False):
    """Plan one legal order, closing existing hedging tickets before reversing."""
    positions = sorted(positions, key=_ticket_order)
    minimum = decimal(instrument.volume_min)
    step = decimal(instrument.volume_step)
    maximum = decimal(instrument.volume_max) // step * step
    if any(_quantity(row["volume"]) % step for row in positions):
        raise TradeBlocked("A portfolio ticket is off the current MT5 lot step.")
    opposite = [row for row in positions if desired == 0 or (row["type"] == 0) != (desired > 0)]
    if opposite:
        holding = opposite[0]
        if fifo and holding != positions[0]:
            raise TradeBlocked("Broker FIFO rules prevent closing the opposite ticket first.")
        full = _quantity(holding["volume"])
        quantity = full if full <= maximum else min(maximum, full - minimum)
        if quantity < minimum:
            raise TradeBlocked("MT5 lot limits prevent closing this ticket.")
        return "close", quantity, holding

    change = desired - _held_lots(positions)
    if abs(change) < minimum and (not over_capacity or change * desired >= 0):
        return None
    if change * desired > 0:
        return "buy" if change > 0 else "sell", min(abs(change), maximum), None

    reduction = abs(change)
    below, above = [], []
    for holding in positions[:1] if fifo else positions:
        full = _quantity(holding["volume"])
        quantity = min(reduction, maximum, full - minimum)
        if quantity >= minimum:
            below.append((quantity, holding))
        elif over_capacity and reduction < minimum and full >= 2 * minimum:
            above.append((minimum, holding))
        if full <= maximum:
            (below if full <= reduction else above).append((full, holding))
    if below:
        quantity, holding = max(below, key=lambda candidate: candidate[0])
    elif above:
        quantity, holding = min(above, key=lambda candidate: candidate[0])
    else:
        raise TradeBlocked("MT5 lot limits prevent reducing this portfolio exposure.")
    return "close", quantity, holding


def _capital(profile, account, allocation_id, realized, positions):
    digits = profile["currency_digits"]
    floating = sum((decimal(row["profit"]) + decimal(row["swap"]) for row in positions), Decimal(0))
    budgets, principal = {}, {}
    for row in profile["allocations"]:
        identity = row.get("allocation_id") or row["sha256"]
        funded = decimal(row["initial_budget"])
        principal[identity] = int(funded.scaleb(digits))
        nav = funded + realized.get(identity, Decimal(0))
        if identity == allocation_id:
            nav += floating
        budgets[identity] = int(max(Decimal(0), nav).scaleb(digits))
    balance = int(decimal(account["balance"]).scaleb(digits))
    equity = int(decimal(account["equity"]).scaleb(digits))
    effective, commitment = live_capital(budgets, principal, min(balance, equity + 1))
    return tuple(Decimal(amount).scaleb(-digits) for amount in (
        budgets[allocation_id], effective[allocation_id], commitment,
    ))


class ConnectedPortfolio:
    def __init__(self, storage, registry, feed_directory, live_orders):
        self.storage = storage
        self.registry = registry
        self.feed_directory = feed_directory
        self.live_orders = live_orders
        self.error_logs = ErrorLogs(storage)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mt5-signal")
        self.lock = Lock()
        # MT5 reads can overlap. Parsing and evaluating full M1 histories share the memory budget.
        self.signal_work = Lock()
        self.pending = {}
        self.feeds = {}

    def close(self):
        with self.lock:
            self.stopping = True
        self.pool.shutdown(wait=True, cancel_futures=True)

    def observe_performance(self, profile, snapshot, reader):
        """Sample marked P&L even when the strategy is paused or the market is closed."""
        allocations = {row["allocation_id"]: row for row in profile["allocations"] if row.get("allocation_id")}
        if not allocations or snapshot.get("history_complete") is not True:
            return
        identity = profile["id"]
        if any(snapshot["account"].get(key) != profile.get(key) for key in ("login", "server", "currency")):
            return
        binding = sample_binding(profile)
        observed = snapshot["account"]["observed_at"]
        try:
            with self.storage.connect() as db:
                row = db.execute("SELECT state FROM live_net_books WHERE account_id=?", (identity,)).fetchone()
            origins, realized = portfolio_book(self.storage, profile, snapshot)
            owned = [row for row in snapshot["positions"] if row.get("identifier") in origins
                     and row.get("symbol") == SYMBOL and row.get("magic") == MAGIC]
            mark = ZERO
            if row and not owned and any(decimal(lots) for lots in json.loads(row["state"])["lots"].values()):
                quote = reader().instrument(SYMBOL).get("quote")
                if quote and quote["current"]:
                    mark = decimal(quote["ask"])
            if owned and row:
                mark = decimal(owned[0]["price_current"])
                if mark <= 0:
                    raise TradeBlocked("MT5 has no mark for the shared portfolio positions.")
            with self.storage.connect(write=True) as db:
                latest = db.execute("SELECT observed_at FROM live_portfolio_coverage WHERE account_id=?", (identity,)).fetchone()
                if latest and latest["observed_at"] > observed:
                    return
                if row:
                    spec = profile["mappings"]["US100"]["contract"]
                    contract, digits = decimal(spec["trade_contract_size"]), profile["currency_digits"]
                    book = load_net_book(db, profile, snapshot, owned, origins, realized, contract)
                    if not mark and any(book.lots.values()):
                        return  # Retain the previous mark until the broker can price the virtual positions.
                    residual, tolerance = book.reconcile_cash(owned, realized, mark, contract, digits)
                    if abs(residual) > tolerance:
                        return
                    profits = marked_profit(book, owned, mark, contract, digits, allocations)
                else:
                    if NET_ALLOCATION in origins.values():
                        return
                    profits = {key: realized.get(key, ZERO) for key in allocations}
                    for position in owned:
                        key = origins[position["identifier"]]
                        if key in profits:
                            profits[key] += decimal(position["profit"]) + decimal(position["swap"])
                record_equity(db, identity, binding, observed,
                              {key: (profit, decimal(allocations[key]["initial_budget"]) + profit)
                               for key, profit in profits.items()})
        except (ValueError, ArithmeticError, KeyError, MT5Unavailable, OSError, sqlite3.Error):
            LOG.debug("Portfolio P&L sample unavailable for %s", identity, exc_info=True)

    def _completed(self, profile_id, archive_mapping, artifact, stamp, start, reader):
        metadata = artifact["metadata"]
        feed_key = profile_id, archive_mapping["archive_digest"], metadata["ACCOUNT_CONFIG"]["source_timezone"]
        with self.lock:
            feed = self.feeds.get(feed_key)
        if feed is None:
            with self.signal_work:
                feed = LiveFeed.open(self.feed_directory, archive_mapping, json.dumps(metadata))
            with self.lock:
                self.feeds[feed_key] = feed
        return feed.completed(reader, stamp, start)

    def _market(self, archive_mapping, reader, *, reductions_only=False):
        market = reader.instrument(SYMBOL)
        if contract_snapshot(market) != archive_mapping["contract"]:
            raise TradeBlocked("The live US100 contract changed after verification.")
        quote = market.get("quote")
        mode = market["contract"]["trade_mode"]
        allowed = mode == TRADE_MODE_FULL or (reductions_only and mode == TRADE_MODE_CLOSE_ONLY)
        if not quote or not quote["current"] or not allowed:
            raise TradeBlocked("MT5 did not confirm a fresh, tradable US100 quote.")
        spec = archive_mapping["contract"]
        limit = market["contract"]["volume_limit"]
        if limit is None:
            raise TradeBlocked("MT5 did not return the symbol volume limit.")
        instrument = Instrument(spec["trade_contract_size"], spec["volume_min"], spec["volume_step"], spec["volume_max"], limit)
        return instrument, quote

    def _calculate(self, profile_id, archive_mapping, allocation, stamp, start, reader):
        sha256 = allocation["sha256"]
        adapter = self.registry.signal_adapter(sha256)
        flat = adapter.is_weekly_flat(stamp)
        instrument, quote = self._market(archive_mapping, reader, reductions_only=flat)
        if flat:
            return 0., instrument, quote
        bars = self._completed(profile_id, archive_mapping, self.registry.get(sha256), stamp, start, reader)
        with self.signal_work:
            target = adapter.target(bars, as_of_open=stamp, allocated_equity=1)
        return target["net_target"], instrument, quote

    def _calculate_many(self, profile_id, mapping, allocations, stamp, start, reader):
        groups, fractions = {}, {}
        feeds = {row["sha256"]: _compatible_feed(mapping, row["sha256"]) for row in allocations}
        missing = [sha[:12] for sha, feed in feeds.items() if feed is None]
        if missing:
            raise TradeBlocked("Attach a compatible M1 archive for each portfolio revision: " + ", ".join(missing) + ".")
        for allocation in allocations:
            sha256 = allocation["sha256"]
            adapter = self.registry.signal_adapter(sha256)
            if adapter.is_weekly_flat(stamp):
                fractions[allocation["allocation_id"]] = 0.
                continue
            feed = feeds[sha256]
            artifact = self.registry.get(sha256)
            timezone = artifact["metadata"]["ACCOUNT_CONFIG"]["source_timezone"]
            key = feed["archive_digest"], timezone
            groups.setdefault(key, []).append((allocation, feed, artifact, adapter))
        instrument, quote = self._market(mapping, reader, reductions_only=not groups)
        if groups:
            with self.lock:
                self.feeds = {key: value for key, value in self.feeds.items()
                              if key[0] != profile_id or key[1:] in groups}
        for group in groups.values():
            _, feed, artifact, _ = group[0]
            completed = self._completed(profile_id, feed, artifact, stamp, start, reader)
            with self.signal_work:
                bars = prepare_live_bars(completed, stamp)
                del completed
                for allocation, _, _, adapter in group:
                    fractions[allocation["allocation_id"]], _ = adapter.live_exposure(bars)
                del bars
        return fractions, instrument, quote

    def cycle(self, profile, snapshot, risk, reader, *, now=None, blackout=None):
        now = now or datetime.now(timezone.utc)
        identity = profile["id"]
        stamp = pd.Timestamp(now).floor("min")
        status = {"status": "blocked", "last_cycle_at": now.isoformat()}
        try:
            result = self._cycle(profile, snapshot, risk, reader, now, stamp, status, blackout or {})
        except (KeyError, ValueError, MT5Unavailable, ArithmeticError, OSError) as exc:
            result = {**status, "reason": str(exc) or "The portfolio evaluation could not be verified."}
        except Exception:
            LOG.exception("Live portfolio decision failed for %s", identity)
            result = {**status, "reason": "The portfolio evaluation failed. See the worker log for details."}
        reasons = {}
        if result.get("opening_blocker"):
            reasons["window_reductions_only"] = result["opening_blocker"]
        if result["status"] == "blocked" and result.get("reason"):
            message = result["reason"]
            if "target_lots" in result:
                message += f" · held {result['held_lots']} lot · target {result['target_lots']} lot"
            reasons["cycle"] = message
        if result["status"] != "calculating":
            self.error_logs.blockers("Portfolio decision", identity, SYMBOL, reasons)
        return result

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
        portfolio_positions = [row for row in book if row.get("identifier") in origins and row.get("magic") == MAGIC]
        position_sides = {row.get("type") for row in book}
        stopping = not allocations or (window is not None and window[1] - now <= ACTION_RESERVE)
        if stopping and allocations:
            status["opening_blocker"] = "The reviewed execution window is ending. Only position reductions are allowed."
        with self.storage.connect() as db:
            shared_state = db.execute("SELECT state FROM live_net_books WHERE account_id=?", (identity,)).fetchone()
            previous = db.execute("SELECT evidence FROM broker_intents WHERE account_id=? AND intent_id=?",
                                  (identity, intent_id)).fetchone()
        shared = len(allocations) > 1 or shared_state is not None
        virtual_open = shared_state and any(decimal(lots) for lots in json.loads(shared_state["state"])["lots"].values())
        if stopping and not portfolio_positions and not virtual_open:
            return {**status, "status": "waiting", "reason": "No portfolio exposure to reduce in this window."}
        if previous:
            sizing = json.loads(previous["evidence"]).get("request", {}).get("sizing", {})
            return {**status, **sizing, "status": "tracking", "signal_at": stamp.isoformat()}
        if any(row["symbol"] == SYMBOL for row in snapshot["orders"]):
            raise TradeBlocked("A US100 pending order must be reconciled before changing portfolio exposure.")
        if position_sides - {0, 1}:
            raise TradeBlocked("The broker returned an unsupported US100 position side.")
        allocation = allocations[0] if len(allocations) == 1 and not shared else None
        allocation_id = (NET_ALLOCATION if shared else allocation.get("allocation_id") if allocation
                         else origins[portfolio_positions[0]["identifier"]])
        if not allocation_id or any(not row.get("allocation_id") for row in allocations):
            raise TradeBlocked("The portfolio allocation is missing its execution identity.")
        owned = portfolio_positions if shared or stopping else [
            row for row in portfolio_positions if origins[row["identifier"]] == allocation_id
        ]
        mapping = profile["mappings"]["US100"]
        signal_mapping = _compatible_feed(mapping, allocation["sha256"]) if allocation else mapping
        if not stopping and not signal_mapping:
            raise TradeBlocked("Attach an archive verified for this exact portfolio revision.")
        if shared and (snapshot["account"]["account_mode"] != "hedging" or profile["currency"] != "USD"):
            raise TradeBlocked("Shared portfolio execution requires a verified USD hedging account.")
        spec = mapping["contract"]
        instrument = Instrument(spec["trade_contract_size"], spec["volume_min"], spec["volume_step"], spec["volume_max"])
        desired = notional = capital_commitment = Decimal(0)
        held = _held_lots(owned)
        over_capacity = cash_unreconciled = False
        blocks = {}
        retained = {}
        if not stopping or shared:
            key = (profile["revision"], stamp, allocation_id, stopping)
            skipped = None
            calculating = False
            with self.lock:
                item = self.pending.get(identity)
                if item and not item[1].done():
                    return {**status, "status": "calculating"}
                if not item or item[0] != key:
                    calculating = True
                    if item and not item[2] and item[0][1] < stamp:
                        skipped = item
                    if not getattr(self, "stopping", False):
                        session_start = window[0] if window else stamp - pd.Timedelta(minutes=1)
                        if shared:
                            members = [] if stopping else allocations
                            job = self.pool.submit(self._calculate_many, identity, mapping, members, stamp, session_start, reader)
                        else:
                            job = self.pool.submit(self._calculate, identity, signal_mapping, allocation, stamp, session_start, reader)
                        self.pending[identity] = key, job, False
                else:
                    self.pending[identity] = item[0], item[1], True
            if skipped:
                previous_stamp = skipped[0][1].isoformat()
                failure = skipped[1].exception()
                message = (f"M1 {previous_stamp} · Signal calculation failed before it could be evaluated: {failure}"
                           if failure else f"M1 {previous_stamp} · Signal expired before an order decision was made.")
                self.error_logs.record("Portfolio signal", message, profile_id=identity, symbol=SYMBOL)
            if calculating:
                return {**status, "status": "calculating"}
            signal, instrument, quote = item[1].result()
            mark = decimal(max(quote["ask"], quote["bid"]))
            fractions = {key: _fraction(value) for key, value in signal.items()} if shared else {
                allocation_id: _fraction(signal),
            }
            if fractions:
                try:
                    with self.storage.connect(write=True) as db:
                        record_signals(db, identity, sample_binding(profile), stamp.isoformat(), fractions, mark)
                except sqlite3.Error:
                    LOG.exception("Could not save the portfolio signal for %s", identity)
        if shared:
            contract = decimal(instrument.contract_size)
            with self.storage.connect(write=True) as db:
                book_state = load_net_book(db, profile, snapshot, owned, origins, equity_by_allocation, contract)
                nav, budgets, capital_commitment = allocated_capital(profile, snapshot, book_state, owned, mark, contract)
                residual, tolerance = book_state.reconcile_cash(owned, equity_by_allocation, mark, contract,
                                                               profile["currency_digits"])
                cash_unreconciled = abs(residual) > tolerance
                notionals = {key: budgets[key] * _fraction(fraction) for key, fraction in signal.items()}
                owned_sides = {row["type"] for row in owned}
                for key, amount in notionals.copy().items():
                    current = book_state.lots.get(key, ZERO)
                    if amount * current > 0 and abs(amount) <= abs(current) * mark * contract:
                        continue
                    foreign_sides = {
                        0 if lots > 0 else 1 for member, lots in book_state.lots.items() if member != key and lots
                    }
                    reason = opposite_signal_reason(owned_sides & foreign_sides, amount)
                    if reason:
                        blocks[key] = reason
                        if amount * current > 0:
                            retained[key] = current
                            del notionals[key]
                        else:
                            notionals[key] = ZERO
                notional = sum(notionals.values(), ZERO)
                desired, targets = net_targets(notionals, mark, instrument, retained=retained)
                # Retained allocations contribute existing lots to the broker's total target.
                notional += sum(retained.values(), ZERO) * mark * contract
                demands = book_state.cross(targets, mark, contract)
                book_state.save()
                status["allocations"] = {
                    key: {"allocation_nav": str(nav[key]), "effective_capital": str(budgets[key]),
                          "held_lots": str(book_state.lots.get(key, ZERO)), "target_lots": str(targets.get(key, ZERO))}
                    for key in nav
                }
                status["unassigned_pnl"] = str(residual)
            active_capital = sum((budgets[key] for key in signal), ZERO)
            over_capacity = abs(held) > instrument.target_lots(active_capital, mark)
        elif not stopping:
            allocation_equity, capital, capital_commitment = _capital(
                profile, snapshot["account"], allocation_id, equity_by_allocation, owned,
            )
            notional = capital * _fraction(signal)
            desired = instrument.target_lots(notional, mark)
            over_capacity = abs(held) > instrument.target_lots(capital, mark)
            status.update(allocation_nav=str(allocation_equity), effective_capital=str(capital))
        sizing = {key: status[key] for key in ("allocation_nav", "effective_capital", "allocations", "unassigned_pnl")
                  if key in status}
        sizing.update(allocation_id=allocation_id, target_lots=str(desired), held_lots=str(held))
        status.update(sizing)
        plan = order_for_target(owned, desired, instrument, fifo=snapshot["account"].get("fifo_close", False),
                                over_capacity=over_capacity)
        if cash_unreconciled and (plan is None or plan[0] != "close"):
            raise TradeBlocked("Shared portfolio P&L does not reconcile to the MT5 book.")
        if plan and plan[0] != "close":
            tracked_positions = portfolio_positions + self.live_orders.manual_sample_positions(identity, book)
            foreign_sides = {row["type"] for row in tracked_positions if row not in owned}
            reason = opposite_signal_reason(foreign_sides, desired)
            if reason:
                blocks[allocation_id] = reason
                plan = None
        if blocks:
            with self.storage.connect(write=True) as db:
                _record_signal_blocks(db, profile, stamp, blocks)
        if plan is None:
            if blocks:
                return {**status, "status": "ignored", "signal_at": stamp.isoformat(),
                        "reason": next(iter(blocks.values()))}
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
                  "allocation_members": {row["allocation_id"]: {"portfolio_id": row.get("portfolio_id"),
                                                               "sha256": row["sha256"]}
                                         for row in profile["allocations"] if row.get("allocation_id")},
                  "sizing": sizing,
                  "expected_positions": sorted((row["identifier"], str(_quantity(row["volume"])), row["type"], row["magic"])
                                               for row in book)}
        if position:
            intent.update(position_id=position["identifier"], expected_volume=str(_quantity(position["volume"])),
                          position_side=position["type"])
        else:
            intent.update(target_notional=str(notional), capital_commitment=str(capital_commitment),
                          contract_size=str(instrument.contract_size),
                          portfolio_position_ids=[row["identifier"] for row in tracked_positions])
            if len(owned) != len(book):
                intent["sizing_positions"] = [row["identifier"] for row in owned]
        if shared:
            sign = 1 if action == "buy" or (position and position["type"] == 1) else -1
            attribution, remainder = external_fill(demands, sign * volume)
            if remainder and action == "close":
                extra, remainder = external_fill({
                    key: -lots - attribution.get(key, ZERO)
                    for key, lots in book_state.lots.items() if key not in retained and lots * remainder < 0
                }, remainder)
                for key, delta in extra.items():
                    attribution[key] = attribution.get(key, ZERO) + delta
            if remainder:
                raise TradeBlocked("The shared portfolio order could not assign all executable lots.")
            intent.update(allocation_deltas={key: str(value) for key, value in attribution.items()},
                          portfolio_shas=[row["sha256"] for row in allocations])
        result = self.live_orders.submit(profile, intent, reader, snapshot, risk, portfolio=True)
        return {**status, "status": "tracking", "signal_at": stamp.isoformat(), "order_status": result["status"]}
