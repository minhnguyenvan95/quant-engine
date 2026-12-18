"""Broker observations, mutation intent and deterministic offline broker."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Protocol


class BrokerUnavailable(RuntimeError):
    """A complete observation could not be obtained."""


@dataclass(frozen=True)
class Holding:
    ticket: str
    symbol: str
    lots: Decimal
    managed: bool


@dataclass(frozen=True)
class WorkingOrder:
    ticket: str
    symbol: str
    managed: bool


@dataclass(frozen=True)
class Observation:
    account_id: str
    observed_at: datetime
    balance: Decimal
    equity: Decimal
    day_balance: Decimal
    external_flows: Decimal
    positions: tuple[Holding, ...] = ()
    working: tuple[WorkingOrder, ...] = ()
    baseline_verified: bool = True


@dataclass(frozen=True)
class Intent:
    id: str
    account_id: str
    symbol: str
    action: str
    ticket: str
    volume: Decimal
    prepared_at: datetime


@dataclass(frozen=True)
class Outcome:
    status: str
    reference: str = ""


class Broker(Protocol):
    def observe(self) -> Observation: ...
    def submit(self, intent: Intent) -> Outcome: ...
    def reconcile(self, intent: Intent) -> Outcome: ...


class FakeBroker:
    """Scripted close outcomes for offline restart and fault verification."""

    def __init__(self, observation: Observation):
        self.observation = observation
        self.outcomes: dict[str, Outcome] = {}
        self.submissions: list[Intent] = []
        self.faults: list[str] = []
        self.observation_unavailable = False
        self.history_unavailable = False

    def observe(self) -> Observation:
        if self.observation_unavailable:
            raise BrokerUnavailable("Snapshot unavailable")
        return self.observation

    def submit(self, intent: Intent) -> Outcome:
        if intent.id in self.outcomes:
            raise AssertionError("Intent was sent twice")
        self.submissions.append(intent)
        fault = self.faults.pop(0) if self.faults else "done"
        if fault == "closed_market":
            outcome = Outcome("REJECTED", "market_closed")
        elif fault == "no_evidence":
            return Outcome("UNKNOWN")
        elif intent.action == "cancel":
            order = next((entry for entry in self.observation.working if entry.ticket == intent.ticket), None)
            if not order or not order.managed:
                raise AssertionError("Attempted to cancel an unowned order")
            self.observation = replace(self.observation, working=tuple(
                entry for entry in self.observation.working if entry.ticket != intent.ticket
            ))
            outcome = Outcome("DONE", intent.ticket)
        else:
            position = next((entry for entry in self.observation.positions if entry.ticket == intent.ticket), None)
            if not position or not position.managed or not 0 < intent.volume <= abs(position.lots):
                raise AssertionError("Attempted to close an unowned position or an invalid quantity")
            closed = intent.volume / 2 if fault == "partial" else intent.volume
            remaining = position.lots - (closed if position.lots > 0 else -closed)
            self.observation = replace(self.observation, positions=tuple(
                replace(entry, lots=remaining) if entry.ticket == intent.ticket else entry
                for entry in self.observation.positions if entry.ticket != intent.ticket or remaining
            ))
            outcome = Outcome("PARTIAL" if remaining else "DONE", intent.ticket)
        self.outcomes[intent.id] = outcome
        if fault == "crash_after_send":
            raise SystemExit("Interruption after broker mutation")
        return Outcome("UNKNOWN") if fault == "lost_ack" else outcome

    def reconcile(self, intent: Intent) -> Outcome:
        if self.history_unavailable:
            raise BrokerUnavailable("Broker history unavailable")
        return self.outcomes.get(intent.id, Outcome("UNKNOWN"))
