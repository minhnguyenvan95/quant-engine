"""Account-level limits for simulation."""

from dataclasses import dataclass
from math import isfinite
from zoneinfo import ZoneInfo

from .ledger import decimal, minor_units


@dataclass(frozen=True)
class RiskPolicy:
    daily_loss_pct: float = 4.5
    max_drawdown_pct: float = 25.0
    max_exposure: float = 1.0
    initial_margin: float = 0.20
    margin_budget: float = 0.20
    day_timezone: str = "Europe/Prague"

    def __post_init__(self):
        if (
            not 0 < self.daily_loss_pct < 100 or not 0 < self.max_drawdown_pct < 100
            or not isfinite(self.max_exposure) or self.max_exposure <= 0
            or not 0 < self.initial_margin <= 1 or not 0 < self.margin_budget <= 1
        ):
            raise ValueError("Invalid simulation risk policy")
        ZoneInfo(self.day_timezone)

    @property
    def exposure_cap(self) -> float:
        return min(self.max_exposure, self.margin_budget / self.initial_margin)


@dataclass(frozen=True)
class RiskState:
    session: str
    day_balance: float
    peak_equity: float
    daily_locked: bool
    drawdown_locked: bool
    phase: str = "ACTIVE"
    reason: str | None = None


def check_risk(
    policy: RiskPolicy, previous: RiskState, session: str, balance: float, equity: float,
    *, cash_flows: float = 0.0, program_floor: float | None = None,
) -> RiskState:
    same_day = session == previous.session
    day_balance = previous.day_balance if same_day else balance
    peak = max(previous.peak_equity, equity)
    locked = (
        (previous.daily_locked and (same_day or previous.phase != "PAUSED_UNTIL_RESET"))
        or decimal(minor_units(day_balance) - minor_units(equity) + minor_units(cash_flows))
        >= decimal(minor_units(day_balance)) * decimal(policy.daily_loss_pct) / 100
        or (program_floor is not None and minor_units(equity) <= minor_units(program_floor))
    )
    drawdown = previous.drawdown_locked or equity <= peak * (1 - policy.max_drawdown_pct / 100)
    phase = "ACTIVE"
    reason = None
    if locked or drawdown:
        phase = previous.phase if previous.phase != "ACTIVE" and (same_day or previous.phase != "PAUSED_UNTIL_RESET") else "FLATTENING"
        reason = ("drawdown_limit" if drawdown else
                  "program_floor" if program_floor is not None and equity <= program_floor else
                  previous.reason if same_day and previous.daily_locked else "daily_loss")
    return RiskState(
        session, day_balance, peak, locked, drawdown, phase, reason,
    )


def allowed_notional(target: float, held: float, equity: float, risk: RiskState, policy: RiskPolicy) -> float:
    if risk.drawdown_locked or risk.daily_locked:
        return 0.0
    cap = max(0.0, equity) * policy.exposure_cap
    return min(cap, max(-cap, target))
