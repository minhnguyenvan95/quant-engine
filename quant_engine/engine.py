"""Atomic simulated execution on successive M1 opens."""

from dataclasses import asdict, replace
import json
from math import isfinite
from uuid import uuid4

import pandas as pd

import trading_portfolio as alpha

from .artifacts import BUNDLED_SHA256
from .execution import Instrument, Position, planned_legs, simulate_fill
from .ledger import (
    Investment, LOT_QUANTUM, ZERO, decimal, distribute_minor, effective_budgets,
    external_fill, funding_units, internal_cross, minor_units,
)
from .market import utc_minute, validate_m1
from .portfolio_performance import performance, record_equity, record_signals
from .risk import RiskPolicy, RiskState, allowed_notional, check_risk
from .signal_adapter import calculate_signal, history_fingerprint


class RevisionConflict(ValueError):
    pass


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _account(connection, account_id: str):
    row = connection.execute(
        "SELECT * FROM simulation_accounts WHERE id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise KeyError("Unknown simulation account")
    return row


class SimulationEngine:
    def __init__(self, registry):
        self.registry = registry
        self.storage = registry.storage

    def create_account(
        self, name: str, initial_equity: float, symbol: str = "US100.cash",
        *, instrument: Instrument = Instrument(), risk_policy: RiskPolicy = RiskPolicy(),
    ) -> str:
        if not name.strip() or len(name) > 80 or not symbol.strip() or len(symbol) > 40:
            raise ValueError("Invalid account name or symbol")
        if not isfinite(initial_equity) or not 0 < initial_equity <= 1e12:
            raise ValueError("Invalid initial equity")
        account_id = uuid4().hex
        runtime = {
            "balance": initial_equity, "equity": initial_equity, "open_utc": None,
            "position": asdict(Position()), "mark": None,
            "risk": asdict(RiskState("", initial_equity, initial_equity, False, False)),
        }
        with self.storage.connect(write=True) as connection:
            connection.execute(
                """INSERT INTO simulation_accounts
                   (id, name, symbol, initial_equity, instrument, risk_policy, runtime) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (account_id, name.strip(), symbol.strip(), initial_equity, encode(asdict(instrument)),
                 encode(asdict(risk_policy)), encode(runtime)),
            )
        return account_id

    def set_allocation(self, account_id: str, sha256: str, seed_budget: float, enabled: bool,
                       *, revision: int | None = None) -> None:
        if type(enabled) is not bool:
            raise ValueError("Invalid allocation")
        amount = funding_units(seed_budget)
        if enabled and (seed_budget <= 0 or sha256 != BUNDLED_SHA256):
            raise ValueError("Execution requires a positive budget and the bundled strategy")
        with self.storage.connect(write=True) as connection:
            if not connection.execute(
                "SELECT 1 FROM portfolios WHERE sha256 = ? AND deleted_at IS NULL", (sha256,),
            ).fetchone():
                raise KeyError("Unknown portfolio revision")
            account = _account(connection, account_id)
            self._check_revision(account, revision)
            previous = json.loads(account["runtime"])
            rows, investments = self._investments(connection, account, previous)
            current = next((row for row in rows if row["sha256"] == sha256), None)
            current_funded = current["funded_minor"] if current else 0
            change = amount - current_funded
            if current and current["archived"] and investments[current["allocation_id"]].lots:
                raise ValueError("Advance the simulation to close the previous position before reallocating capital")
            if change < 0 and not current["archived"] and (enabled or investments[current["allocation_id"]].lots):
                raise ValueError("Release capital only after disabling and reconciling the allocation")
            instrument = Instrument(**json.loads(account["instrument"]))
            mark = decimal(previous["mark"] or 1)
            contract = decimal(instrument.contract_size)
            reserved_by_allocation = {
                row["allocation_id"]: max(0, investments[row["allocation_id"]].nav(mark, contract))
                for row in rows if not row["archived"] or investments[row["allocation_id"]].lots
            }
            reserved = sum(reserved_by_allocation.values())
            current_nav = investments[current["allocation_id"]].nav(mark, contract) if current else 0
            updated = reserved - (reserved_by_allocation.get(current["allocation_id"], 0) if current else 0)
            updated += max(0, current_nav + change)
            if updated > reserved and updated >= minor_units(previous["balance"]):
                raise ValueError("Reserved budgets must be less than the latest account balance")
            connection.execute(
                """INSERT INTO allocations (account_id, sha256, seed_budget, enabled) VALUES (?, ?, ?, ?)
                   ON CONFLICT (account_id, sha256) DO UPDATE SET
                   seed_budget=excluded.seed_budget, enabled=excluded.enabled, archived=0""",
                (account_id, sha256, seed_budget, enabled),
            )
            if current is None:
                self._insert_investment(connection, account_id, sha256, amount)
            elif change:
                allocation_id = current["allocation_id"]
                connection.execute(
                    "UPDATE investment_accounts SET funded_minor = ? WHERE allocation_id = ?",
                    (amount, allocation_id),
                )
                connection.execute(
                    "INSERT INTO investment_events (event_id, allocation_id, event_type, amount_minor, evidence)"
                    " VALUES (?, ?, 'funding', ?, ?)",
                    (uuid4().hex, allocation_id, change, encode({"previous": current_funded, "updated": amount})),
                )
            connection.execute("UPDATE simulation_accounts SET revision = revision + 1 WHERE id = ?", (account_id,))

    @staticmethod
    def _insert_investment(connection, account_id, sha256, amount):
        allocation_id = uuid4().hex
        connection.execute(
            """INSERT INTO investment_accounts
               (allocation_id, account_id, sha256, initial_minor, funded_minor) VALUES (?, ?, ?, ?, ?)""",
            (allocation_id, account_id, sha256, amount, amount),
        )
        connection.execute(
            "INSERT INTO investment_events (event_id, allocation_id, event_type, amount_minor, evidence)"
            " VALUES (?, ?, 'initial', ?, '{}')",
            (allocation_id + "-initial", allocation_id, amount),
        )
        return allocation_id

    @classmethod
    def _investments(cls, connection, account, previous):
        account_id = account["id"]
        legacy = connection.execute(
            """SELECT a.* FROM allocations a LEFT JOIN investment_accounts i
               ON i.account_id = a.account_id AND i.sha256 = a.sha256
               WHERE a.account_id = ? AND i.allocation_id IS NULL""",
            (account_id,),
        ).fetchall()
        for old in legacy:
            allocation_id = cls._insert_investment(
                connection, account_id, old["sha256"], funding_units(old["seed_budget"]),
            )
            if old["sha256"] == BUNDLED_SHA256 and previous["open_utc"]:
                position = previous["position"]
                realized = minor_units(previous["balance"]) - minor_units(account["initial_equity"])
                migrated = Investment(funding_units(old["seed_budget"]), realized,
                                      decimal(position["lots"]), decimal(position["entry_price"]))
                cls._save_investment(connection, allocation_id, migrated)
                connection.execute(
                    "INSERT INTO investment_events (event_id, allocation_id, event_type, amount_minor, evidence)"
                    " VALUES (?, ?, 'pnl', ?, ?)",
                    (allocation_id + "-legacy", allocation_id, realized, encode({"legacy_runtime": previous["open_utc"]})),
                )
        rows = connection.execute(
            """SELECT i.*, a.enabled, a.archived FROM investment_accounts i JOIN allocations a
               ON i.account_id = a.account_id AND i.sha256 = a.sha256
               WHERE i.account_id = ? ORDER BY i.allocation_id""", (account_id,),
        ).fetchall()
        return rows, {
            row["allocation_id"]: Investment(row["funded_minor"], row["realized_minor"],
                                            decimal(row["virtual_lots"]), decimal(row["entry_price"]))
            for row in rows
        }

    @staticmethod
    def _save_investment(connection, allocation_id, investment):
        connection.execute(
            """UPDATE investment_accounts SET realized_minor = ?, virtual_lots = ?, entry_price = ?
               WHERE allocation_id = ?""",
            (investment.realized, str(investment.lots), str(investment.entry_price), allocation_id),
        )

    @staticmethod
    def _check_revision(account, revision):
        if revision is not None and (type(revision) is not int or account["revision"] != revision):
            raise RevisionConflict("Account configuration has changed")

    def set_risk_policy(self, account_id: str, policy: RiskPolicy, *, revision: int | None = None) -> None:
        with self.storage.connect(write=True) as connection:
            self._check_revision(_account(connection, account_id), revision)
            connection.execute(
                "UPDATE simulation_accounts SET risk_policy = ?, revision = revision + 1 WHERE id = ?",
                (encode(asdict(policy)), account_id),
            )

    def accounts(self) -> list[dict]:
        with self.storage.connect() as connection:
            accounts = {row["id"]: {**dict(row), "allocations": []} for row in connection.execute(
                "SELECT id, name, symbol, initial_equity, revision FROM simulation_accounts ORDER BY rowid"
            )}
            for row in connection.execute(
                """SELECT a.account_id, a.sha256, a.seed_budget, a.enabled, i.allocation_id, i.funded_minor,
                          i.realized_minor, i.virtual_lots, i.entry_price, s.runtime, s.instrument FROM allocations a
                   JOIN portfolios p ON p.sha256 = a.sha256
                   JOIN simulation_accounts s ON s.id=a.account_id
                   LEFT JOIN investment_accounts i ON i.account_id=a.account_id AND i.sha256=a.sha256
                   WHERE a.archived = 0 AND p.deleted_at IS NULL ORDER BY a.rowid"""
            ):
                stats = self._portfolio_stats(connection, row)
                accounts[row["account_id"]]["allocations"].append({
                    "sha256": row["sha256"], "seed_budget": row["seed_budget"], "enabled": bool(row["enabled"]),
                    "performance": stats,
                })
        return list(accounts.values())

    @staticmethod
    def _portfolio_stats(db, row, *, history=False):
        account_id, allocation_id = row["account_id"], row["allocation_id"]
        result = performance(db, account_id, allocation_id, "", history=history)
        runtime = json.loads(row["runtime"])
        investment = Investment(
            row["funded_minor"] if row["funded_minor"] is not None else funding_units(row["seed_budget"]),
            row["realized_minor"] or 0, decimal(row["virtual_lots"] or 0), decimal(row["entry_price"] or 0),
        )
        mark = decimal(runtime["mark"] or 1)
        contract = decimal(json.loads(row["instrument"])["contract_size"])
        nav = investment.nav(mark, contract)
        result.update(net_profit=(nav - investment.funded) / 100, equity=nav / 100, profit_at=runtime["open_utc"])
        signal = next((item for item in runtime.get("contributions", []) if item["sha256"] == row["sha256"]), None)
        if signal and result["signal_at"] is None:
            result.update(net_target=signal["net_target"], signal_at=runtime["open_utc"])
        if history:
            cutoff = db.execute("SELECT min(open_utc) FROM portfolio_samples WHERE account_id=? AND allocation_id=?"
                                " AND binding='' AND net_target IS NOT NULL", (account_id, allocation_id)).fetchone()[0]
            older = db.execute(
                """SELECT s.open_utc, json_extract(s.snapshot, '$.mark') AS price,
                          json_extract(c.value, '$.net_target') AS net_target
                   FROM simulation_opens s, json_each(s.snapshot, '$.contributions') c
                   WHERE s.account_id=? AND (? IS NULL OR s.open_utc < ?) AND json_extract(c.value, '$.sha256')=?
                   ORDER BY s.open_utc DESC LIMIT 1000""", (account_id, cutoff, cutoff, row["sha256"]),
            ).fetchall()
            result["signals"] = [dict(point) for point in reversed(older)] + result["signals"]
            if result["signals"] and result["signal_at"] is None:
                last = result["signals"][-1]
                result.update(net_target=last["net_target"], signal_at=last["open_utc"])
        return result

    def portfolio_performance(self, sha256):
        with self.storage.connect() as db:
            rows = db.execute(
                """SELECT a.account_id, a.sha256, a.seed_budget, a.enabled, i.allocation_id, i.funded_minor,
                          i.realized_minor, i.virtual_lots, i.entry_price, s.name, s.symbol, s.runtime, s.instrument
                   FROM allocations a JOIN simulation_accounts s ON s.id=a.account_id
                   LEFT JOIN investment_accounts i ON i.account_id=a.account_id AND i.sha256=a.sha256
                   WHERE a.sha256=? AND a.archived=0 ORDER BY s.rowid""", (sha256,),
            )
            return [{"id": row["account_id"], "name": row["name"], "symbol": row["symbol"], "currency": "USD",
                     "enabled": bool(row["enabled"]), **self._portfolio_stats(db, row, history=True)} for row in rows]

    def dashboard(self, account_id: str) -> dict:
        with self.storage.connect() as connection:
            account = dict(_account(connection, account_id))
            allocations = connection.execute(
                """SELECT a.sha256, p.portfolio_id, a.enabled, a.seed_budget, i.allocation_id, i.initial_minor,
                          i.funded_minor, i.realized_minor, i.virtual_lots, i.entry_price FROM allocations a
                   JOIN portfolios p ON p.sha256 = a.sha256 LEFT JOIN investment_accounts i
                   ON i.account_id = a.account_id AND i.sha256 = a.sha256
                   WHERE a.account_id = ? AND a.archived = 0 AND p.deleted_at IS NULL ORDER BY p.portfolio_id""",
                (account_id,),
            ).fetchall()
            opens = connection.execute(
                """SELECT snapshot FROM simulation_opens
                   WHERE account_id = ? ORDER BY open_utc DESC LIMIT 500""", (account_id,),
            ).fetchall()
            fills = connection.execute(
                """SELECT open_utc, leg, fill FROM simulation_fills
                   WHERE account_id = ? ORDER BY open_utc DESC, leg DESC LIMIT 500""", (account_id,),
            ).fetchall()
            members = {row["allocation_id"]: dict(row) for row in connection.execute(
                """SELECT i.allocation_id, p.sha256, p.portfolio_id FROM investment_accounts i
                   JOIN portfolios p ON p.sha256=i.sha256 WHERE i.account_id=?""", (account_id,),
            )}
            stats = {row["sha256"]: self._portfolio_stats(connection, {**dict(row), "account_id": account_id,
                     "runtime": account["runtime"], "instrument": account["instrument"]}) for row in allocations}
        account["runtime"] = json.loads(account["runtime"])
        account["instrument"] = json.loads(account["instrument"])
        account["risk_policy"] = json.loads(account["risk_policy"])
        account["allocations"] = [dict(row) for row in allocations]
        mark = decimal(account["runtime"]["mark"] or 1)
        contract = decimal(account["instrument"]["contract_size"])
        desired = {}
        for row in account["allocations"]:
            investment = Investment(
                row["funded_minor"] if row["funded_minor"] is not None else funding_units(row["seed_budget"]),
                row["realized_minor"] or 0, decimal(row["virtual_lots"] or 0), decimal(row["entry_price"] or 0),
            )
            row["nav_minor"] = investment.nav(mark, contract)
            row["unrealized_minor"] = investment.unrealized(mark, contract)
            desired[row["sha256"]] = max(0, row["nav_minor"])
        budgets = effective_budgets(desired, minor_units(account["runtime"]["balance"]))
        for row in account["allocations"]:
            row["effective_minor"] = budgets[row["sha256"]]
            row["deferred_minor"] = desired[row["sha256"]] - row["effective_minor"]
            row["performance"] = stats[row["sha256"]]
        account["history"] = [json.loads(row["snapshot"]) for row in reversed(opens)]
        account["fills"] = [{"open_utc": row["open_utc"], "leg": row["leg"], **json.loads(row["fill"])}
                            for row in fills]
        for fill in account["fills"]:
            fill["portfolio_allocations"] = [
                {"allocation_id": key, **members.get(key, {}), "lots": float(lots)}
                for key, lots in fill.get("allocation_lots", {}).items() if decimal(lots)
            ]
        return account

    def process_open(self, account_id: str, completed_m1: pd.DataFrame, as_of_open, mark: float) -> dict:
        stamp = utc_minute(as_of_open)
        open_utc = stamp.isoformat()
        if not isfinite(mark) or mark <= 0:
            raise ValueError("Execution mark must be positive and finite")
        bars = validate_m1(completed_m1)
        if len(bars) < 2 or bars.index[-1] + pd.Timedelta(minutes=1) != stamp:
            raise ValueError("The most recent completed M1 bar is required")
        with self.storage.connect(write=True) as connection:
            account = _account(connection, account_id)
            existing = connection.execute(
                "SELECT snapshot FROM simulation_opens WHERE account_id = ? AND open_utc = ?",
                (account_id, open_utc),
            ).fetchone()
            if existing:
                return json.loads(existing["snapshot"])
            previous = json.loads(account["runtime"])
            if previous["open_utc"] and open_utc < previous["open_utc"]:
                raise ValueError("Cannot process an earlier simulation open")
            allocations, investments = self._investments(connection, account, previous)
            portfolio_ids = {
                row["sha256"]: row["portfolio_id"] for row in connection.execute(
                    "SELECT sha256, portfolio_id FROM portfolios"
                )
            }
            before = investments.copy()
            sequence = int(previous.get("sequence", 0)) + 1
            result, fills = self._evaluate(
                account, previous, allocations, investments, bars, stamp, mark, sequence, portfolio_ids,
            )
            record_signals(connection, account_id, "", open_utc,
                           {item["allocation_id"]: item["net_target"] for item in result["contributions"]}, mark)
            contract = decimal(json.loads(account["instrument"])["contract_size"])
            navs = {key: entry.nav(decimal(mark), contract) for key, entry in investments.items()}
            record_equity(connection, account_id, "", open_utc,
                          {key: ((nav - investments[key].funded) / 100, nav / 100) for key, nav in navs.items()})
            connection.execute(
                "INSERT INTO simulation_opens VALUES (?, ?, ?)", (account_id, open_utc, encode(result)),
            )
            connection.executemany(
                "INSERT INTO simulation_fills VALUES (?, ?, ?, ?)",
                [(account_id, open_utc, leg, encode(fill)) for leg, fill in enumerate(fills, 1)],
            )
            for key, investment in investments.items():
                self._save_investment(connection, key, investment)
                if investment != before[key]:
                    connection.execute(
                        "INSERT INTO investment_events (event_id, allocation_id, event_type, amount_minor, evidence)"
                        " VALUES (?, ?, 'pnl', ?, ?)",
                        (f"{key}:{open_utc}", key, investment.realized - before[key].realized,
                         encode({"open_utc": open_utc, "lots_before": str(before[key].lots),
                                 "lots_after": str(investment.lots)})),
                    )
            connection.execute(
                "UPDATE simulation_accounts SET runtime = ? WHERE id = ?", (encode(result), account_id),
            )
            return result

    @staticmethod
    def _evaluate(account, previous, allocations, investments, bars, stamp, mark, sequence, portfolio_ids=None):
        instrument = Instrument(**json.loads(account["instrument"]))
        policy = RiskPolicy(**json.loads(account["risk_policy"]))
        config = alpha.ACCOUNT_CONFIG
        position = Position(**previous["position"])
        decimal_mark = decimal(mark)
        contract = decimal(instrument.contract_size)
        if sum((investment.lots for investment in investments.values()), ZERO) != decimal(position.lots):
            raise RuntimeError("Virtual quantities do not reconcile with the simulated account")
        balance = previous["balance"]
        session = stamp.tz_convert(policy.day_timezone).date().isoformat()
        old_risk = RiskState(**previous["risk"])
        spread = bars.spread[bars.spread > 0]
        if spread.empty:
            raise ValueError("At least one completed M1 spread observation is required")
        spread = float(spread.iloc[-1]) * config["point_size"]
        financing = 0.0
        if position.lots and previous["open_utc"]:
            funding = config["_funding"]
            previous_and_current = pd.DatetimeIndex([pd.Timestamp(previous["open_utc"]), stamp])
            units = alpha.rollover_units(previous_and_current, funding["timezone"], funding["time"],
                                        funding["weekday_weights"])[-1]
            rate = funding["long_bps"] if position.lots > 0 else funding["short_bps"]
            financing = float(abs(position.lots) * instrument.contract_size * previous["mark"] * units * rate / 1e4)
            balance -= financing
            carry = distribute_minor(-minor_units(financing), {
                key: abs(entry.lots) for key, entry in investments.items() if entry.lots * decimal(position.lots) > 0
            })
            for key, amount in carry.items():
                investments[key] = replace(investments[key], realized=investments[key].realized + amount)
        equity = balance + position.floating(mark, instrument)
        risk = check_risk(policy, old_risk, session, previous["balance"], equity)
        desired_budgets = {
            row["allocation_id"]: max(0, investments[row["allocation_id"]].nav(decimal_mark, contract))
            for row in allocations if not row["archived"] or investments[row["allocation_id"]].lots
        }
        budgets = effective_budgets(desired_budgets, minor_units(balance))
        contributions = []
        feed_hash = history_fingerprint(bars)
        for allocation in allocations:
            if not allocation["enabled"] or risk.daily_locked or risk.drawdown_locked:
                continue
            if allocation["sha256"] != BUNDLED_SHA256:
                raise RuntimeError("Unexpected executable portfolio revision")
            key = allocation["allocation_id"]
            budget = budgets[key] / 100
            signal = calculate_signal(bars, stamp, budget=budget, account_id=account["id"], allocation_id=key,
                                      revision=account["revision"], sequence=sequence, feed_hash=feed_hash)
            contributions.append({**signal, "sha256": allocation["sha256"], "budget": budget,
                                  "deferred_budget": (desired_budgets[key] - budgets[key]) / 100})
        target = sum(item["target_notional"] for item in contributions)
        held = position.lots * instrument.contract_size * mark
        if position.lots and equity < abs(held) * alpha.ACCOUNT_LIMITS["maintenance_margin"]:
            risk = replace(risk, drawdown_locked=True, phase="FLATTENING", reason="maintenance_margin")
        slippage = config["slippage_price_points"]
        commission = config["commission_bps_per_side"]
        cost_per_lot = instrument.contract_size * (
            spread / 2 + slippage + (mark + spread / 2 + slippage) * commission / 1e4
        )
        max_turnover = abs(position.lots) + instrument.lots_for_notional(max(0, equity) * policy.exposure_cap, mark)
        sizing_equity = equity - cost_per_lot * max_turnover
        permitted = allowed_notional(target, held, sizing_equity, risk, policy)
        target_lots = instrument.lots_for_notional(permitted, mark)
        fills = []
        transfer_log = []
        desired_lots = {
            item["allocation_id"]: (decimal(item["target_notional"]) / (decimal_mark * contract)).quantize(LOT_QUANTUM)
            for item in contributions
        }
        if target and permitted != target:
            ratio = decimal(permitted) / decimal(target)
            desired_lots = {key: (quantity * ratio).quantize(LOT_QUANTUM) for key, quantity in desired_lots.items()}

        def execute(destination, targets):
            nonlocal position, balance
            demands = {key: targets.get(key, ZERO) - entry.lots for key, entry in investments.items()}
            demands, transfers = internal_cross(demands)
            for transfer in transfers:
                buyer, seller, quantity = transfer["buyer"], transfer["seller"], transfer["lots"]
                investments[buyer] = investments[buyer].fill(quantity, decimal_mark, contract)
                investments[seller] = investments[seller].fill(-quantity, decimal_mark, contract)
                transfer_log.append({"buyer": buyer, "seller": seller, "lots": str(quantity), "price": mark})
            for leg in planned_legs(position, destination, instrument):
                fill = simulate_fill(position, leg, mark, spread, slippage, commission, instrument)
                balance += fill.realized - fill.cost
                position = fill.position
                broker_lots = decimal(leg)
                portions, residual = external_fill(demands, broker_lots)
                if residual:
                    relevant = {key: abs(value) for key, value in demands.items() if value * broker_lots > 0}
                    if not relevant:
                        raise RuntimeError("Broker quantity has no responsible allocation")
                    key = min(relevant, key=lambda key: (-relevant[key], key))
                    portions[key] = portions.get(key, ZERO) + residual
                costs = distribute_minor(-minor_units(fill.cost), {key: abs(value) for key, value in portions.items()})
                for key, portion in portions.items():
                    entry = investments[key].fill(portion, decimal(fill.price), contract)
                    investments[key] = replace(entry, realized=entry.realized + costs.get(key, 0))
                    demands[key] -= portion
                fills.append({**asdict(fill), "contributions": contributions,
                              "allocation_lots": {key: str(value) for key, value in portions.items()},
                              "rounding_residual_lots": str(residual), "internal_transfers": transfer_log.copy()})

        execute(target_lots, desired_lots)
        equity = balance + position.floating(mark, instrument)
        risk = check_risk(policy, risk, session, balance, equity)
        if risk.drawdown_locked or risk.daily_locked:
            if position.lots or any(entry.lots for entry in investments.values()):
                execute(0, {})
            equity = balance
            verified = not position.lots and not any(entry.lots for entry in investments.values())
            risk = replace(risk, phase="PAUSED_UNTIL_RESET" if verified else "FLATTENING")
        attributed = sum(entry.realized + entry.unrealized(decimal_mark, contract) for entry in investments.values())
        return {
            "open_utc": stamp.isoformat(), "sequence": sequence, "balance": balance, "equity": equity,
            "position": asdict(position), "mark": mark, "risk": asdict(risk),
            "target_notional": target, "target_lots": target_lots, "financing": financing,
            "strategy_portfolios": [
                {"portfolio_id": (portfolio_ids or {}).get(allocation["sha256"], allocation["sha256"]),
                 "sha256": allocation["sha256"],
                 "budget": item["budget"], "target_notional": item["target_notional"]}
                for allocation in allocations if allocation["enabled"] and allocation["sha256"] == BUNDLED_SHA256
                for item in contributions if item["sha256"] == allocation["sha256"]
            ],
            "contributions": contributions,
            "internal_transfers": transfer_log,
            "attribution_residual_minor": minor_units(equity - account["initial_equity"]) - attributed,
        }, fills
