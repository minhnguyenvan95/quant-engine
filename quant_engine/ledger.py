"""Exact cash allocation and deterministic virtual lot attribution."""

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN


ZERO = Decimal(0)
LOT_QUANTUM = Decimal("0.0000000001")


def decimal(value) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Expected a finite decimal")
    return result


def minor_units(value, digits: int = 2) -> int:
    return int(decimal(value).scaleb(digits).to_integral_value(rounding=ROUND_HALF_EVEN))


def funding_units(value, digits: int = 2) -> int:
    amount = decimal(value).scaleb(digits)
    if amount < 0 or amount != amount.to_integral_value():
        raise ValueError("Funding must be nonnegative and use the account currency precision")
    return int(amount)


@dataclass(frozen=True)
class Investment:
    funded: int
    realized: int = 0
    lots: Decimal = ZERO
    entry_price: Decimal = ZERO

    def unrealized(self, mark: Decimal, contract: Decimal, digits: int = 2) -> int:
        return minor_units(self.lots * (mark - self.entry_price) * contract, digits)

    def nav(self, mark: Decimal, contract: Decimal, digits: int = 2) -> int:
        return self.funded + self.realized + self.unrealized(mark, contract, digits)

    def fill(self, delta: Decimal, price: Decimal, contract: Decimal, digits: int = 2) -> "Investment":
        after = self.lots + delta
        offset = min(abs(delta), abs(self.lots)) if self.lots * delta < 0 else ZERO
        sign = 1 if self.lots > 0 else -1
        pnl = minor_units(offset * sign * (price - self.entry_price) * contract, digits)
        if after == 0:
            entry = ZERO
        elif self.lots * after <= 0:
            entry = price
        elif self.lots * delta >= 0:
            entry = (self.lots * self.entry_price + delta * price) / after
        else:
            entry = self.entry_price
        return replace(self, realized=self.realized + pnl, lots=after, entry_price=entry)


def effective_budgets(desired: dict[str, int], balance: int, reserve: int = 0) -> dict[str, int]:
    capacity = max(0, balance - 1 - reserve)
    total = sum(desired.values())
    if total <= capacity:
        return desired.copy()
    return {key: amount * capacity // total for key, amount in desired.items()}


def distribute_minor(total: int, weights: dict[str, Decimal]) -> dict[str, int]:
    denominator = sum(weights.values(), ZERO)
    if not denominator:
        return {}
    raw = {key: abs(total) * weight / denominator for key, weight in weights.items()}
    shares = {key: int(amount) for key, amount in raw.items()}
    leftover = abs(total) - sum(shares.values())
    for key in sorted(raw, key=lambda key: (-(raw[key] - shares[key]), key))[:leftover]:
        shares[key] += 1
    return {key: share if total >= 0 else -share for key, share in shares.items()}


def internal_cross(demands: dict[str, Decimal]) -> tuple[dict[str, Decimal], list[dict]]:
    remaining = demands.copy()
    buys = [key for key in sorted(remaining) if remaining[key] > 0]
    sells = [key for key in sorted(remaining) if remaining[key] < 0]
    transfers = []
    buy_index = sell_index = 0
    while buy_index < len(buys) and sell_index < len(sells):
        buyer, seller = buys[buy_index], sells[sell_index]
        quantity = min(remaining[buyer], -remaining[seller])
        remaining[buyer] -= quantity
        remaining[seller] += quantity
        transfers.append({"buyer": buyer, "seller": seller, "lots": quantity})
        buy_index += remaining[buyer] == 0
        sell_index += remaining[seller] == 0
    return remaining, transfers


def external_fill(demands: dict[str, Decimal], fill: Decimal) -> tuple[dict[str, Decimal], Decimal]:
    matching = {key: abs(amount) for key, amount in demands.items() if amount * fill > 0}
    quantity = min(abs(fill), sum(matching.values(), ZERO))
    units = int((quantity / LOT_QUANTUM).to_integral_value(rounding=ROUND_DOWN))
    shares = distribute_minor(units, matching)
    signed = {key: share * LOT_QUANTUM * (1 if fill > 0 else -1) for key, share in shares.items()}
    return signed, fill - sum(signed.values(), ZERO)
