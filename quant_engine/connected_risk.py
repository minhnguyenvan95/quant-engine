"""Connected account daily-loss observation using a complete MT5 deal window."""

from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_EVEN
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from .live_readiness import ftmo_equity_floors, verified_ftmo_policy
from .mt5_clock import FTMO_MARKET_CLOCK, utc_from_label

PRAGUE = ZoneInfo("Europe/Prague")
# MT5 Buy, Sell, commissions, dividends and tax. Other nontrade postings need evidence.
_TRADING_DEAL_TYPES = frozenset({0, 1, 7, 8, 9, 10, 11, 15, 16, 17})
_CASH_LABELS = {"deposit": 1, "withdrawal": -1}
_DEAL_TIME_BASES = ("utc", "utc_or_ftmo_server", FTMO_MARKET_CLOCK)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS connected_daily_risk (
    server TEXT NOT NULL,
    login INTEGER NOT NULL,
    risk_day TEXT NOT NULL,
    currency TEXT NOT NULL,
    digits INTEGER NOT NULL,
    opening_balance_minor INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    triggered_at TEXT,
    trigger_loss_minor INTEGER,
    trigger_limit_minor INTEGER,
    PRIMARY KEY (server, login, risk_day)
)
"""
_FTMO_LOCKS = """
CREATE TABLE IF NOT EXISTS connected_ftmo_locks (
    server TEXT NOT NULL COLLATE NOCASE,
    login INTEGER NOT NULL,
    period TEXT NOT NULL,
    triggered_at TEXT NOT NULL,
    PRIMARY KEY (server, login, period)
)
"""


class _Unverified(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _decimal(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise _Unverified("invalid_amount", "MT5 returned an invalid amount.") from exc
    if not result.is_finite():
        raise _Unverified("invalid_amount", "MT5 returned an invalid amount.")
    return result


def _minor(value, digits: int) -> int:
    return int(_decimal(value).scaleb(digits).to_integral_value(rounding=ROUND_HALF_EVEN))


def _utc(value) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    raise _Unverified("invalid_timestamp", "A verified MT5 timestamp is missing.")


def _deal_time(deal: dict) -> datetime:
    milliseconds = deal.get("time_msc")
    if type(milliseconds) is not int or milliseconds <= 0:
        seconds = deal.get("time")
        if type(seconds) is not int or seconds <= 0:
            raise _Unverified("invalid_deal_time", "A deal has an invalid timestamp.")
        milliseconds = seconds * 1000
    try:
        return datetime.fromtimestamp(milliseconds // 1000, timezone.utc) + timedelta(milliseconds=milliseconds % 1000)
    except (OSError, OverflowError, ValueError) as exc:
        raise _Unverified("invalid_deal_time", "A deal has an invalid timestamp.") from exc


def _deal_time_basis(profile, snapshot):
    basis = snapshot.get("deal_time_basis")
    if basis == "utc_or_ftmo_server":
        mapping = profile.get("mappings", {}).get("US100", {})
        if mapping.get("feed_verified") is True and mapping.get("market_clock") == FTMO_MARKET_CLOCK:
            return FTMO_MARKET_CLOCK
    return basis


def _in_day(deal: dict, open_at: datetime, observed_at: datetime, basis: str) -> bool:
    raw = _deal_time(deal)
    if basis == FTMO_MARKET_CLOCK:
        try:
            possible = (utc_from_label(raw, basis),)
        except ValueError:
            # Around a clock change, the risk day may still be clear for both offsets.
            possible = (raw - timedelta(hours=2), raw - timedelta(hours=3))
    elif basis == "utc":
        possible = (raw,)
    else:
        possible = tuple(raw - timedelta(hours=offset) for offset in (0, 2, 3))
    dispositions = {stamp >= open_at for stamp in possible if stamp <= observed_at}
    if len(dispositions) != 1:
        raise _Unverified(
            "ambiguous_deal_time",
            "The deal could not be assigned to either side of the midnight reset in Prague.",
        )
    return dispositions.pop()


def observed_opening_positions(snapshot, open_at, *, profile=None):
    """Count distinct opening position IDs in a usable history snapshot."""
    basis = _deal_time_basis(profile or {}, snapshot)
    if not snapshot.get("history_complete") or basis not in _DEAL_TIME_BASES:
        return None
    try:
        observed = _utc(snapshot["account"]["observed_at"])
        if observed < open_at or _utc(snapshot.get("history_from_utc")) > open_at:
            return None
        positions = set()
        for deal in snapshot["deals"]:
            if deal.get("type") in (0, 1) and deal.get("entry") in (0, 2) and _in_day(deal, open_at, observed, basis):
                position = deal.get("position_id")
                if not position or position == "0":
                    return None
                positions.add(position)
        return len(positions)
    except (KeyError, _Unverified):
        return None


def _money_from_deals(deals: list, digits: int, open_at: datetime, observed_at: datetime,
                      basis: str) -> tuple[int, int]:
    realized = external = 0
    tickets = set()
    for deal in deals:
        if not isinstance(deal, dict) or not deal.get("ticket"):
            raise _Unverified("invalid_deal", "MT5 history is missing a deal ID.")
        if not _in_day(deal, open_at, observed_at, basis):
            continue
        ticket = str(deal["ticket"])
        if ticket in tickets:
            raise _Unverified("duplicate_deal", "MT5 history contains a duplicate deal ID.")
        tickets.add(ticket)
        deal_type = deal.get("type")
        profit, swap, commission, fee = (
            _minor(deal.get(field), digits) for field in ("profit", "swap", "commission", "fee")
        )
        if type(deal_type) is int and deal_type in _TRADING_DEAL_TYPES:
            realized += profit + swap + commission + fee
        elif type(deal_type) is int and deal_type == 2:
            label = str(deal.get("comment") or "").strip().casefold()
            direction = _CASH_LABELS.get(label, 0)
            if not direction * profit > 0 or any((swap, commission, fee)):
                raise _Unverified("ambiguous_balance_adjustment", "A balance adjustment could not be verified as a deposit or withdrawal.")
            external += profit
        else:
            raise _Unverified("unknown_deal_type", "MT5 history contains an unrecognized posting type.")
    return realized, external


def _observation(profile: dict, snapshot: dict, now: datetime, opened: datetime) -> dict:
    account = snapshot.get("account") or {}
    observed = _utc(account.get("observed_at"))
    if observed < opened or observed > now or now - observed > timedelta(seconds=30):
        raise _Unverified("stale_account_data", "MT5 account data is stale or belongs to a previous risk day.")
    digits = account.get("currency_digits")
    if (
        any(account.get(key) != profile.get(key) for key in ("login", "server", "currency", "currency_digits"))
        or type(digits) is not int or not 0 <= digits <= 8 or not account.get("currency")
    ):
        raise _Unverified("identity_mismatch", "The MT5 account identity or currency does not match the profile.")
    basis = _deal_time_basis(profile, snapshot)
    if basis not in _DEAL_TIME_BASES:
        raise _Unverified("history_clock_unverified", "The time zone for MT5 history is unverified.")
    latest_history_time = observed if basis == "utc" else observed + timedelta(hours=3)
    start = _utc(snapshot.get("history_from_utc"))
    end = _utc(snapshot.get("risk_history_to_utc") or snapshot.get("history_to_utc"))
    deals = snapshot.get("deals")
    if (
        snapshot.get("history_complete") is not True or not isinstance(deals, list)
        or start > opened or end < latest_history_time
    ):
        raise _Unverified("incomplete_history", "MT5 history does not cover the full risk day.")
    if _minor(account.get("credit"), digits):
        raise _Unverified("account_credit", "Reconcile account credits before calculating daily loss.")
    balance = _minor(account.get("balance"), digits)
    equity = _minor(account.get("equity"), digits)
    floating = equity - balance
    if _minor(account.get("profit"), digits) != floating:
        raise _Unverified("inconsistent_equity", "MT5 equity, balance, and floating P&L could not be reconciled.")
    realized, external = _money_from_deals(deals, digits, opened, observed, basis)
    opening_balance = balance - realized - external
    if opening_balance <= 0:
        raise _Unverified("invalid_opening_balance", "A positive opening balance could not be verified.")
    return {
        "digits": digits, "observed_at": observed.isoformat(), "opening_balance": opening_balance,
        "equity": equity, "balance": balance, "floating": floating, "realized": realized, "external": external,
    }


class ConnectedDailyRisk:
    """Store one write-once daily trigger per broker identity and Prague risk day."""

    def __init__(self, database):
        self.database = Path(database)
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.execute(_SCHEMA)
            db.execute(_FTMO_LOCKS)

    def evaluate(self, profile: dict, snapshot: dict, *, daily_loss_pct=4.5,
                 now: datetime | None = None) -> dict:
        if now is not None and now.tzinfo is None:
            raise ValueError("The risk evaluation clock must include its time zone")
        now = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        risk_day = now.astimezone(PRAGUE).date()
        opened = datetime.combine(risk_day, time.min, PRAGUE).astimezone(timezone.utc)
        reset_at = datetime.combine(risk_day + timedelta(days=1), time.min, PRAGUE).astimezone(timezone.utc)
        rate = _decimal(daily_loss_pct)
        if not 0 < rate <= 100:
            raise ValueError("Daily loss limit percentage must be greater than zero and at most 100")
        result = {
            "risk_day": risk_day.isoformat(), "day_timezone": PRAGUE.key, "day_start_utc": opened.isoformat(),
            "reset_at_utc": reset_at.isoformat(), "daily_loss_pct": float(rate), "currency": profile.get("currency"),
        }
        key = (profile["server"], profile["login"], result["risk_day"])
        policy = verified_ftmo_policy(profile)
        if policy and rate > Decimal("4.5"):
            rate = Decimal("4.5")
            result["daily_loss_pct"] = float(rate)
        try:
            amounts = _observation(profile, snapshot, now, opened)
            unverified = None
        except _Unverified as exc:
            amounts = None
            unverified = exc

        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM connected_daily_risk WHERE server=? AND login=? AND risk_day=?",
                key,
            ).fetchone()
            ftmo_locks = dict(db.execute(
                "SELECT period, triggered_at FROM connected_ftmo_locks WHERE server=? AND login=? AND period IN (?, 'maximum')",
                key,
            ).fetchall())
            if amounts is not None and existing is not None:
                if (amounts["opening_balance"] != existing["opening_balance_minor"]
                        or amounts["digits"] != existing["digits"] or result["currency"] != existing["currency"]):
                    unverified = _Unverified("opening_balance_changed", "The reconstructed opening balance differs from the earlier reconciliation.")
                elif amounts["observed_at"] < existing["observed_at"]:
                    unverified = _Unverified("stale_account_data", "The MT5 snapshot is older than the previous reconciliation.")
            if unverified is not None:
                if ftmo_locks:
                    return {**result, **_locked_by_ftmo(ftmo_locks, key[2]), "data_verified": False,
                            "additional_reason": str(unverified)}
                if existing is not None and existing["triggered_at"]:
                    return self._paused(result, existing, data_verified=False, additional_reason=str(unverified))
                return {**result, "phase": "blocked_unverified", "data_verified": False,
                        "reason_code": unverified.code, "reason": str(unverified)}

            digits = amounts["digits"]
            net = amounts["realized"] + amounts["floating"]
            loss = max(0, -net)
            limit = int((Decimal(amounts["opening_balance"]) * rate / 100).to_integral_value(rounding=ROUND_CEILING))
            triggered_at = amounts["observed_at"] if loss >= limit else None
            row = db.execute(
                """INSERT INTO connected_daily_risk VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(server, login, risk_day) DO UPDATE SET
                       observed_at=excluded.observed_at,
                       triggered_at=coalesce(connected_daily_risk.triggered_at, excluded.triggered_at),
                       trigger_loss_minor=coalesce(connected_daily_risk.trigger_loss_minor, excluded.trigger_loss_minor),
                       trigger_limit_minor=coalesce(connected_daily_risk.trigger_limit_minor, excluded.trigger_limit_minor)
                   RETURNING *""",
                (*key, result["currency"], digits, amounts["opening_balance"], amounts["observed_at"],
                 triggered_at, loss if triggered_at else None, limit if triggered_at else None),
            ).fetchone()
            ftmo = _apply_ftmo_floors(db, key, profile, policy, amounts, rate, ftmo_locks)
        scale = 10 ** digits
        result.update({
            "observed_at": amounts["observed_at"], "opening_balance": amounts["opening_balance"] / scale,
            "balance": amounts["balance"] / scale, "equity": amounts["equity"] / scale,
            "net_realized": amounts["realized"] / scale, "floating": amounts["floating"] / scale,
            "external_cash_flow": amounts["external"] / scale, "daily_net_pnl": net / scale,
            "loss": loss / scale, "limit": limit / scale, "remaining": max(0, limit - loss) / scale,
            "equity_floor": (amounts["opening_balance"] + amounts["external"] - limit) / scale,
        })
        if ftmo.get("phase"):
            return {**result, **ftmo}
        result.update(ftmo)
        if ftmo:
            headroom = max(0, amounts["equity"] - _minor(result["equity_floor"], amounts["digits"]))
            result["remaining"] = min(result["remaining"], headroom / scale)
        if row["triggered_at"]:
            return self._paused(result, row, data_verified=True)
        return {
            **result, "phase": "active", "data_verified": True, "reason_code": "within_limit",
            "reason": "MT5 daily loss is below the configured limit.",
        }

    @staticmethod
    def _paused(result, row, *, data_verified, additional_reason=None) -> dict:
        scale = 10 ** row["digits"]
        return {
            **result, "phase": "paused_daily_loss", "data_verified": data_verified,
            "reason_code": "daily_loss_limit_reached",
            "reason": "The daily loss limit has been reached. Opening trades is locked until the next risk day in Prague.",
            "remaining": 0.0,
            "triggered_at": row["triggered_at"], "trigger_loss": row["trigger_loss_minor"] / scale,
            "trigger_limit": row["trigger_limit_minor"] / scale, "additional_reason": additional_reason,
        }


def _locked_by_ftmo(locks, day):
    if "maximum" in locks:
        return {"phase": "paused_maximum_loss", "reason_code": "ftmo_maximum_loss",
                "triggered_at": locks["maximum"], "remaining": 0,
                "reason": "The FTMO maximum-loss floor was reached. New exposure is locked."}
    return {"phase": "paused_daily_loss", "reason_code": "ftmo_daily_loss",
            "triggered_at": locks[day], "remaining": 0,
            "reason": "The FTMO daily floor was reached. New exposure is locked until the next Prague risk day."}


def _apply_ftmo_floors(db, key, profile, policy, amounts, rate, locks):
    server, login, day = key
    if policy not in ("ftmo_2_step", "ftmo_2_step_swing_3pct"):
        return {**_locked_by_ftmo(locks, day), "data_verified": False} if locks else {}
    try:
        if amounts["external"]:
            raise ValueError("External cash flows require reconciliation against the FTMO account baseline.")
        digits = amounts["digits"]
        midnight = Decimal(amounts["opening_balance"]).scaleb(-digits)
        equity = Decimal(amounts["equity"]).scaleb(-digits)
        floors = ftmo_equity_floors(
            policy, original_capital=profile.get("original_capital"), midnight_balance=midnight,
            internal_daily_loss_pct=rate,
        )
    except ValueError as exc:
        if locks:
            return {**_locked_by_ftmo(locks, day), "data_verified": False, "additional_reason": str(exc)}
        return {"phase": "blocked_unverified", "data_verified": False, "reason_code": "ftmo_baseline_unverified",
                "reason": "The FTMO capital and midnight baseline could not be verified.", "additional_reason": str(exc)}
    for period, floor in (("maximum", "ftmo_maximum_floor"), (day, "ftmo_daily_floor")):
        if period not in locks and equity <= floors[floor]:
            locks[period] = amounts["observed_at"]
            db.execute("INSERT INTO connected_ftmo_locks VALUES (?, ?, ?, ?)", (server, login, period, locks[period]))
    result = {"ftmo_equity_floors": {name: float(value) for name, value in floors.items()},
              "equity_floor": float(floors["effective_equity_floor"])}
    return {**result, **_locked_by_ftmo(locks, day), "data_verified": True} if locks else result
