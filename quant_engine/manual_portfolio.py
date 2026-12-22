"""A built-in portfolio sample with an operator-supplied exposure."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from math import isfinite

import numpy as np
import trading_portfolio as alpha

from .connected_portfolio import order_for_target
from .demo import DEMO_START_OFFSET, demo_bars
from .engine import RevisionConflict
from .execution import Instrument
from .live_feed import SYMBOL, contract_snapshot
from .market import utc_minute
from .mt5_execution import TradeBlocked, _quantity
from .replay_session import weekend_flat_mask
from .simulator import simulate_history


SAMPLE_CAPITAL = 2_500


def sample_enabled(profile):
    return any(allocation["enabled"] for allocation in profile["allocations"])


@dataclass(frozen=True)
class ManualTarget:
    net_target: float

    def __post_init__(self):
        if type(self.net_target) not in (float, int) or not -1 <= self.net_target <= 1:
            raise ValueError("net_target must be a number from -1 to 1.")

    def target(self, completed_m1, *, as_of_open, allocated_equity):
        stamp = utc_minute(as_of_open)
        if (completed_m1.empty or stamp <= completed_m1.index[-1]
                or not isfinite(allocated_equity) or allocated_equity < 0):
            raise ValueError("Invalid signal budget or completed M1 history.")
        return {
            "open_utc": stamp, "net_target": self.net_target, "gross_target": abs(self.net_target),
            "allocated_equity": allocated_equity, "target_notional": self.net_target * allocated_equity,
        }

    def replay(self, m1, *, initial_equity, close_at_end, history_end=None):
        bars, _ = alpha.tradable_bars(m1)
        target = np.full(len(bars), self.net_target, dtype=float)
        target[0] = 0.0
        target[weekend_flat_mask(bars.index, history_end=history_end)] = 0.0
        account, _, _, _ = alpha._account_replay(bars, target, initial_equity, close_at_end)
        return alpha._replay_frame(bars.index, target, np.abs(target), account)


class ManualPortfolioSample:
    def __init__(self, storage):
        self.storage = storage

    def get(self):
        with self.storage.connect() as db:
            row = db.execute("SELECT preview FROM manual_portfolio_sample WHERE singleton=1").fetchone()
        if not row:
            return {"net_target": None, "allocated_equity": SAMPLE_CAPITAL}
        sample = json.loads(row["preview"])
        if sample["allocated_equity"] != SAMPLE_CAPITAL:
            return self.preview(ManualTarget(sample["net_target"]))
        return sample

    @staticmethod
    def preview(portfolio):
        bars = demo_bars().iloc[DEMO_START_OFFSET - 1:DEMO_START_OFFSET + 1]
        target = portfolio.target(bars.iloc[:1], as_of_open=bars.index[-1], allocated_equity=SAMPLE_CAPITAL)
        simulation = simulate_history(bars, SAMPLE_CAPITAL, close_at_end=False, strategy=portfolio)
        exposure = simulation.equity_curve.iloc[-1].exposure
        return {
            **target, "open_utc": target["open_utc"].isoformat(), "simulated_exposure": float(exposure),
            "trading_cost": simulation.summary["trading_cost"],
        }

    def start(self, submission_id, portfolio, profiles, mode):
        sample = self.preview(portfolio)
        sample.update(
            submission_id=submission_id, mode=mode,
            accounts=[{"id": row["id"], "name": row["name"], "status": "PENDING", "orders": []} for row in profiles],
        )
        with self.storage.connect(write=True) as db:
            previous = db.execute("SELECT result FROM manual_sample_submissions WHERE id=?", (submission_id,)).fetchone()
            if previous:
                result = json.loads(previous["result"])
                if result["net_target"] != portfolio.net_target:
                    raise RevisionConflict("The submission ID has already been used.")
                return result, False
            payload = json.dumps(sample, allow_nan=False)
            db.execute("INSERT INTO manual_sample_submissions VALUES (?, ?)", (submission_id, payload))
            self._save_latest(db, payload)
        return sample, True

    @staticmethod
    def _save_latest(db, payload):
        db.execute(
            "INSERT INTO manual_portfolio_sample (singleton, preview) VALUES (1, ?) "
            "ON CONFLICT (singleton) DO UPDATE SET preview=excluded.preview", (payload,),
        )

    def save(self, sample):
        with self.storage.connect(write=True) as db:
            payload = json.dumps(sample, allow_nan=False)
            db.execute("UPDATE manual_sample_submissions SET result=? WHERE id=?", (payload, sample["submission_id"]))
            self._save_latest(db, payload)


def live_sample_target(reader, notional):
    market = reader.instrument(SYMBOL)
    spec = contract_snapshot(market)
    quote = market.get("quote")
    limit = market["contract"]["volume_limit"]
    if not quote or not quote["current"] or market["contract"]["trade_mode"] != 4 or limit is None:
        raise TradeBlocked("MT5 did not confirm a fresh, tradable US100.cash quote and volume limit.")
    instrument = Instrument(spec["trade_contract_size"], spec["volume_min"], spec["volume_step"], spec["volume_max"], limit)
    return instrument, instrument.target_lots(notional, quote["ask"])


def sample_order(profile, snapshot, book, owned, instrument, desired, notional, intent_id):
    account = snapshot["account"]
    observed = datetime.fromisoformat(account["observed_at"])
    expires = observed + timedelta(seconds=15)
    if not observed <= datetime.now(timezone.utc) < expires:
        raise TradeBlocked("A fresh MT5 account snapshot is required.")
    if any(row["symbol"] == SYMBOL for row in snapshot["orders"]):
        raise TradeBlocked("Reconcile pending US100.cash orders before changing the sample target.")
    plan = order_for_target(owned, desired, instrument, fifo=account.get("fifo_close", False))
    if plan is None:
        return None
    action, volume, position = plan
    request = {
        "id": intent_id, "revision": profile["revision"], "symbol": SYMBOL,
        "action": action, "ticket": position["ticket"] if position else "", "volume": str(volume),
        "execution_until": expires.isoformat(), "expected_positions": sorted(
            (row["identifier"], str(_quantity(row["volume"])), row["type"], row["magic"]) for row in book
        ),
    }
    if position:
        request.update(position_id=position["identifier"], expected_volume=str(_quantity(position["volume"])),
                       position_side=position["type"])
    else:
        commitment = Decimal(SAMPLE_CAPITAL) + sum(Decimal(str(row["initial_budget"])) for row in profile["allocations"])
        if commitment >= Decimal(str(account["balance"])) or commitment > Decimal(str(account["equity"])):
            raise TradeBlocked("Available capital after existing reservations is insufficient for the 2,500 USD sample.")
        request.update(
            target_notional=str(notional), capital_commitment=str(commitment), contract_size=str(instrument.contract_size),
            sizing_positions=[row["identifier"] for row in owned],
        )
    return request
