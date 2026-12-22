"""Persistent virtual allocations for a single broker position book."""

from decimal import Decimal, ROUND_DOWN
import json

from .connected_allocations import live_capital
from .ledger import LOT_QUANTUM, ZERO, decimal, distribute_minor, external_fill, internal_cross, minor_units
from .mt5_execution import MAGIC, TradeBlocked, _quantity


NET_ALLOCATION = "net:US100.cash"


def _paper_amounts(values):
    return {key: str(value) for key, value in values.items()}


def _signed(row, volume):
    return _quantity(volume) if row["type"] == 0 else -_quantity(volume)


def _deal_order(row):
    return (row.get("time_msc") or (row.get("time") or 0) * 1000, int(row["ticket"]))


class LiveNetBook:
    def __init__(self, db, identity, state):
        self.db = db
        self.identity = identity
        self.lots = {key: decimal(value) for key, value in state["lots"].items()}
        self.cash = {key: decimal(value) for key, value in state["cash"].items()}
        self.binding = state["binding"]

    def save(self):
        state = {"lots": _paper_amounts(self.lots), "cash": _paper_amounts(self.cash), "binding": self.binding}
        self.db.execute(
            "INSERT INTO live_net_books VALUES (?,?) ON CONFLICT(account_id) DO UPDATE SET state=excluded.state",
            (self.identity, json.dumps(state)),
        )

    def event(self, key, evidence, *, intent=None):
        self.db.execute("INSERT INTO live_net_events VALUES (?,?,?,?)",
                        (self.identity, key, intent, json.dumps(evidence)))

    def transfer(self, portions, mark, contract, charges=ZERO, *, digits=2):
        weights = {key: abs(lots) for key, lots in portions.items()}
        costs = distribute_minor(minor_units(charges, digits), weights)
        for key, lots in portions.items():
            self.lots[key] = self.lots.get(key, ZERO) + lots
            self.cash[key] = (self.cash.get(key, ZERO) - lots * mark * contract
                              + Decimal(costs.get(key, 0)).scaleb(-digits))

    def marked(self, key, mark, contract):
        return self.cash.get(key, ZERO) + self.lots.get(key, ZERO) * mark * contract

    def reconcile_cash(self, owned, realized, mark, contract, digits):
        broker = sum(realized.values(), ZERO) + sum(
            (_signed(row, row["volume"]) * (mark - decimal(row["price_open"])) * contract for row in owned), ZERO,
        )
        attributed = sum((self.marked(key, mark, contract) for key in self.lots.keys() | self.cash.keys()), ZERO)
        deals = self.db.execute("SELECT count(*) FROM live_net_events WHERE account_id=? AND event_id LIKE 'deal:%'",
                                (self.identity,)).fetchone()[0]
        return broker - attributed, Decimal(1 + deals).scaleb(-digits)

    def sync(self, deals, origins, contract, digits):
        records = self.db.execute(
            """SELECT intent_id, evidence FROM broker_intents WHERE account_id=? AND
               state='DONE' AND json_extract(evidence,'$.source')='portfolio_market'""", (self.identity,),
        )
        intents = {}
        for row in records:
            evidence = json.loads(row["evidence"])
            plan = evidence["request"].get("allocation_deltas")
            if plan is not None and evidence.get("result", {}).get("reconciled") is True:
                intents[evidence["result"]["order"]] = (row["intent_id"], plan)

        for deal in sorted(deals, key=_deal_order):
            if deal.get("position_id") not in origins:
                continue
            key = "deal:" + deal["ticket"]
            if self.db.execute("SELECT 1 FROM live_net_events WHERE account_id=? AND event_id=?",
                               (self.identity, key)).fetchone():
                continue
            fill_type, entry = deal.get("type"), deal.get("entry")
            if fill_type not in (0, 1) or entry not in (0, 1, 3):
                raise TradeBlocked("A broker event needs manual reconciliation in the shared portfolio book.")
            filled = _signed(deal, deal["volume"])
            intent = None
            receipt = intents.get(deal.get("order")) if deal.get("magic") == MAGIC else None
            if receipt:
                intent, plan = receipt
                demands = {member: decimal(lots) for member, lots in plan.items()}
                for row in self.db.execute("SELECT evidence FROM live_net_events WHERE account_id=? AND intent_id=?",
                                           (self.identity, intent)):
                    for member, lots in json.loads(row["evidence"])["parts"].items():
                        demands[member] -= decimal(lots)
            elif entry in (1, 3):
                demands = {member: -lots for member, lots in self.lots.items() if lots * filled < 0}
            else:
                raise TradeBlocked("An opening fill has no reconciled allocation plan.")

            portions, remainder = external_fill(demands, filled)
            if remainder:
                raise TradeBlocked("A broker fill exceeds the lots assigned to its shared portfolio order.")
            charges = sum((decimal(deal[name]) for name in ("commission", "fee", "swap")), ZERO)
            price = decimal(deal["price"])
            if price <= 0:
                raise TradeBlocked("MT5 returned an invalid execution price for a shared portfolio fill.")
            self.transfer(portions, price, contract, charges, digits=digits)
            self.event(key, {"parts": _paper_amounts(portions), "price": str(price), "charges": str(charges),
                             "broker_profit": str(deal["profit"])}, intent=intent)

    def cross(self, targets, mark, contract):
        members = targets.keys() | self.lots.keys()
        demands = {key: targets.get(key, ZERO) - self.lots.get(key, ZERO) for key in members}
        remaining, transfers = internal_cross(demands)
        if transfers:
            for transfer in transfers:
                lots = transfer["lots"]
                self.transfer({transfer["buyer"]: lots, transfer["seller"]: -lots}, mark, contract)
            # The same M1 decision can be re-evaluated after a transient broker rejection.
            index = self.db.execute("SELECT count(*) FROM live_net_events WHERE account_id=? AND intent_id IS NULL",
                                    (self.identity,)).fetchone()[0]
            self.event(f"cross:{index}", {"price": str(mark), "transfers": [
                {**transfer, "lots": str(transfer["lots"])} for transfer in transfers
            ]})
        return remaining


def load_net_book(db, profile, snapshot, owned, origins, realized, contract):
    identity = profile["id"]
    binding = [profile.get("login"), profile.get("server"), profile.get("currency")]
    existing = db.execute("SELECT state FROM live_net_books WHERE account_id=?", (identity,)).fetchone()
    if snapshot.get("history_complete") is not True:
        raise TradeBlocked("A complete MT5 snapshot is required for shared portfolio sizing.")
    if existing:
        book = LiveNetBook(db, identity, json.loads(existing["state"]))
        if book.binding != binding:
            raise TradeBlocked("The shared portfolio book belongs to a different MT5 account.")
        book.sync(snapshot["deals"], origins, contract, profile["currency_digits"])
    else:
        if NET_ALLOCATION in origins.values():
            raise TradeBlocked("The shared portfolio book is missing for previously executed MT5 orders.")
        book = LiveNetBook(db, identity, {"lots": {}, "cash": _paper_amounts(realized), "binding": binding})
        for row in owned:
            price = decimal(row["price_open"])
            if price <= 0:
                raise TradeBlocked("An existing portfolio position has no verified entry price.")
            book.transfer({origins[row["identifier"]]: _signed(row, row["volume"])}, price, contract)
        # Old, individually owned fills remain attributable after the switch to a shared book.
        legacy = {deal["ticket"] for deal in snapshot["deals"] if deal.get("position_id") in origins}
        legacy.update(row["ticket"] for row in db.execute(
            "SELECT ticket, position_id FROM live_portfolio_deals WHERE account_id=?", (identity,),
        ) if row["position_id"] in origins)
        for ticket in sorted(legacy):
            book.event("deal:" + ticket, {"legacy": True})
    held = sum((_signed(row, row["volume"]) for row in owned), ZERO)
    if sum(book.lots.values(), ZERO) != held:
        raise TradeBlocked("Shared portfolio lots do not reconcile to the live MT5 position.")
    book.save()
    return book


def marked_profit(book, owned, mark, contract, digits, members):
    swaps = {}
    for side in (0, 1):
        swap = sum((decimal(row["swap"]) for row in owned if row["type"] == side), ZERO)
        weights = {key: abs(lots) for key, lots in book.lots.items() if lots and (lots > 0) == (side == 0)}
        swaps.update(distribute_minor(minor_units(swap, digits), weights))
    return {key: book.marked(key, mark, contract) + Decimal(swaps.get(key, 0)).scaleb(-digits) for key in members}


def allocated_capital(profile, snapshot, book, owned, mark, contract):
    digits = profile["currency_digits"]
    profit = marked_profit(book, owned, mark, contract, digits,
                           [row.get("allocation_id") or row["sha256"] for row in profile["allocations"]])
    nav, principal = {}, {}
    for row in profile["allocations"]:
        key = row.get("allocation_id") or row["sha256"]
        funded = decimal(row["initial_budget"])
        principal[key] = int(funded.scaleb(digits))
        nav[key] = max(0, int((funded + profit[key]).scaleb(digits)))
    account = snapshot["account"]
    balance = int(decimal(account["balance"]).scaleb(digits))
    equity = int(decimal(account["equity"]).scaleb(digits))
    budgets, commitment = live_capital(nav, principal, min(balance, equity + 1))
    return ({key: Decimal(value).scaleb(-digits) for key, value in nav.items()},
            {key: Decimal(value).scaleb(-digits) for key, value in budgets.items()},
            Decimal(commitment).scaleb(-digits))


def net_targets(notionals, mark, instrument, *, retained=None):
    retained = retained or {}
    unit = mark * decimal(instrument.contract_size)
    targets = {key: (amount / unit).quantize(LOT_QUANTUM, rounding=ROUND_DOWN)
               for key, amount in notionals.items()}
    raw = sum(targets.values(), ZERO) + sum(retained.values(), ZERO)
    desired = instrument.executable_target(raw)
    adjustment, remainder = external_fill({key: -value for key, value in targets.items()}, desired - raw)
    if remainder:
        raise TradeBlocked("The broker lot step could not be allocated to the shared portfolio target.")
    for key, delta in adjustment.items():
        targets[key] += delta
    return desired, {**targets, **retained}
