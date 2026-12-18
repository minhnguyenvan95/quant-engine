"""Explicit market orders for the currently bound MT5 account."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from math import isfinite

from .mt5_adapter import MT5Reader, MT5Unavailable


MAGIC = 364272


class TradeBlocked(ValueError):
    pass


def _quantity(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise TradeBlocked("Enter a valid volume in lots.") from exc
    if (not number.is_finite() or not 0 < number <= 1_000_000
            or number.as_tuple().exponent < -8):
        raise TradeBlocked("Enter a positive volume with at most eight decimal places.")
    return number


def broker_permissions(account):
    return (
        account.get("broker_trade_mode") == "real" and account.get("account_mode") in {"netting", "hedging"}
        and all(account.get(key) is True for key in ("trade_allowed", "trade_expert", "terminal_trade_allowed"))
    )


def _require_permissions(reader, api):
    account = reader._account(api)
    terminal = reader._terminal(api)
    if not (
        reader.profile.data_path and getattr(account, "trade_mode", None) == 2
        and reader._mode(account) in {"netting", "hedging"}
        and getattr(account, "trade_allowed", False) is True
        and getattr(account, "trade_expert", False) is True
        and getattr(terminal, "trade_allowed", False) is True
        and getattr(terminal, "tradeapi_disabled", True) is False
    ):
        raise TradeBlocked("MT5 must be connected to the real account with Algo Trading and Python trading enabled.")
    return account


def _request(reader, api, account, intent):
    symbol = intent["symbol"]
    side = intent["action"]
    protection = intent.get("protect_until")
    automated = protection or intent.get("execution_until")
    if automated and (reader._mode(account) != "hedging" or datetime.now(timezone.utc) >= datetime.fromisoformat(automated)):
        raise TradeBlocked("The protected MT5 snapshot is stale or the account mode changed.")
    if side == "cancel":
        if not protection:
            raise TradeBlocked("A verified protection snapshot is required to cancel an order.")
        rows = api.orders_get(ticket=int(intent["ticket"]))
        if rows is None or len(rows) != 1 or rows[0].symbol != symbol or rows[0].magic != MAGIC:
            raise TradeBlocked("MT5 could not verify the pending order.")
        return {"action": api.TRADE_ACTION_REMOVE, "order": rows[0].ticket, "symbol": symbol, "magic": MAGIC}
    volume = _quantity(intent["volume"])
    position = None
    if side == "close":
        rows = api.positions_get(ticket=int(intent["ticket"]))
        if rows is None:
            raise TradeBlocked("MT5 could not verify the position.")
        expected = _quantity(intent.get("expected_volume", volume))
        if len(rows) != 1 or rows[0].symbol != symbol or _quantity(rows[0].volume) != expected or volume > expected:
            raise TradeBlocked("The position changed. Refresh it and confirm the close again.")
        position = rows[0]
        if automated and (position.magic != MAGIC or str(position.identifier) != intent["position_id"]):
            raise TradeBlocked("The protected position identity changed.")
        if position.type not in (api.POSITION_TYPE_BUY, api.POSITION_TYPE_SELL):
            raise TradeBlocked("MT5 returned an unsupported position type.")
        side = "sell" if position.type == api.POSITION_TYPE_BUY else "buy"
    else:
        expires_at = datetime.fromisoformat(intent["risk_expires_at"])
        if (datetime.now(timezone.utc) >= expires_at or account.balance != intent["balance"]
                or not isfinite(account.equity) or account.equity <= intent["equity_floor"]):
            raise TradeBlocked("The balance or risk status changed. Refresh and confirm the order again.")
        if reader._mode(account) == "netting":
            rows = api.positions_get(symbol=symbol)
            if rows is None or any(row.type != (api.POSITION_TYPE_BUY if side == "buy" else api.POSITION_TYPE_SELL)
                                   for row in rows):
                raise TradeBlocked("An opposite netting position exists or could not be checked. Close it first.")

    if not api.symbol_select(symbol, True):
        raise TradeBlocked("The selected MT5 symbol is unavailable.")
    info, tick = api.symbol_info(symbol), api.symbol_info_tick(symbol)
    if info is None or tick is None or getattr(info, "custom", False):
        raise TradeBlocked("MT5 could not provide a tradable symbol and quote.")
    if not (0 < tick.bid <= tick.ask and isfinite(tick.ask)
            and 0 <= datetime.now(timezone.utc).timestamp() - reader.quote_epoch(tick.time) <= 30):
        raise TradeBlocked("There is no fresh quote. Check the symbol and market hours.")
    minimum, maximum, step = map(_quantity, (info.volume_min, info.volume_max, info.volume_step))
    if not minimum <= volume <= maximum or volume % step:
        raise TradeBlocked(f"Invalid volume for {symbol}. Use {minimum}–{maximum} lots in steps of {step}.")

    # MT5 uses a bitmask in symbol_info and a different enum in trade requests.
    if info.trade_exemode in (0, 1) or info.filling_mode & 1:
        filling = api.ORDER_FILLING_FOK
    elif info.filling_mode & 2:
        filling = api.ORDER_FILLING_IOC
    else:
        raise TradeBlocked("The symbol has no supported immediate fill policy.")
    order = {
        "action": api.TRADE_ACTION_DEAL, "symbol": symbol, "volume": float(volume),
        "type": api.ORDER_TYPE_BUY if side == "buy" else api.ORDER_TYPE_SELL,
        "deviation": 20, "magic": MAGIC, "comment": "QE-" + intent["id"][:24],
        "type_filling": filling,
    }
    if info.trade_exemode != 2:  # Market Execution does not require a request price.
        order["price"] = tick.ask if side == "buy" else tick.bid
    if position is not None:
        order["position"] = position.ticket
    return order


def send_market_order(reader: MT5Reader, intent: dict) -> dict:
    try:
        with reader._connection() as (api, _):
            account = _require_permissions(reader, api)
            request = _request(reader, api, account, intent)
            if intent["action"] != "cancel":
                check = api.order_check(request)
                if check is None or check.retcode != 0:
                    code = getattr(check, "retcode", "unavailable")
                    raise TradeBlocked(f"MT5 order check failed ({code}). Check the symbol, funds, and trading session.")
            account = _require_permissions(reader, api)
            expiry = intent.get("protect_until") or intent.get("execution_until")
            if expiry:
                if datetime.now(timezone.utc) >= datetime.fromisoformat(expiry):
                    raise TradeBlocked("The protection snapshot expired before sending.")
                if intent["action"] == "close":
                    rows = api.positions_get(ticket=int(intent["ticket"]))
                    if (rows is None or len(rows) != 1 or rows[0].symbol != intent["symbol"]
                            or rows[0].magic != MAGIC or str(rows[0].identifier) != intent["position_id"]
                            or _quantity(rows[0].volume) != _quantity(intent.get("expected_volume", intent["volume"]))):
                        raise TradeBlocked("The protected position changed before sending.")
                if intent["action"] in ("buy", "sell"):
                    positions = api.positions_get(symbol=intent["symbol"])
                    pending = api.orders_get(symbol=intent["symbol"])
                    actual = sorted((str(row.identifier), str(_quantity(row.volume)), row.type, row.magic)
                                    for row in positions) if positions is not None else None
                    if pending is None or pending or actual != [tuple(row) for row in intent["expected_positions"]]:
                        raise TradeBlocked("Positions or pending orders changed before sending.")
                    projected = getattr(check, "equity", None)
                    if projected is None or not isfinite(projected) or projected <= intent["equity_floor"]:
                        raise TradeBlocked("The order check did not verify sufficient equity above the loss floor.")
            if intent["action"] in ("buy", "sell") and (
                datetime.now(timezone.utc) >= datetime.fromisoformat(intent["risk_expires_at"])
                or account.balance != intent["balance"] or not isfinite(account.equity)
                or account.equity <= intent["equity_floor"]
            ):
                raise TradeBlocked("The account changed after the order check. Confirm a new order.")
            result = api.order_send(request)
            if result is None:
                return {"status": "UNKNOWN"}
            if result.retcode == api.TRADE_RETCODE_DONE:
                status = "DONE"
            elif result.retcode == api.TRADE_RETCODE_DONE_PARTIAL:
                status = "PARTIAL"
            elif result.retcode in {10004, 10006, 10013, 10014, 10015, 10016, 10017, 10018, 10019,
                                   10020, 10021, 10024, 10027, 10030, 10035, 10038, 10042, 10043, 10044}:
                status = "REJECTED"
            else:
                status = "UNKNOWN"
            return {"status": status, "retcode": result.retcode, "order": str(result.order),
                    "deal": str(result.deal), "volume": result.volume, "price": result.price}
    except TradeBlocked as exc:
        return {"status": "REJECTED", "message": str(exc)}
    except MT5Unavailable:
        return {"status": "UNKNOWN"}
