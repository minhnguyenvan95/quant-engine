"""Explicit market orders for the currently bound MT5 account."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from math import isfinite

from .execution import Instrument
from .mt5_adapter import MT5Reader, MT5Unavailable


MAGIC = 364272


class TradeBlocked(ValueError):
    pass


def portfolio_tag(allocation_id):
    return "P" + sha256(allocation_id.encode()).hexdigest()[:7].upper()


def portfolio_order_comment(intent_id, allocations):
    members = sorted(allocations)
    tag = (portfolio_tag(members[0]) if len(members) == 1
           else "M" + sha256("\0".join(members).encode()).hexdigest()[:7].upper())
    # MetaTrader5 5.0.6231 rejects trade comments over 29 characters.
    return f"QE-{tag}-{intent_id[:17]}"


def trade_comment(intent_id, request):
    return request.get("broker_comment") or "QE-" + intent_id[:24]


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


def opposite_signal_reason(position_sides, target):
    if target > 0 and 1 in position_sides:
        return "An open SELL position blocks a new BUY position."
    if target < 0 and 0 in position_sides:
        return "An open BUY position blocks a new SELL position."
    return None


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


def _fresh_tick(reader, api, symbol):
    tick = api.symbol_info_tick(symbol)
    if tick is None or not (0 < tick.bid <= tick.ask and isfinite(tick.ask)
                           and 0 <= datetime.now(timezone.utc).timestamp() - reader.quote_epoch(tick.time) <= 30):
        raise TradeBlocked("There is no fresh quote. Check the symbol and market hours.")
    return tick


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
    info = api.symbol_info(symbol)
    if info is None or getattr(info, "custom", False):
        raise TradeBlocked("MT5 could not provide a tradable symbol.")
    tick = _fresh_tick(reader, api, symbol)
    minimum, maximum, step = map(_quantity, (info.volume_min, info.volume_max, info.volume_step))
    if not minimum <= volume <= maximum or volume % step:
        raise TradeBlocked(f"Invalid volume for {symbol}. Use {minimum}–{maximum} lots in steps of {step}.")
    if position is not None:
        residual = _quantity(position.volume) - volume
        if residual and (residual < minimum or residual % step):
            raise TradeBlocked("The remaining position would violate MT5 minimum lot or volume step.")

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
        "deviation": 20, "magic": MAGIC, "comment": trade_comment(intent["id"], intent),
        "type_filling": filling,
    }
    if info.trade_exemode != 2:  # Market Execution does not require a request price.
        order["price"] = tick.ask if side == "buy" else tick.bid
    if position is not None:
        order["position"] = position.ticket
    return order


def _check_portfolio_book(api, intent):
    positions = api.positions_get(symbol=intent["symbol"])
    pending = api.orders_get(symbol=intent["symbol"])
    actual = sorted((str(row.identifier), str(_quantity(row.volume)), row.type, row.magic)
                    for row in positions) if positions is not None else None
    if pending is None or pending or actual != [tuple(row) for row in intent["expected_positions"]]:
        raise TradeBlocked("Positions or pending orders changed before sending.")
    if intent["action"] in ("buy", "sell"):
        portfolio_position_ids = intent.get("portfolio_position_ids")
        sides = {row.type for row in positions
                 if portfolio_position_ids is None or str(row.identifier) in portfolio_position_ids}
        reason = opposite_signal_reason(sides, 1 if intent["action"] == "buy" else -1)
        if reason:
            raise TradeBlocked(reason)
    return positions


def _check_portfolio_size(reader, api, account, intent, positions):
    symbol = intent["symbol"]
    info = api.symbol_info(symbol)
    if info is None or Decimal(str(info.trade_contract_size)) != Decimal(intent["contract_size"]):
        raise TradeBlocked("The verified MT5 contract size changed before sending.")
    if not isfinite(account.equity) or Decimal(str(account.equity)) < Decimal(intent["capital_commitment"]):
        raise TradeBlocked("Account equity no longer covers the effective portfolio reservations.")
    tick = _fresh_tick(reader, api, symbol)
    instrument = Instrument(info.trade_contract_size, info.volume_min, info.volume_step, info.volume_max)
    target = instrument.target_lots(Decimal(intent["target_notional"]), tick.ask)
    buying = intent["action"] == "buy"
    side = api.POSITION_TYPE_BUY if buying else api.POSITION_TYPE_SELL
    scope = intent.get("sizing_positions")
    scoped = positions if scope is None else [row for row in positions if str(row.identifier) in scope]
    if any(row.type != side for row in scoped):
        raise TradeBlocked("Close the opposite position before increasing portfolio exposure.")
    volume = _quantity(intent["volume"])
    ending = sum((_quantity(row.volume) for row in scoped), volume)
    total = sum((_quantity(row.volume) for row in positions if row.type == side), volume)
    limit = Decimal(str(getattr(info, "volume_limit", 0)))
    if not limit.is_finite() or limit < 0 or (limit and total > limit):
        raise TradeBlocked("The resulting exposure exceeds the MT5 symbol volume limit.")
    if (target > 0) != buying or ending > abs(target):
        raise TradeBlocked("The current quote no longer supports the order within the portfolio allocation.")


def send_market_order(reader: MT5Reader, intent: dict) -> dict:
    stage = "preflight"
    try:
        with reader._connection() as (api, _):
            account = _require_permissions(reader, api)
            request = _request(reader, api, account, intent)
            if intent["action"] != "cancel":
                stage = "order_check"
                check = api.order_check(request)
                if check is None:
                    code, detail = api.last_error()
                    raise TradeBlocked(f"MT5 order check failed (SDK error {code}). {detail}")
                if check.retcode != 0:
                    raise TradeBlocked(f"MT5 order check failed ({check.retcode}). {check.comment}".rstrip())
            stage = "pre-send validation"
            account = _require_permissions(reader, api)
            expiry = intent.get("protect_until") or intent.get("execution_until")
            if expiry:
                if datetime.now(timezone.utc) >= datetime.fromisoformat(expiry):
                    raise TradeBlocked("The protection snapshot expired before sending.")
                if intent["action"] == "close":
                    rows = api.positions_get(ticket=int(intent["ticket"]))
                    if (rows is None or len(rows) != 1 or rows[0].symbol != intent["symbol"]
                            or rows[0].magic != MAGIC or str(rows[0].identifier) != intent["position_id"]
                            or ("position_side" in intent and rows[0].type != intent["position_side"])
                            or _quantity(rows[0].volume) != _quantity(intent.get("expected_volume", intent["volume"]))):
                        raise TradeBlocked("The protected position changed before sending.")
                    if intent.get("execution_until"):
                        _check_portfolio_book(api, intent)
                if intent["action"] in ("buy", "sell"):
                    positions = _check_portfolio_book(api, intent)
                    if "target_notional" in intent:
                        _check_portfolio_size(reader, api, account, intent, positions)
                    projected = getattr(check, "equity", None)
                    if projected is None or not isfinite(projected) or projected <= intent["equity_floor"]:
                        raise TradeBlocked("The order check did not verify sufficient equity above the loss floor.")
            if intent["action"] in ("buy", "sell") and (
                datetime.now(timezone.utc) >= datetime.fromisoformat(intent["risk_expires_at"])
                or account.balance != intent["balance"] or not isfinite(account.equity)
                or account.equity <= intent["equity_floor"]
            ):
                raise TradeBlocked("The account changed after the order check. Confirm a new order.")
            if expiry and datetime.now(timezone.utc) >= datetime.fromisoformat(expiry):
                raise TradeBlocked("The execution window closed before sending.")
            stage = "order_send"
            result = api.order_send(request)
            if result is None:
                return {"status": "UNKNOWN", "stage": stage, "message": "MT5 returned no order receipt."}
            if result.retcode == api.TRADE_RETCODE_DONE:
                status = "DONE"
            elif result.retcode == api.TRADE_RETCODE_DONE_PARTIAL:
                status = "PARTIAL"
            elif result.retcode in {10004, 10006, 10013, 10014, 10015, 10016, 10017, 10018, 10019,
                                   10020, 10021, 10024, 10027, 10030, 10035, 10038, 10042, 10043, 10044}:
                status = "REJECTED"
            else:
                status = "UNKNOWN"
            response = {"status": status, "retcode": result.retcode, "order": str(result.order),
                        "deal": str(result.deal), "volume": result.volume, "price": result.price}
            if status != "DONE":
                response["stage"] = stage
                if getattr(result, "comment", None):
                    response["message"] = result.comment
            return response
    except TradeBlocked as exc:
        return {"status": "REJECTED", "stage": stage, "message": str(exc)}
    except MT5Unavailable:
        return {"status": "UNKNOWN", "stage": stage, "message": "The MT5 connection ended before an order result was verified."}
