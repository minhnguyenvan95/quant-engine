"""Reserve capital for connected MT5 profiles in their JSON configuration."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, localcontext
import re
from uuid import uuid4

from .engine import RevisionConflict
from .ledger import decimal, effective_budgets
from .mt5_adapter import MT5Unavailable


MAX_BALANCE_AGE = timedelta(seconds=15)
_SHA256 = re.compile(r"[a-f0-9]{64}")


def live_capital(nav, principal, balance):
    """Fund each surviving principal before unused reservations or compounding."""
    claims = {key: min(nav[key], amount) for key, amount in principal.items()}
    effective = effective_budgets(claims, balance)
    committed = sum(effective.values())
    if effective != claims:
        return effective, committed
    unused = {key: amount - claims[key] for key, amount in principal.items()}
    committed += sum(effective_budgets(unused, balance - committed).values())
    growth = effective_budgets({key: max(0, nav[key] - amount) for key, amount in principal.items()}, balance - committed)
    return {key: amount + growth[key] for key, amount in effective.items()}, committed + sum(growth.values())


def _budget_minor(value, digits: int) -> int:
    if type(value) not in (str, int, float, Decimal) or len(str(value)) > 64:
        raise ValueError("A portfolio budget must be a finite decimal amount")
    try:
        with localcontext() as context:
            context.prec = 72
            major = decimal(value)
            if major < 0 or (major and major.adjusted() < -digits):
                raise ValueError("A portfolio budget must use the account currency precision")
            # The API also exposes this integer to web clients.
            if major > Decimal(2**53 - 1).scaleb(-digits):
                raise ValueError("Portfolio budget exceeds supported currency units")
            amount = major.scaleb(digits)
            if amount != amount.to_integral_value():
                raise ValueError("A portfolio budget must use the account currency precision")
            return int(amount)
    except DecimalException as exc:
        raise ValueError("Invalid portfolio budget") from exc


def _balance_amount(profile: dict, account: dict) -> Decimal:
    if type(account.get("login")) is not int or (
        account.get("login"), account.get("server"), account.get("currency")
    ) != (profile["login"], profile["server"], profile["currency"]):
        raise MT5Unavailable("The account balance belongs to another MT5 profile")
    if "currency_digits" in account and account["currency_digits"] != profile["currency_digits"]:
        raise MT5Unavailable("The observed currency precision differs from the MT5 profile")

    try:
        observed_at = datetime.fromisoformat(account["observed_at"])
        if observed_at.utcoffset() is None:
            raise ValueError("The observation timestamp must include a time zone")
        balance = decimal(account["balance"]).scaleb(profile["currency_digits"])
    except (KeyError, TypeError, ValueError, DecimalException) as exc:
        raise MT5Unavailable("The observed MT5 balance or timestamp is invalid") from exc
    if not timedelta(0) <= datetime.now(timezone.utc) - observed_at <= MAX_BALANCE_AGE:
        raise MT5Unavailable("A fresh MT5 balance is required")
    return balance


def _stored_budget_minor(allocation: dict, currency: str, digits: int) -> int:
    amount = _budget_minor(allocation["initial_budget"], digits)
    if allocation.get("currency", currency) != currency or (
        "budget_minor" in allocation
        and (type(allocation["budget_minor"]) is not int or allocation["budget_minor"] != amount)
    ):
        raise ValueError("The saved allocation does not match the profile currency or budget")
    return amount


def update_connected_allocation(configuration, registry, profile_id: str, body: dict, *, account: dict) -> dict:
    """Update one reservation against a fresh account snapshot from the bound terminal."""
    profile = configuration.profile(profile_id)
    revision = body.get("revision")
    if type(revision) is not int or revision != profile["revision"]:
        raise RevisionConflict("Profile configuration has changed")

    sha256 = body.get("sha256")
    enabled = body.get("enabled")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256) or type(enabled) is not bool:
        raise ValueError("A valid portfolio revision and enabled flag are required")
    # A capital reservation records the requested allocation state. Strategy
    # approval and live execution are evaluated independently of this record.
    artifact = registry.get(sha256)

    digits = profile["currency_digits"]
    currency = profile["currency"]
    amount = _budget_minor(body.get("initial_budget"), digits)
    if enabled and amount == 0:
        raise ValueError("An enabled allocation requires a positive budget")
    observed_balance = _balance_amount(profile, account)

    allocations = list(profile["allocations"])
    existing = None
    reserved_by_others = 0
    for index, allocation in enumerate(allocations):
        stored_amount = _stored_budget_minor(allocation, currency, digits)
        if allocation["sha256"] == sha256:
            if existing is not None:
                raise ValueError("Duplicate portfolio allocations in the profile")
            existing = (index, allocation, stored_amount)
        else:
            reserved_by_others += stored_amount

    prior = existing[1] if existing else {}
    # A balance drop may place a profile above capacity. Turning an existing
    # assignment OFF at the same budget must remain possible in that state.
    stopping = existing is not None and prior["enabled"] and not enabled and amount == existing[2]
    if reserved_by_others + amount >= observed_balance and not stopping:
        raise ValueError("Total reserved budgets must be below the latest MT5 balance")

    allocation = {
        **prior,
        "allocation_id": prior.get("allocation_id") or uuid4().hex,
        "sha256": sha256,
        "portfolio_id": artifact["portfolio_id"],
        "enabled": enabled,
        "initial_budget": format(Decimal(amount).scaleb(-digits), f".{digits}f"),
        "budget_minor": amount,
        "currency": currency,
        "compounding_policy": prior.get("compounding_policy", "mark_to_market"),
    }
    if existing is None:
        allocations.append(allocation)
    else:
        allocations[existing[0]] = allocation
    return configuration.write_profile(
        {**profile, "allocations": allocations}, profile_id=profile_id, expected_revision=revision,
    )
