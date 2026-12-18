"""Position sizing and fills for the simulated execution engine."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from math import isfinite


@dataclass(frozen=True)
class Instrument:
    contract_size: float = 1.0
    volume_min: float = 0.01
    volume_step: float = 0.01
    volume_max: float = 100.0
    volume_limit: float = 0.0

    def __post_init__(self):
        if (
            not all(isfinite(value) and value > 0 for value in (
                self.contract_size, self.volume_min, self.volume_step, self.volume_max,
            ))
            or self.volume_step > self.volume_min or self.volume_min > self.volume_max
            or Decimal(str(self.volume_min)) % Decimal(str(self.volume_step))
            or not isfinite(self.volume_limit) or self.volume_limit < 0
        ):
            raise ValueError("Invalid instrument sizing")

    def lots_for_notional(self, notional: float, mark: float) -> float:
        lots = self.target_lots(notional, mark)
        step = Decimal(str(self.volume_step))
        maximum = Decimal(str(self.volume_max)) // step * step
        return float(min(maximum, max(-maximum, lots)))

    def target_lots(self, notional, mark) -> Decimal:
        """Size total exposure, before applying the broker's per-order volume maximum."""
        if not isfinite(notional) or not isfinite(mark) or mark <= 0:
            raise ValueError("Invalid notional or mark")
        lots = Decimal(str(notional)) / (Decimal(str(mark)) * Decimal(str(self.contract_size)))
        return self.executable_target(lots)

    def executable_target(self, signed_lots: Decimal) -> Decimal:
        step = Decimal(str(self.volume_step))
        lots = abs(signed_lots)
        if self.volume_limit:
            lots = min(lots, Decimal(str(self.volume_limit)))
        lots = (lots / step).to_integral_value(rounding=ROUND_DOWN) * step
        if lots < Decimal(str(self.volume_min)):
            return Decimal(0)
        return lots if signed_lots >= 0 else -lots


@dataclass(frozen=True)
class Position:
    lots: float = 0.0
    entry_price: float = 0.0

    def floating(self, mark: float, instrument: Instrument) -> float:
        return self.lots * instrument.contract_size * (mark - self.entry_price)


@dataclass(frozen=True)
class Fill:
    lots: float
    price: float
    realized: float
    cost: float
    position: Position


def planned_legs(position: Position, target: float, instrument: Instrument) -> tuple[float, ...]:
    held = Decimal(str(position.lots))
    desired = Decimal(str(target))
    minimum = Decimal(str(instrument.volume_min))
    if held * desired < 0:
        return float(-held), float(desired)
    delta = desired - held
    if abs(delta) < minimum:
        return ()
    return (float(delta),)


def simulate_fill(
    position: Position, lots: float, mark: float, spread: float, slippage: float,
    commission_bps: float, instrument: Instrument,
) -> Fill:
    fill_price = mark + (spread / 2 + slippage) * (1 if lots > 0 else -1)
    if fill_price <= 0 or not isfinite(fill_price):
        raise ValueError("Invalid simulated fill price")
    ending = float(Decimal(str(position.lots)) + Decimal(str(lots)))
    cost = abs(lots) * instrument.contract_size * fill_price * commission_bps / 10_000
    if position.lots * lots < 0:
        closed = min(abs(lots), abs(position.lots))
        sign = 1 if position.lots > 0 else -1
        realized = sign * closed * instrument.contract_size * (fill_price - position.entry_price)
        entry = position.entry_price if ending else 0.0
    else:
        realized = 0.0
        entry = fill_price
        if position.lots:
            entry = position.entry_price + (fill_price - position.entry_price) * abs(lots / ending)
    return Fill(lots, fill_price, realized, cost, Position(ending, entry))
