from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from quant_engine.artifacts import BUNDLED_PATH, BUNDLED_SHA256
from quant_engine.connected_allocations import live_capital
from quant_engine.connected_portfolio import ConnectedPortfolio, _capital, order_for_target
from quant_engine.execution import Instrument
from quant_engine.live_feed import BAR_FIELDS, LiveFeed, archive_digest, publish_archive
from quant_engine.live_netting import net_targets
from quant_engine.live_orders import LiveOrders
from quant_engine.live_readiness import POLICY_VERSION
from quant_engine.mt5_execution import MAGIC, TradeBlocked, portfolio_tag
from quant_engine.registry import PortfolioRegistry
from quant_engine.storage import Storage


class ConnectedPortfolioTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        storage = Storage(path / "engine.sqlite3")
        self.runner = ConnectedPortfolio(storage, PortfolioRegistry(storage), path, LiveOrders(storage))
        self.addCleanup(self.runner.close)
        self.now = datetime(2026, 12, 18, 18, 4, 10, tzinfo=timezone.utc)
        self.profile = {
            "id": "a", "revision": 1, "program": "FTMO", "stage": "verification",
            "currency": "USD", "currency_digits": 2,
            "program_terms": {
                "policy_id": "ftmo_2_step", "version": POLICY_VERSION, "evidence_reference": "Account terms",
                "calendar_stage": "verification", "calendar_symbol": "US100.cash", "calendar_source": "Calendar",
                "restrictions_verified": True,
                "execution_windows_utc": [[(self.now - timedelta(hours=1)).isoformat(), (self.now + timedelta(hours=1)).isoformat()]],
            },
            "allocations": [{"enabled": True, "sha256": BUNDLED_SHA256, "allocation_id": "allocation",
                             "initial_budget": "5000"}],
            "mappings": {"US100": {"portfolio_sha": BUNDLED_SHA256, "feed_verified": True, "contract": {
                "trade_contract_size": 1, "volume_min": 0.01, "volume_step": 0.01, "volume_max": 100,
            }}},
        }
        self.snapshot = {
            "account": {"observed_at": self.now.isoformat(), "account_mode": "hedging", "broker_trade_mode": "real",
                        "trade_allowed": True, "trade_expert": True, "terminal_trade_allowed": True,
                        "balance": 100_000, "equity": 100_000},
            "positions": [], "orders": [], "deals": [], "history_complete": True,
            "history_from_utc": (self.now - timedelta(days=7)).isoformat(),
        }
        self.risk = {"phase": "active", "reset_at_utc": (self.now + timedelta(hours=6)).isoformat(),
                     "equity_floor": 99_000}
        self.reader = Mock()
        self.reader.trade.return_value = {"status": "DONE", "order": "801"}

    def cycle(self):
        return self.runner.cycle(self.profile, self.snapshot, self.risk, self.reader, now=self.now)

    def test_enabled_portfolio_dispatches_at_most_one_trade_per_minute_across_restart(self):
        with patch.object(self.runner, "_calculate", return_value=(0.5, Instrument(), {"bid": 20_000, "ask": 20_001})):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            self.assertEqual(self.cycle()["order_status"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["symbol"], sent["action"], Decimal(sent["volume"])),
                         ("US100.cash", "buy", Decimal("0.12")))
        self.assertEqual(sent["equity_floor"], self.risk["equity_floor"])
        self.reader.trade.assert_called_once()
        restarted = ConnectedPortfolio(self.runner.storage, self.runner.registry, self.runner.feed_directory, self.runner.live_orders)
        self.addCleanup(restarted.close)
        self.assertNotIn("order_status", restarted.cycle(self.profile, self.snapshot, self.risk, self.reader, now=self.now))
        self.reader.trade.assert_called_once()

    def test_missing_window_or_external_us100_position_blocks_execution(self):
        self.snapshot["positions"] = [{"symbol": "US100.cash", "identifier": "foreign", "magic": 0}]
        self.assertEqual(self.cycle()["status"], "blocked")
        self.assertFalse(self.runner.pending)
        self.snapshot["positions"] = []
        self.profile["program_terms"]["execution_windows_utc"] = []
        self.assertEqual(self.cycle()["status"], "blocked")
        self.reader.trade.assert_not_called()

    def test_signal_expiring_during_startup_is_logged_without_dispatching_it(self):
        self.now = self.now.replace(second=35)
        with patch.object(self.runner, "_calculate", return_value=(-0.5, Instrument(), {"bid": 9999, "ask": 10000})):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            self.now += timedelta(seconds=30)
            self.snapshot["account"]["observed_at"] = self.now.isoformat()
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
        self.reader.trade.assert_not_called()
        entry, = self.runner.error_logs.page()["entries"]
        self.assertEqual((entry["source"], entry["symbol"]), ("Portfolio signal", "US100.cash"))
        self.assertIn("expired before an order decision", entry["message"])

    def test_target_reduces_the_existing_ticket_before_reversing(self):
        position = {"ticket": "12", "volume": 0.25, "type": 0}
        full = order_for_target([position], Decimal("-0.10"), Instrument())
        partial = order_for_target([position], Decimal("0.13"), Instrument())
        self.assertEqual(full, ("close", Decimal("0.25"), position))
        self.assertEqual(partial, ("close", Decimal("0.12"), position))

    def test_foreign_portfolio_blocks_opening_but_allows_closing_an_owned_ticket(self):
        book = self.snapshot["positions"]
        foreign = {"identifier": "82", "ticket": "82", "symbol": "US100.cash", "type": 0,
                   "volume": 0.04, "magic": MAGIC, "profit": 0, "swap": 0}
        book.append(foreign)
        origins = {"82": "foreign-allocation"}
        with patch("quant_engine.connected_portfolio.portfolio_book", return_value=(origins, {})), patch.object(
            self.runner, "_calculate", return_value=(-1, Instrument(), {"bid": 9999, "ask": 10000}),
        ):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            self.assertEqual(self.cycle()["status"], "ignored")
            self.reader.trade.assert_not_called()

            # A position from the same portfolio can be reduced even with an opposite opening blocked.
            book.append({**foreign, "identifier": "83", "ticket": "83"})
            origins["83"] = "allocation"
            self.assertEqual(self.cycle()["order_status"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["action"], sent["ticket"], sent["allocation_id"]), ("close", "83", "allocation"))

    def test_minimum_lot_uses_exact_partial_close_when_another_ticket_allows_it(self):
        older = {"ticket": "12", "volume": 0.15, "type": 0}
        newer = {"ticket": "13", "volume": 0.25, "type": 0}
        instrument = Instrument(volume_min=0.10)
        self.assertEqual(order_for_target([older, newer], Decimal("0.29"), instrument),
                         ("close", Decimal("0.11"), newer))
        self.assertEqual(order_for_target([older, newer], Decimal("0.29"), instrument, fifo=True),
                         ("close", Decimal("0.15"), older))

    def test_per_order_maximum_caps_only_the_executable_leg(self):
        instrument = Instrument(volume_max=0.20)
        target = instrument.target_lots(Decimal("5500"), Decimal("10000"))
        self.assertEqual(target, Decimal("0.55"))
        self.assertEqual(order_for_target([], target, instrument), ("buy", Decimal("0.20"), None))
        held = {"ticket": "12", "volume": 0.27, "type": 0}
        self.assertEqual(order_for_target([held], Decimal(0), instrument),
                         ("close", Decimal("0.20"), held))
        limited = Instrument(volume_max=0.20, volume_limit=0.35)
        self.assertEqual(limited.target_lots(5500, 10000), Decimal("0.35"))

    def test_capital_breach_reduces_at_least_the_broker_minimum(self):
        holding = {"ticket": "12", "volume": 0.25, "type": 1}
        instrument = Instrument(volume_min=0.10)
        desired = Decimal("-0.23")
        self.assertIsNone(order_for_target([holding], desired, instrument))
        self.assertEqual(order_for_target([holding], desired, instrument, over_capacity=True),
                         ("close", Decimal("0.10"), holding))

    def test_effective_capital_reserves_disabled_allocations_and_strict_balance_capacity(self):
        self.profile["allocations"].append({"allocation_id": "parked", "enabled": False, "initial_budget": "4000"})
        account = {"balance": 6000, "equity": 6400}
        nav, effective, reserved = _capital(self.profile, account, "allocation", {"allocation": Decimal("300")},
                                            [{"profit": 210, "swap": -10}])
        self.assertEqual(nav, Decimal("5500.00"))
        self.assertEqual(effective, Decimal("3333.32"))
        self.assertEqual(reserved, Decimal("5999.98"))

    def test_compounding_cannot_draw_from_another_portfolios_funded_reservation(self):
        principal = {"a": 500_000, "b": 400_000}
        effective, committed = live_capital({"a": 800_000, "b": 400_000}, principal, 900_001)
        self.assertEqual(effective, {"a": 500_000, "b": 400_000})
        self.assertEqual(committed, 900_000)
        effective, committed = live_capital({"a": 800_000, "b": 200_000}, principal, 1_000_001)
        self.assertEqual(effective, {"a": 600_000, "b": 200_000})
        self.assertEqual(committed, 1_000_000)
        effective, committed = live_capital({"a": 300_000, "b": 400_000}, principal, 700_001)
        self.assertEqual(effective, {"a": 300_000, "b": 400_000})
        self.assertEqual(committed, 700_000)

    def test_scale_in_partial_close_and_reverse_reconcile_through_the_live_journal(self):
        quote = {"bid": 9_999, "ask": 10_000}
        journal = self.runner.live_orders

        def send(fraction, status, order, volume, action):
            self.now += timedelta(minutes=1)
            self.snapshot["account"]["observed_at"] = self.now.isoformat()
            self.reader.trade.return_value = {"status": status, "order": order, "volume": float(volume)}
            with patch.object(self.runner, "_calculate", return_value=(fraction, Instrument(), quote)):
                self.assertEqual(self.cycle()["status"], "calculating")
                self.runner.pending["a"][1].result(timeout=2)
                self.assertEqual(self.cycle()["order_status"], status)
            sent = self.reader.trade.call_args.args[0]
            self.assertEqual((sent["action"], Decimal(sent["volume"])), (action, Decimal(volume)))
            self.assertFalse(journal.reconcile("a", self.snapshot)["current"])
            event = next(row for row in journal.error_logs.page()["entries"] if row["source"] == "MT5 reconciliation")
            self.assertIn("No matching deal is visible", event["message"])
            self.assertIn(sent["id"], event["message"])
            return sent

        def fill(sent, order, volume, opening, *, profit=0, commission=0):
            positions = self.snapshot["positions"]
            if opening:
                position_id, side = order, 0 if sent["action"] == "buy" else 1
                positions.append({"ticket": order, "identifier": order, "symbol": "US100.cash", "magic": MAGIC,
                                  "type": side, "volume": float(volume), "profit": 0, "swap": 0})
            else:
                position = next(row for row in positions if row["ticket"] == sent["ticket"])
                position_id, side = position["identifier"], 1 - position["type"]
            deal = {"ticket": str(int(order) + 1000), "order": order, "position_id": position_id,
                    "entry": 0 if opening else 1, "type": side, "volume": float(volume), "magic": MAGIC,
                    "symbol": "US100.cash", "comment": sent["broker_comment"],
                    "profit": profit, "commission": commission, "fee": 0, "swap": 0}
            self.snapshot["deals"].append(deal)
            if not opening:
                # A deal can become visible before the position snapshot catches up.
                self.assertFalse(journal.reconcile("a", self.snapshot)["current"])
                remaining = Decimal(str(position["volume"])) - Decimal(volume)
                if remaining:
                    position["volume"] = float(remaining)
                else:
                    positions.remove(position)
            self.assertTrue(journal.reconcile("a", self.snapshot)["current"])

        opened = send(0.5, "DONE", "801", "0.25", "buy")
        fill(opened, "801", "0.25", True)
        added = send(1, "DONE", "802", "0.25", "buy")
        fill(added, "802", "0.25", True)

        self.reader.trade.side_effect = lambda payload: {"status": "PARTIAL", "order": "803", "volume": 0.05}
        reduced = send(0.76, "PARTIAL", "803", "0.12", "close")
        self.reader.trade.side_effect = None
        self.assertEqual(reduced["ticket"], "801")
        fill(reduced, "803", "0.05", False, profit=50, commission=-2)
        self.assertEqual(reduced["expected_volume"], "0.25")

        remaining = send(0.76, "DONE", "804", "0.07", "close")
        self.assertEqual(Decimal(remaining["sizing"]["allocation_nav"]), Decimal("5048.00"))
        fill(remaining, "804", "0.07", False)
        first_exit = send(-0.4, "DONE", "805", "0.13", "close")
        fill(first_exit, "805", "0.13", False)
        second_exit = send(-0.4, "DONE", "806", "0.25", "close")
        fill(second_exit, "806", "0.25", False)
        self.assertFalse(self.snapshot["positions"])
        reversal = send(-0.4, "DONE", "807", "0.20", "sell")
        fill(reversal, "807", "0.20", True)
        self.assertEqual(self.reader.trade.call_count, 7)

    def test_publishing_archive_creates_a_new_file_in_the_feed_directory(self):
        with TemporaryDirectory() as directory:
            feed = Path(directory)
            with TemporaryDirectory(dir=feed) as upload:
                source = Path(upload) / "upload.tsv"
                source.write_bytes(b"verified M1 data")
                digest = archive_digest(source)
                target = feed / (digest + ".tsv")
                publish_archive(source, feed, digest)
                self.assertEqual(archive_digest(target), digest)
                self.assertFalse(target.samefile(source))
            self.assertEqual(list(feed.iterdir()), [target])

    def test_shared_target_rounds_after_adding_each_portfolios_signed_exposure(self):
        mark = Decimal("10000")
        desired, pieces = net_targets({"a": Decimal("60"), "b": Decimal("60")}, mark, Instrument())
        self.assertEqual(desired, Decimal("0.01"))
        self.assertEqual(pieces, {"a": Decimal("0.005"), "b": Decimal("0.005")})
        desired, pieces = net_targets({"a": Decimal("6000"), "b": Decimal("-2000")}, mark, Instrument())
        self.assertEqual(desired, Decimal("0.40"))
        self.assertEqual(pieces, {"a": Decimal("0.60"), "b": Decimal("-0.20")})

    def test_shared_portfolios_net_partial_fills_and_reverse_across_worker_restart(self):
        registry = self.runner.registry
        other = registry.register(BUNDLED_PATH.read_bytes() + b"\n# Second verified strategy fixture\n")
        self.profile["allocations"][0]["initial_budget"] = "8000"
        self.profile["allocations"].append({"enabled": True, "allocation_id": "other", "initial_budget": "12500",
                                             "sha256": other["sha256"]})
        quote = {"bid": 9999, "ask": 10000}
        positions, deals = self.snapshot["positions"], self.snapshot["deals"]

        def cycle(signals, status, action, order, requested, filled=None):
            self.now += timedelta(minutes=1)
            self.snapshot["account"]["observed_at"] = self.now.isoformat()
            filled = filled or requested
            self.reader.trade.return_value = {"status": status, "order": order, "volume": float(filled)}
            with patch.object(self.runner, "_calculate_many", return_value=(signals, Instrument(), quote)):
                self.assertEqual(self.cycle()["status"], "calculating")
                self.runner.pending["a"][1].result(timeout=2)
                outcome = self.cycle()
                self.assertEqual(outcome.get("order_status"), status, outcome)
            sent = self.reader.trade.call_args.args[0]
            self.assertEqual((sent["action"], Decimal(sent["volume"])), (action, Decimal(requested)))
            self.assertEqual(sum(map(Decimal, sent["allocation_deltas"].values())), Decimal(requested)
                             * (1 if action == "buy" or (action == "close" and sent["position_side"] == 1) else -1))

            if action == "close":
                position = next(row for row in positions if row["ticket"] == sent["ticket"])
                position_id, side = position["identifier"], 1 - position["type"]
                left = Decimal(str(position["volume"])) - Decimal(filled)
                if left:
                    position["volume"] = float(left)
                else:
                    positions.remove(position)
            else:
                position_id, side = order, 0 if action == "buy" else 1
                positions.append({"symbol": "US100.cash", "ticket": order, "identifier": order, "type": side,
                                  "magic": MAGIC, "volume": float(filled), "price_open": 10000, "profit": 0, "swap": 0})
            deals.append({"ticket": str(int(order) + 1000), "order": order, "position_id": position_id,
                          "entry": 1 if action == "close" else 0, "type": side, "volume": float(filled),
                          "magic": MAGIC, "symbol": "US100.cash", "comment": "broker rewrote the comment",
                          "price": 10000, "profit": 0, "commission": 0, "fee": 0, "swap": 0})
            self.assertTrue(self.runner.live_orders.reconcile("a", self.snapshot)["current"])
            return sent, outcome

        long = {"allocation": 0.75, "other": -0.16}
        sent, stats = cycle(long, "PARTIAL", "buy", "901", "0.40", "0.25")
        self.assertEqual(sent["allocation_deltas"], {"allocation": "0.4000000000"})
        self.assertEqual(sent["portfolio_tags"], {"allocation": portfolio_tag("allocation")})
        self.assertTrue(sent["broker_comment"].startswith(f"QE-{portfolio_tag('allocation')}-"))
        self.assertLessEqual(len(sent["broker_comment"]), 29)
        self.assertEqual(Decimal(stats["allocations"]["allocation"]["effective_capital"]), Decimal("8000"))
        self.assertEqual(Decimal(stats["allocations"]["other"]["effective_capital"]), Decimal("12500"))
        self.assertEqual(Decimal(stats["allocations"]["other"]["held_lots"]), Decimal("-0.20"))

        previous = self.runner
        self.runner = ConnectedPortfolio(previous.storage, registry, previous.feed_directory, previous.live_orders)
        self.addCleanup(self.runner.close)
        _, stats = cycle(long, "DONE", "buy", "902", "0.15")
        self.assertEqual(Decimal(stats["allocations"]["allocation"]["held_lots"]), Decimal("0.45"))
        cycle({"allocation": 0.625, "other": -0.16}, "DONE", "close", "903", "0.10")
        short = {"allocation": 0.25, "other": -0.48}
        cycle(short, "DONE", "close", "904", "0.15")
        cycle(short, "DONE", "close", "905", "0.15")
        self.assertFalse(positions)
        cycle(short, "DONE", "sell", "906", "0.40")
        self.assertEqual(len(positions), 1)
        self.assertEqual((positions[0]["type"], positions[0]["volume"]), (1, 0.40))

        self.profile["allocations"][1]["enabled"] = False
        only_long = {"allocation": 0.25}
        _, stats = cycle(only_long, "DONE", "close", "907", "0.40")
        self.assertEqual(Decimal(stats["allocations"]["other"]["target_lots"]), Decimal(0))
        self.assertGreater(Decimal(stats["allocations"]["other"]["effective_capital"]), Decimal(0))
        self.assertFalse(positions)
        cycle(only_long, "DONE", "buy", "908", "0.20")

    def test_opposing_portfolios_cross_without_making_a_broker_order(self):
        self.profile["allocations"][0]["initial_budget"] = "10000"
        self.profile["allocations"].append({"enabled": True, "allocation_id": "other", "initial_budget": "10000",
                                             "sha256": "other-revision"})
        quote = {"bid": 9999, "ask": 10000}
        fractions = {"allocation": 0.4, "other": -0.4}
        with patch.object(self.runner, "_calculate_many", return_value=(fractions, Instrument(), quote)):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            result = self.cycle()
        self.assertEqual(result["status"], "tracking")
        self.assertEqual(Decimal(result["target_lots"]), Decimal(0))
        self.assertEqual(Decimal(result["allocations"]["allocation"]["held_lots"]), Decimal("0.40"))
        self.assertEqual(Decimal(result["allocations"]["other"]["held_lots"]), Decimal("-0.40"))
        self.reader.trade.assert_not_called()

    def test_shared_signal_cannot_open_against_another_members_broker_position(self):
        other = self.runner.registry.register(BUNDLED_PATH.read_bytes() + b"\n# Shared ownership fixture\n")
        self.profile["allocations"][0]["initial_budget"] = "10000"
        self.profile["allocations"].append({"enabled": True, "allocation_id": "other", "initial_budget": "10000",
                                             "sha256": other["sha256"]})
        self.snapshot["positions"].append({
            "identifier": "82", "ticket": "82", "symbol": "US100.cash", "type": 0, "volume": 0.40,
            "magic": MAGIC, "price_open": 10000, "profit": 0, "swap": 0,
        })
        quote = {"bid": 9999, "ask": 10000}
        with patch("quant_engine.connected_portfolio.portfolio_book", return_value=({"82": "allocation"}, {})):
            with patch.object(self.runner, "_calculate_many", return_value=(
                {"allocation": 0.4, "other": -0.4}, Instrument(), quote,
            )):
                self.assertEqual(self.cycle()["status"], "calculating")
                self.runner.pending["a"][1].result(timeout=2)
                result = self.cycle()
            self.assertEqual(result["status"], "ignored")
            self.assertEqual(Decimal(result["allocations"]["other"]["target_lots"]), Decimal(0))
            self.assertEqual(Decimal(result["allocations"]["allocation"]["held_lots"]), Decimal("0.40"))
            self.reader.trade.assert_not_called()

            self.now += timedelta(minutes=1)
            self.snapshot["account"]["observed_at"] = self.now.isoformat()
            with patch.object(self.runner, "_calculate_many", return_value=(
                {"allocation": -0.4, "other": -0.4}, Instrument(), quote,
            )):
                self.assertEqual(self.cycle()["status"], "calculating")
                self.runner.pending["a"][1].result(timeout=2)
                self.assertEqual(self.cycle()["order_status"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual((sent["action"], sent["ticket"]), ("close", "82"))
        self.assertEqual(sent["allocation_deltas"], {"allocation": "-0.4000000000"})

    def test_combined_mt5_order_uses_a_group_tag_and_preserves_each_portfolio_tag(self):
        other = self.runner.registry.register(BUNDLED_PATH.read_bytes() + b"\n# Group order fixture\n")
        self.profile["allocations"].append({"enabled": True, "allocation_id": "other", "initial_budget": "8000",
                                             "sha256": other["sha256"]})
        quote = {"bid": 9999, "ask": 10000}
        with patch.object(self.runner, "_calculate_many", return_value=(
            {"allocation": 0.6, "other": 0.25}, Instrument(), quote,
        )):
            self.assertEqual(self.cycle()["status"], "calculating")
            self.runner.pending["a"][1].result(timeout=2)
            self.assertEqual(self.cycle()["order_status"], "DONE")
        sent = self.reader.trade.call_args.args[0]
        self.assertEqual(Decimal(sent["volume"]), Decimal("0.50"))
        self.assertEqual(sent["allocation_deltas"], {"allocation": "0.3000000000", "other": "0.2000000000"})
        self.assertEqual(sent["portfolio_tags"], {key: portfolio_tag(key) for key in ("allocation", "other")})
        self.assertRegex(sent["broker_comment"], r"^QE-M[0-9A-F]{7}-[0-9a-f]{17}$")

    def test_live_feed_rejects_broker_corrections_and_missing_completed_minutes(self):
        stamp = pd.Timestamp("2026-12-18T18:04Z")
        bars = pd.DataFrame([[10, 10, 10, 10, 1, 0, 1]] * 60,
                            index=pd.date_range(end=stamp - pd.Timedelta(minutes=1), periods=60, freq="min"),
                            columns=BAR_FIELDS, dtype=float)
        reader = Mock()
        reader.history_m1.return_value = bars.iloc[-40:]
        feed = LiveFeed(bars.iloc[:-10])
        self.assertTrue(feed.completed(reader, stamp, bars.index[0]).equals(bars))
        reader.history_m1.return_value = bars.iloc[-30:].copy()
        reader.history_m1.return_value.iloc[1, 4] = 2
        with self.assertRaisesRegex(TradeBlocked, "overlap"):
            feed.completed(reader, stamp, bars.index[0])
        reader.history_m1.return_value = bars.iloc[-40:-1]
        with self.assertRaisesRegex(TradeBlocked, "latest completed"):
            LiveFeed(bars.iloc[:-10]).completed(reader, stamp, bars.index[0])
