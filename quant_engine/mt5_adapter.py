"""MetaTrader 5 account and market observations, with explicit account binding."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import PureWindowsPath
import re
from threading import Lock
from typing import TYPE_CHECKING

from .mt5_clock import FTMO_MARKET_CLOCK, broker_label, quote_epoch, utc_from_label

if TYPE_CHECKING:
    import pandas as pd


_TERMINAL_LOCK = Lock()
_HISTORY_WINDOW = timedelta(days=7)
_NO_HISTORY_CODE = -4
_TICKET_FIELDS = {"ticket", "identifier", "order", "position_id", "position_by_id"}
_POSITION_FIELDS = (
    "ticket", "identifier", "symbol", "type", "time", "time_msc", "time_update", "time_update_msc",
    "volume", "price_open", "price_current", "sl", "tp", "swap", "profit", "magic", "reason",
)
_ORDER_FIELDS = (
    "ticket", "symbol", "type", "state", "time_setup", "time_setup_msc", "time_expiration", "type_time",
    "volume_initial", "volume_current", "price_open", "price_current", "price_stoplimit", "sl", "tp",
    "position_id", "position_by_id", "magic", "reason",
)
_DEAL_FIELDS = (
    "ticket", "order", "position_id", "symbol", "type", "entry", "time", "time_msc", "volume",
    "price", "profit", "swap", "commission", "fee", "magic", "reason", "comment",
)


class MT5Unavailable(RuntimeError):
    pass


class MT5HistoryMissing(MT5Unavailable):
    def __init__(self, detail="", *, first_available_utc=None):
        self.first_available_utc = first_available_utc
        super().__init__("No completed M1 bars are available for this symbol and time range. "
                         + (detail or "Choose a range with market data."))


class MT5HistoryUnavailable(MT5Unavailable):
    def __init__(self, detail=""):
        self.detail = detail
        super().__init__("MT5 could not retrieve valid M1 history. "
                         + (detail or "Check the symbol and its chart history, then try again."))


def _rows(rows, fields: tuple[str, ...], source: str) -> list[dict]:
    if rows is None:
        raise MT5Unavailable(f"MT5 could not read {source}")
    result = []
    for row in rows:
        item = {}
        for field in fields:
            value = getattr(row, field, None)
            if value is not None and field in _TICKET_FIELDS:
                # MT5 ticket IDs are 64-bit integers. JSON numbers would lose precision in the browser.
                value = str(value)
            elif isinstance(value, float) and not isfinite(value):
                value = None
            item[field] = value
        result.append(item)
    return result


def probe_account(terminal_path: str, api=None) -> dict:
    """Identify the existing logged-in account on an approved terminal."""
    terminal = PureWindowsPath(terminal_path)
    if not terminal.is_absolute() or terminal.name.casefold() not in {"terminal.exe", "terminal64.exe"}:
        raise ValueError("Invalid terminal executable path")
    try:
        api = api if api is not None else import_module("MetaTrader5")
    except ImportError as exc:
        raise MT5Unavailable("MetaTrader5 is unavailable") from exc
    with _TERMINAL_LOCK:
        try:
            if not api.initialize(str(terminal), timeout=5000):
                raise MT5Unavailable("Could not connect to the approved terminal")
            info, account = api.terminal_info(), api.account_info()
            if (
                info is None or not info.connected or PureWindowsPath(info.path) != terminal.parent
                or not PureWindowsPath(info.data_path).is_absolute() or account is None
                or account.login <= 0 or not account.server
            ):
                raise MT5Unavailable("The approved terminal does not have a matching connected account")
            result = MT5Reader._account_snapshot(account, datetime.now(timezone.utc))
            return {**result, "terminal_path": str(terminal), "data_path": info.data_path}
        finally:
            api.shutdown()


@dataclass(frozen=True)
class MT5Profile:
    terminal_path: str
    login: int
    server: str
    data_path: str | None = None
    currency: str | None = None
    account_mode: str = "unknown"
    market_clock: str | None = None

    def __post_init__(self):
        terminal = PureWindowsPath(self.terminal_path)
        if (
            not terminal.is_absolute()
            or terminal.name.lower() not in {"terminal.exe", "terminal64.exe"}
            or type(self.login) is not int or self.login <= 0 or not self.server.strip()
        ):
            raise ValueError("An absolute MT5 terminal path, login and server are required")
        if self.market_clock is not None and (
            self.market_clock != FTMO_MARKET_CLOCK or not re.fullmatch(r"FTMO-Server[0-9]*", self.server, re.IGNORECASE)
        ):
            raise ValueError("The market clock does not match the MT5 server")


class MT5Reader:
    def __init__(self, profile: MT5Profile, api=None):
        self.profile = profile
        self._api = api

    def quote_epoch(self, seconds):
        try:
            return quote_epoch(seconds, self.profile.market_clock)
        except (ValueError, OverflowError, OSError) as exc:
            raise MT5Unavailable("MT5 quote time could not be normalized") from exc

    def _bar_times(self, bars):
        if self.profile.market_clock is None:
            return bars
        try:
            normalized = bars.set_axis(bars.index.map(lambda stamp: utc_from_label(stamp, self.profile.market_clock)))
        except ValueError as exc:
            raise MT5Unavailable("MT5 candle times could not be normalized") from exc
        if normalized.index.has_duplicates or not normalized.index.is_monotonic_increasing:
            raise MT5Unavailable("MT5 candle times conflict after conversion to UTC")
        return normalized

    def _account(self, api):
        account = api.account_info()
        if account is None or (account.login, account.server) != (self.profile.login, self.profile.server):
            raise MT5Unavailable("MT5 account identity does not match the profile")
        if self.profile.currency and account.currency != self.profile.currency:
            raise MT5Unavailable("MT5 account currency does not match the profile")
        if self.profile.account_mode != "unknown" and self._mode(account) != self.profile.account_mode:
            raise MT5Unavailable("MT5 accounting mode does not match the profile")
        return account

    @staticmethod
    def _mode(account):
        return {0: "netting", 1: "netting", 2: "hedging"}.get(account.margin_mode, "unknown")

    def _terminal(self, api):
        terminal = api.terminal_info()
        if (
            terminal is None or not terminal.connected
            or PureWindowsPath(terminal.path) != PureWindowsPath(self.profile.terminal_path).parent
            or PureWindowsPath(terminal.data_path) != PureWindowsPath(self.profile.data_path)
        ):
            raise MT5Unavailable("MT5 terminal path, data directory or connection did not match the profile")
        return terminal

    @contextmanager
    def _session(self):
        try:
            api = self._api if self._api is not None else import_module("MetaTrader5")
        except ImportError as exc:
            raise MT5Unavailable("MetaTrader5 is unavailable") from exc
        with _TERMINAL_LOCK:
            try:
                if not api.initialize(self.profile.terminal_path, timeout=5000):
                    raise MT5Unavailable("Could not connect to the configured MT5 terminal")
                yield api
            finally:
                api.shutdown()

    @contextmanager
    def _connection(self):
        with self._session() as api:
            if self.profile.data_path:
                self._terminal(api)
            yield api, self._account(api)
            self._account(api)
            if self.profile.data_path:
                self._terminal(api)

    @staticmethod
    def _account_snapshot(account, now: datetime) -> dict:
        financial_fields = {
            field: float(getattr(account, field))
            for field in ("balance", "equity", "margin", "margin_free")
        }
        if not all(map(isfinite, financial_fields.values())):
            raise MT5Unavailable("MT5 returned invalid account amounts")
        for field in ("margin_level", "profit", "credit"):
            value = getattr(account, field, None)
            financial_fields[field] = float(value) if value is not None and isfinite(value) else None
        return {
            "login": int(account.login),
            "server": account.server,
            "currency": account.currency,
            "currency_digits": getattr(account, "currency_digits", None),
            **financial_fields,
            "account_mode": MT5Reader._mode(account) if hasattr(account, "margin_mode") else "unknown",
            "broker_trade_mode": {0: "demo", 1: "contest", 2: "real"}.get(
                getattr(account, "trade_mode", None), "unknown",
            ),
            "fifo_close": getattr(account, "fifo_close", False) is True,
            "trade_allowed": getattr(account, "trade_allowed", False) is True,
            "trade_expert": getattr(account, "trade_expert", False) is True,
            "observed_at": now.isoformat(),
        }

    def account(self) -> dict:
        with self._connection() as (_, account):
            return self._account_snapshot(account, datetime.now(timezone.utc))

    def dashboard(self) -> dict:
        with self._session() as api:
            terminal = self._terminal(api) if self.profile.data_path else None
            account = self._account(api)
            now = datetime.now(timezone.utc)
            history_from = now - _HISTORY_WINDOW
            ftmo_clock = re.fullmatch(r"FTMO-Server[0-9]*", account.server, re.IGNORECASE) is not None
            # FTMO publishes a MetaTrader platform clock of GMT+2/GMT+3. The
            # risk calculator tests both that representation and UTC at the reset.
            risk_history_to = now + timedelta(hours=3) if ftmo_clock else now
            snapshot = self._account_snapshot(account, now)
            if terminal is not None:
                snapshot["terminal_trade_allowed"] = (
                    getattr(terminal, "trade_allowed", False) is True
                    and getattr(terminal, "tradeapi_disabled", True) is False
                )
            positions = _rows(api.positions_get(), _POSITION_FIELDS, "open positions")
            orders = _rows(api.orders_get(), _ORDER_FIELDS, "active orders")
            deals = _rows(api.history_deals_get(history_from, risk_history_to), _DEAL_FIELDS, "deal history")
            reported_total = api.history_deals_total(history_from, risk_history_to)
            deals.sort(key=lambda item: (item["time_msc"] or (item["time"] or 0) * 1000,
                                         int(item["ticket"] or 0)), reverse=True)
            verified = self._account(api)
            balance_stable = (
                float(verified.balance) == snapshot["balance"]
                and getattr(verified, "credit", None) == snapshot["credit"]
                and getattr(verified, "currency_digits", None) == snapshot["currency_digits"]
            )
            if terminal is not None:
                self._terminal(api)
            return {
                "account": snapshot,
                "positions": positions,
                "orders": orders,
                "deals": deals,
                "history_from_utc": history_from.isoformat(),
                "history_to_utc": now.isoformat(),
                "risk_history_to_utc": risk_history_to.isoformat(),
                "deal_time_basis": "utc_or_ftmo_server" if ftmo_clock else None,
                "history_complete": balance_stable and type(reported_total) is int and reported_total == len(deals),
            }

    def account_history(self) -> dict:
        """Read the complete deal journal from the bound account on demand."""
        with self._connection() as (api, account):
            now = datetime.now(timezone.utc)
            start = datetime(2000, 1, 1, tzinfo=timezone.utc)
            ftmo_clock = re.fullmatch(r"FTMO-Server[0-9]*", account.server, re.IGNORECASE) is not None
            end = now + timedelta(hours=3) if ftmo_clock else now
            deals = _rows(api.history_deals_get(start, end), _DEAL_FIELDS, "account deal history")
            count = api.history_deals_total(start, end)
            verified = self._account(api)
            if (type(count) is not int or count != len(deals) or verified.balance != account.balance
                    or getattr(verified, "credit", None) != getattr(account, "credit", None)
                    or any(not deal["ticket"] for deal in deals) or len({deal["ticket"] for deal in deals}) != count):
                raise MT5Unavailable("The complete account deal journal could not be verified")
            deals.sort(key=lambda row: (row["time_msc"] or (row["time"] or 0) * 1000, int(row["ticket"])), reverse=True)
            return {"account": self._account_snapshot(account, now), "deals": deals,
                    "history_from_utc": start.isoformat(), "history_to_utc": now.isoformat(),
                    "risk_history_to_utc": end.isoformat(), "history_complete": True}

    def completed_m1(self, symbol: str, as_of_open, count: int) -> pd.DataFrame:
        from .market import mt5_rates_frame, utc_minute

        stamp = utc_minute(as_of_open)
        if type(count) is not int or count < 2 or not symbol.strip():
            raise ValueError("A symbol and at least two completed bars are required")
        last_open = broker_label((stamp - timedelta(minutes=1)).to_pydatetime(), self.profile.market_clock)
        with self._connection() as (api, _):
            rates = api.copy_rates_from(symbol, api.TIMEFRAME_M1, last_open, count)
            bars = self._bar_times(mt5_rates_frame(rates))
            if len(bars) != count or bars.index[-1] >= stamp:
                raise MT5Unavailable("Incomplete or unclosed M1 history returned by MT5")
            return bars

    def instrument(self, symbol: str) -> dict:
        """Inspect a broker instrument without changing Market Watch or submitting an order."""
        if not re.fullmatch(r"[\x21-\x7E]{1,32}", symbol):
            raise ValueError("Invalid MT5 symbol")
        with self._connection() as (api, _):
            info = api.symbol_info(symbol)
            if info is None or info.name != symbol or getattr(info, "custom", True):
                raise MT5Unavailable("MT5 did not return the requested broker instrument")
            now = datetime.now(timezone.utc)
            tick = api.symbol_info_tick(symbol)
            fields = (
                "description", "path", "digits", "point", "currency_profit", "currency_margin",
                "trade_tick_size", "trade_tick_value_profit", "trade_tick_value_loss",
                "trade_contract_size", "volume_min", "volume_max", "volume_step", "volume_limit",
                "trade_mode", "trade_exemode",
                "trade_calc_mode",
            )
            contract = _rows((info,), fields, "contract specification")[0]
            sizes = ("point", "trade_tick_size", "trade_contract_size", "volume_min", "volume_max", "volume_step")
            valid = (all(contract[key] is not None and contract[key] > 0 for key in sizes)
                     and contract["volume_min"] <= contract["volume_max"] and bool(contract["currency_profit"]))
            quote = None
            if tick is not None and 0 < tick.bid <= tick.ask and isfinite(tick.ask) and tick.time > 0:
                observed = self.quote_epoch(tick.time)
                quote = {"bid": tick.bid, "ask": tick.ask, "time": observed,
                         "current": 0 <= now.timestamp() - observed <= 30}
            return {"symbol": symbol, "observed_at": now.isoformat(), "contract": contract,
                    "contract_observed": valid, "quote": quote}

    def history_m1(self, symbol: str, start_open, end_open) -> pd.DataFrame:
        from .market import completed_m1_range, mt5_rates_frame

        start, end = completed_m1_range(start_open, end_open)
        if not symbol.strip():
            raise ValueError("A symbol is required")
        last = end - timedelta(minutes=1)
        with self._connection() as (api, _):
            raw_start = broker_label(start.to_pydatetime(), self.profile.market_clock)
            raw_end = broker_label(last.to_pydatetime(), self.profile.market_clock)
            rates = api.copy_rates_range(symbol, api.TIMEFRAME_M1, raw_start, raw_end)
            if rates is None:
                code = api.last_error()[0]
                if code == _NO_HISTORY_CODE:
                    raise MT5HistoryMissing()
                raise MT5HistoryUnavailable(f"Terminal error {code} while reading M1 bars.")
            if not len(rates):
                raise MT5HistoryMissing()
            try:
                bars = self._bar_times(mt5_rates_frame(rates))
            except (ValueError, KeyError, MT5Unavailable) as exc:
                raise MT5HistoryUnavailable(str(exc)) from exc
            if bars.index[0] >= end:
                raise MT5HistoryMissing(first_available_utc=bars.index[0].isoformat())
            if bars.index[0] < start or bars.index[-1] >= end:
                raise MT5HistoryUnavailable("The terminal returned bars outside the requested range.")
            return bars
