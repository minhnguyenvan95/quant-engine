"""Automated trading prerequisites and FTMO CFD equity floors."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


FTMO_OBJECTIVES_URL = "https://ftmo.com/en/trading-objectives/"
FTMO_INFRASTRUCTURE_URL = "https://ftmo.com/faq/how-does-the-ftmo-technical-infrastructure-work/"
POLICY_VERSION = "ftmo-cfd-2026-12-17"
_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class _Policy:
    product: str
    stages: tuple[str, ...]
    daily_loss_pct: int
    maximum_loss_type: str
    effective_from: str | None = None

    def metadata(self, policy_id: str) -> dict[str, Any]:
        return {
            "id": policy_id,
            "version": POLICY_VERSION,
            "product": self.product,
            "stages": list(self.stages),
            "source_url": FTMO_OBJECTIVES_URL,
            "source_checked_on": "2026-12-17",
            "effective_from": self.effective_from,
            "reset_timezone": "Europe/Prague",
            "daily_loss_pct_of_initial_capital": self.daily_loss_pct,
            "maximum_loss_pct_of_initial_capital": 10,
            "maximum_loss_type": self.maximum_loss_type,
            "daily_floor_formula": f"midnight_balance - initial_capital * {self.daily_loss_pct} / 100",
            "maximum_floor_formula": (
                "max(initial_capital, highest_midnight_balance) - initial_capital * 10 / 100"
                if self.maximum_loss_type == "eod_trailing"
                else "initial_capital - initial_capital * 10 / 100"
            ),
        }


_POLICIES = {
    "ftmo_1_step": _Policy("1-Step", ("challenge", "ftmo_account"), 3, "eod_trailing"),
    "ftmo_2_step": _Policy("2-Step", ("challenge", "verification", "ftmo_account"), 5, "static"),
    "ftmo_2_step_swing_3pct": _Policy(
        "2-Step Swing, 3% daily limit", ("challenge", "verification", "ftmo_account"), 3,
        "static", "2026-12-17",
    ),
}


def _decimal(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Expected a finite amount") from exc
    if not result.is_finite():
        raise ValueError("Expected a finite amount")
    return result


def ftmo_equity_floors(
    policy_id: str,
    *,
    original_capital: Any,
    midnight_balance: Any,
    highest_midnight_balance: Any = None,
    safety_buffer: Any = 0,
    external_cash_flow: Any = 0,
    internal_daily_loss_pct: Any = "4.5",
) -> dict[str, Decimal]:
    """Calculate floors using already verified balances for the same FTMO account."""
    policy = _POLICIES[policy_id]
    initial, midnight = _decimal(original_capital), _decimal(midnight_balance)
    buffer, cash_flow = _decimal(safety_buffer), _decimal(external_cash_flow)
    internal_rate = _decimal(internal_daily_loss_pct)
    if initial <= 0 or midnight <= 0 or buffer < 0 or not 0 < internal_rate < _HUNDRED:
        raise ValueError("Invalid account capital, balance, buffer or internal limit")
    high = initial
    if policy.maximum_loss_type == "eod_trailing":
        observed_high = _decimal(highest_midnight_balance)
        if observed_high < midnight:
            raise ValueError("Verified midnight high must include the current midnight balance")
        high = max(initial, observed_high)
    daily = midnight - initial * policy.daily_loss_pct / _HUNDRED
    maximum = high - initial * Decimal("0.10")
    internal = midnight + cash_flow - midnight * internal_rate / _HUNDRED
    return {
        "ftmo_daily_floor": daily,
        "ftmo_maximum_floor": maximum,
        "internal_daily_floor": internal,
        "safety_buffer": buffer,
        "effective_equity_floor": max(daily, maximum, internal) + buffer,
    }


def _positive_amount(value: Any) -> bool:
    try:
        return _decimal(value) > 0
    except ValueError:
        return False


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def verified_ftmo_policy(profile: dict) -> str | None:
    terms = profile.get("program_terms")
    if not isinstance(terms, dict):
        return None
    policy_id = terms.get("policy_id")
    policy = _POLICIES.get(policy_id) if isinstance(policy_id, str) else None
    if (str(profile.get("program", "")).casefold() == "ftmo" and policy is not None
            and profile.get("stage") in policy.stages and terms.get("version") == POLICY_VERSION
            and _present(terms.get("evidence_reference"))):
        return policy_id
    return None


def record_standard_2_step(profile: dict, body: dict) -> dict:
    """Record the account owner's attestation for this specific FTMO profile."""
    stage, reference = body.get("stage"), body.get("evidence_reference")
    if not str(profile["server"]).casefold().startswith("ftmo-"):
        raise ValueError("The configured MT5 server is not an FTMO server.")
    if stage not in _POLICIES["ftmo_2_step"].stages:
        raise ValueError("Select the account stage shown in the FTMO Client Area.")
    if not _present(reference) or len(reference) > 250:
        raise ValueError("Enter the FTMO evidence reference for this account.")
    if body.get("currency") != profile["currency"] or body.get("attested") is not True:
        raise ValueError("Confirm the original capital in the currency of this specific account.")
    capital = _decimal(body.get("original_capital"))
    if (not 0 < capital <= 10**12
            or capital != capital.quantize(Decimal(1).scaleb(-profile["currency_digits"]))):
        raise ValueError("Enter a positive original capital in the account currency.")
    terms = {"policy_id": "ftmo_2_step", "version": POLICY_VERSION, "account_type": "standard",
             "evidence_reference": reference.strip(), "restrictions_verified": False}
    window_text = body.get("execution_windows_utc") or ""
    if not isinstance(window_text, str) or len(window_text) > 10_000:
        raise ValueError("Enter a valid list of reviewed UTC execution windows.")
    if window_text.strip():
        calendar_source = body.get("calendar_source")
        if not _present(calendar_source) or len(calendar_source) > 250:
            raise ValueError("Reference the broker sessions and FTMO restrictions used to review these windows.")
        now = datetime.now(timezone.utc)
        windows = []
        for line in window_text.strip().splitlines():
            times = line.split()
            if len(times) != 2 or not all(value.endswith("Z") for value in times):
                raise ValueError("Each line must contain two UTC timestamps ending in Z.")
            start, end = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in times]
            if not start < end <= now + timedelta(days=31) or end - start > timedelta(hours=24):
                raise ValueError("Review a maximum of 24 hours per window and 31 days ahead.")
            windows.append((start, end))
        windows.sort()
        if any(first[1] > second[0] for first, second in zip(windows, windows[1:])):
            raise ValueError("Execution windows must not overlap.")
        terms.update({
            "restrictions_verified": True, "calendar_source": calendar_source.strip(), "calendar_stage": stage,
            "calendar_symbol": "US100.cash",
            "execution_windows_utc": [[a.isoformat(), b.isoformat()] for a, b in windows],
        })
    return {**profile, "program": "FTMO", "stage": stage, "original_capital": str(capital), "program_terms": terms}


def allowed_reduction_until(profile, symbol, now):
    """An FTMO Standard funded account needs an attested open, unrestricted execution window."""
    if verified_ftmo_policy(profile) is None:
        return None
    if profile.get("stage") in {"challenge", "verification"}:
        return now + timedelta(seconds=15)
    window = reviewed_execution_window(profile, symbol, now)
    return window[1] if window else None


def _reviewed_windows(profile, symbol):
    if verified_ftmo_policy(profile) is None:
        return ()
    terms = profile["program_terms"]
    if (terms.get("calendar_stage") != profile["stage"] or terms.get("calendar_symbol") != symbol
            or not _present(terms.get("calendar_source")) or terms.get("restrictions_verified") is not True):
        return ()
    windows = []
    try:
        for first, last in terms.get("execution_windows_utc", ()):
            start, end = datetime.fromisoformat(first), datetime.fromisoformat(last)
            if (start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0)
                    or not timedelta(0) < end - start <= timedelta(hours=24)):
                return ()
            windows.append((start, end))
    except (TypeError, ValueError):
        return ()
    windows.sort()
    if any(first[1] > second[0] for first, second in zip(windows, windows[1:])):
        return ()
    return tuple(windows)


def reviewed_execution_window(profile, symbol, now):
    return next(((start, end) for start, end in _reviewed_windows(profile, symbol) if start <= now < end), None)


def execution_calendar_status(profile, symbol, now):
    windows = _reviewed_windows(profile, symbol)
    if not windows:
        return {"status": "unverified"}
    for start, end in windows:
        if start <= now < end:
            return {"status": "active", "open_at_utc": start.isoformat(), "close_at_utc": end.isoformat()}
        if now < start:
            return {"status": "waiting", "next_open_at_utc": start.isoformat()}
    return {"status": "expired", "last_close_at_utc": windows[-1][1].isoformat()}


def assess_live_readiness(
    profile: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    runtime: dict[str, Any] | None = None,
    canonical_instrument: str = "US100",
    now: datetime | None = None,
    blackout: dict | None = None,
) -> dict[str, Any]:
    """Report prerequisites. Runtime evidence comes from the backend, never from a client request."""
    runtime = runtime or {}
    account = snapshot.get("account") or {}
    policy_id = verified_ftmo_policy(profile)
    policy = _POLICIES.get(policy_id)
    mappings = profile.get("mappings") or {}
    mapping = mappings.get(canonical_instrument) if isinstance(mappings, dict) else None
    model_verified = (
        isinstance(mapping, dict) and _present(mapping.get("broker_symbol"))
        and mapping.get("instrument_verified") is True and mapping.get("feed_verified") is True
        and mapping.get("economics_verified") is True and _present(mapping.get("evidence_reference"))
    )
    symbol = mapping["broker_symbol"] if model_verified else f"{canonical_instrument}.cash"
    calendar = execution_calendar_status(profile, symbol, now or datetime.now(timezone.utc))
    blackout = blackout or {}
    if blackout.get("active_until"):
        calendar = {"status": "blackout", "blocked_until_utc": blackout["active_until"].isoformat()}
    elif (calendar["status"] == "unverified" and blackout.get("enabled") and policy
          and profile.get("stage") in {"challenge", "verification"}):
        calendar = {"status": "active", "source": "manual_blackouts"}
    calendar_code, calendar_message = {
        "unverified": ("trading_restrictions_unverified", f"No reviewed {symbol} trading windows are configured."),
        "waiting": ("trading_window_closed",
                    f"The next reviewed {symbol} trading window begins at {calendar.get('next_open_at_utc')}."),
        "expired": ("trading_calendar_expired", f"The reviewed {symbol} trading windows have expired."),
        "blackout": ("trading_blackout", f"Automated portfolio orders are paused until {calendar.get('blocked_until_utc')}."),
        "active": ("", ""),
    }[calendar["status"]]
    identity_matches = (
        type(profile.get("login")) is int and profile["login"] > 0
        and account.get("login") == profile["login"] and _present(profile.get("server"))
        and account.get("server") == profile["server"] and _present(profile.get("currency"))
        and account.get("currency") == profile["currency"]
        and profile.get("account_mode") in {"netting", "hedging"}
        and account.get("account_mode") == profile["account_mode"]
    )
    checks = [
        (identity_matches, "account_identity_unverified", "Verify the MT5 account identity and accounting mode."),
        (profile.get("execution_mode") == "live", "profile_live_disabled", "Live execution is disabled for this profile."),
        (policy is not None, "ftmo_terms_unverified", "Verify the FTMO program, account stage, and trading rules."),
        (_positive_amount(profile.get("original_capital")), "original_capital_unverified", "Verify the account's original capital."),
        (calendar["status"] == "active", calendar_code, calendar_message),
        (model_verified, "instrument_mapping_unverified", f"Verify the MT5 symbol, price feed, and contract specifications for {canonical_instrument}."),
        (runtime.get("broker_permissions_verified") is True, "broker_permissions_unverified", "Verify trading permissions for the MT5 account and terminal."),
        (runtime.get("execution_worker_ready") is True, "execution_worker_unavailable", "Automated portfolio execution is unavailable."),
        (runtime.get("reconciliation_current") is True, "broker_state_unreconciled", "Reconcile current positions, orders, and deals with MT5."),
        (runtime.get("risk_guard_ready") is True, "risk_guard_unavailable", "Automated account risk protection is unavailable."),
    ]
    blockers = [{"code": code, "message": message} for passed, code, message in checks if not passed]
    return {
        "status": "blocked" if blockers else "ready_for_arming",
        "ready_for_arming": not blockers,
        "blockers": blockers,
        "execution_calendar": calendar,
        "policy": policy.metadata(policy_id) if policy is not None else None,
        "provider_infrastructure_url": FTMO_INFRASTRUCTURE_URL,
    }
