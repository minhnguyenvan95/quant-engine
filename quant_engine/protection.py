"""Persistent account protection independent of signal decisions."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from zoneinfo import ZoneInfo
from uuid import uuid4

from .broker import Broker, BrokerUnavailable, Intent, Observation, Outcome
from .risk import RiskPolicy, RiskState, check_risk


UNRESOLVED = ("PREPARED", "UNKNOWN")


class Protection:
    def __init__(self, storage, account_id: str, broker: Broker, *, revision: int = 1,
                 policy: RiskPolicy = RiskPolicy(), observe_age: float = 5.0):
        self.storage = storage
        self.account_id = account_id
        self.broker = broker
        self.policy = policy
        self.revision = revision
        self.observe_age = observe_age

    def state(self) -> dict:
        with self.storage.connect() as connection:
            return self._state(connection)

    def _state(self, connection) -> dict:
        row = connection.execute(
            "SELECT state FROM protection_state WHERE account_id = ?", (self.account_id,),
        ).fetchone()
        return json.loads(row["state"]) if row else {"phase": "UNVERIFIED"}

    def _save(self, connection, now, state):
        old = self._state(connection)
        data = json.dumps(state, allow_nan=False)
        connection.execute(
            """INSERT INTO protection_state VALUES (?, ?, ?)
               ON CONFLICT (account_id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at""",
            (self.account_id, data, now.isoformat()),
        )
        if (old.get("phase"), old.get("reason")) != (state.get("phase"), state.get("reason")):
            connection.execute(
                "INSERT INTO protection_events (account_id, occurred_at, reason, detail) VALUES (?, ?, ?, ?)",
                (self.account_id, now.isoformat(), state.get("reason") or state["phase"], data),
            )

    def _pending(self) -> list[Intent]:
        with self.storage.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM broker_intents WHERE account_id = ? AND state IN ('PREPARED', 'UNKNOWN')
                   ORDER BY prepared_at, intent_id""", (self.account_id,),
            ).fetchall()
        return [
            Intent(row["intent_id"], row["account_id"], row["symbol"], row["action"],
                   row["ticket"], Decimal(row["volume"]), datetime.fromisoformat(row["prepared_at"]))
            for row in rows
        ]

    def _outcome(self, intent, result):
        if result.status not in {"DONE", "PARTIAL", "REJECTED", "UNKNOWN"}:
            result = Outcome("UNKNOWN", result.reference)
        with self.storage.connect(write=True) as connection:
            connection.execute(
                """UPDATE broker_intents SET state = ?, evidence = json_set(evidence, '$.broker_reference', ?)
                   WHERE intent_id = ? AND state IN ('PREPARED', 'UNKNOWN')""",
                (result.status, result.reference, intent.id),
            )

    def _valid(self, observation: Observation, now: datetime) -> bool:
        return (
            observation.account_id == self.account_id and observation.observed_at.tzinfo is not None
            and 0 <= (now - observation.observed_at).total_seconds() <= self.observe_age
        )

    def _snapshot(self, now):
        try:
            observation = self.broker.observe()
            if self._valid(observation, now):
                return observation
        except BrokerUnavailable:
            pass
        with self.storage.connect(write=True) as connection:
            old = self._state(connection)
            self._save(connection, now, {**old, "phase": "RECOVERY_REQUIRED", "snapshot_valid": False})
        return None

    def run_once(self, now: datetime, *, program_floor: Decimal | None = None) -> dict:
        if now.tzinfo is None:
            raise ValueError("Protection clock must be timezone-aware")
        snapshot = self._snapshot(now)
        if snapshot is None:
            return self.state()
        for intent in self._pending():
            try:
                self._outcome(intent, self.broker.reconcile(intent))
            except BrokerUnavailable:
                continue
        unresolved = self._pending()
        if unresolved:
            snapshot = self._snapshot(now)
            if snapshot is None:
                return self.state()
        date = now.astimezone(ZoneInfo(self.policy.day_timezone)).date().isoformat()
        positions = [entry for entry in snapshot.positions if entry.managed]
        orders = [entry for entry in snapshot.working if entry.managed]
        observed = {
            "snapshot_valid": True, "positions_remaining": len(positions),
            "orders_remaining": len(orders), "external_positions": len(snapshot.positions) - len(positions),
            "unresolved": len(unresolved), "policy_revision": self.revision,
            "equity": str(snapshot.equity), "day_balance": str(snapshot.day_balance),
        }
        with self.storage.connect(write=True) as connection:
            old = self._state(connection)
            prior = RiskState(**old["risk"]) if "risk" in old else RiskState(
                date, float(snapshot.day_balance), float(max(snapshot.day_balance, snapshot.equity)), False, False,
            )
            if not snapshot.baseline_verified and not (prior.daily_locked or prior.drawdown_locked):
                state = {**old, **observed, "phase": "RECOVERY_REQUIRED", "reason": "baseline_unverified"}
                self._save(connection, now, state)
                return state
            if (orders or positions or unresolved) and prior.phase == "PAUSED_UNTIL_RESET":
                prior = replace(prior, phase="FLATTENING")
            risk = check_risk(
                self.policy, prior, date, float(snapshot.day_balance), float(snapshot.equity),
                cash_flows=float(snapshot.external_flows),
                program_floor=float(program_floor) if program_floor is not None else None,
            )
            locked = risk.daily_locked or risk.drawdown_locked or old.get("kill_switch", False)
            if locked:
                phase = "FLATTENING" if orders or positions or unresolved else "PAUSED_UNTIL_RESET"
            else:
                phase = "RECOVERY_REQUIRED" if unresolved else "ACTIVE"
            if not snapshot.baseline_verified and not locked:
                phase = "RECOVERY_REQUIRED"
            risk = replace(risk, phase=phase)
            state = {
                **observed, "phase": phase, "reason": "kill_switch" if old.get("kill_switch") else risk.reason,
                "risk": asdict(risk), "kill_switch": old.get("kill_switch", False),
            }
            self._save(connection, now, state)
        if phase != "FLATTENING":
            return state
        blocked = {intent.symbol for intent in unresolved}
        safe_orders = [entry for entry in orders if entry.symbol not in blocked]
        safe_positions = [entry for entry in positions if entry.symbol not in blocked]
        if safe_orders:
            target = min(safe_orders, key=lambda value: (value.symbol, value.ticket))
            self._dispatch(now, "cancel", target.symbol, target.ticket, Decimal(0), state)
        elif safe_positions:
            target = min(safe_positions, key=lambda value: (value.symbol, value.ticket))
            self._dispatch(now, "close", target.symbol, target.ticket, abs(target.lots), state)
        return self.state()

    def _dispatch(self, now, action, symbol, ticket, volume, state):
        intent = Intent(uuid4().hex, self.account_id, symbol, action, ticket, volume, now)
        with self.storage.connect(write=True) as connection:
            if self._state(connection).get("phase") != "FLATTENING":
                return
            previous = connection.execute(
                """SELECT state, prepared_at FROM broker_intents WHERE account_id = ? AND symbol = ?
                   ORDER BY prepared_at DESC, rowid DESC LIMIT 1""", (self.account_id, symbol),
            ).fetchone()
            if previous and (previous["state"] in UNRESOLVED or (
                previous["state"] == "REJECTED" and now - datetime.fromisoformat(previous["prepared_at"]) < timedelta(seconds=2)
            )):
                return
            connection.execute(
                """INSERT INTO broker_intents VALUES (?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?, ?)""",
                (intent.id, self.account_id, symbol, action, ticket, str(volume), now.isoformat(),
                 self.revision, json.dumps({"risk": state, "actual_volume": str(volume), "desired_volume": "0"})),
            )
        try:
            result = self.broker.submit(intent)
        except BrokerUnavailable:
            result = Outcome("UNKNOWN")
        self._outcome(intent, result)
