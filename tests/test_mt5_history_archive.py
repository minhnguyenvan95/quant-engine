from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas as pd

from quant_engine.live_feed import match_broker_clock
from quant_engine.market import BAR_FIELDS
from quant_engine.mt5_clock import FTMO_MARKET_CLOCK, broker_label, display_times, utc_from_label
from quant_engine.mt5_observations import MT5Observations


class MT5HistoryArchiveTests(unittest.TestCase):
    def test_clock_matches_ftmo_server_and_uses_us_dst(self):
        summer = datetime(2026, 10, 29, 14, tzinfo=timezone.utc)
        winter = datetime(2026, 11, 3, 14, tzinfo=timezone.utc)
        self.assertEqual(broker_label(summer, FTMO_MARKET_CLOCK), summer + timedelta(hours=3))
        self.assertEqual(broker_label(winter, FTMO_MARKET_CLOCK), winter + timedelta(hours=2))
        self.assertEqual(utc_from_label(winter + timedelta(hours=2), FTMO_MARKET_CLOCK), winter)
        with self.assertRaises(ValueError):
            utc_from_label(datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc), FTMO_MARKET_CLOCK)
        index = pd.date_range(winter, periods=30, freq="min")
        overlap = pd.DataFrame([[10, 12, 9, 11, 2, 0, 1]] * len(index), index=index, columns=BAR_FIELDS)
        raw = overlap.set_axis(index + timedelta(hours=2))

        class Terminal:
            @staticmethod
            def history_m1(_symbol, start, end):
                return raw.loc[(raw.index >= start) & (raw.index < end)]

        self.assertEqual(match_broker_clock(overlap, Terminal(), ftmo=True), FTMO_MARKET_CLOCK)

    def test_display_adds_verified_utc_without_replacing_mt5_times(self):
        profile = {"mappings": {"US100": {"feed_verified": True, "market_clock": FTMO_MARKET_CLOCK}}}
        for stamp in (datetime(2026, 7, 1, 21, 5, 4, 123000, tzinfo=timezone.utc),
                      datetime(2026, 12, 22, 21, 5, 4, 123000, tzinfo=timezone.utc)):
            with self.subTest(stamp=stamp):
                millis = int(broker_label(stamp, FTMO_MARKET_CLOCK).timestamp() * 1000)
                snapshot = {"deals": [{"time": millis // 1000, "time_msc": millis}],
                            "orders": [{"time_setup": millis // 1000, "time_setup_msc": 0}]}
                display = display_times(profile, snapshot)
                self.assertEqual(display["deals"][0], {**snapshot["deals"][0], "time_utc": stamp.isoformat()})
                self.assertEqual(display["orders"][0]["time_setup_utc"], stamp.replace(microsecond=0).isoformat())
                self.assertIs(display_times({}, snapshot), snapshot)
        ambiguous = int(datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc).timestamp())
        snapshot = {"deals": [{"time": ambiguous}]}
        self.assertEqual(display_times(profile, snapshot), snapshot)

    def test_full_deals_are_retained_after_merging_recent_snapshot(self):
        with TemporaryDirectory() as directory:
            store = MT5Observations(Path(directory) / "mt5.sqlite3")
            profile = {"id": "profile", "login": 10, "server": "FTMO-Server", "currency": "USD"}
            now = datetime(2026, 12, 18, 14, tzinfo=timezone.utc)
            start = now - timedelta(days=7)

            def row(ticket, stamp):
                return {"ticket": str(ticket), "time": int(stamp.timestamp()), "time_msc": 0, "comment": "private"}

            full = {
                "account": profile, "history_from_utc": (start - timedelta(days=365)).isoformat(),
                "history_to_utc": now.isoformat(), "history_complete": True,
                "deals": [row(1, start - timedelta(days=1)), row(2, now)],
            }
            store.update_deal_archive(profile, full, full=True)
            through = now + timedelta(minutes=1)
            store.update_deal_archive(profile, {
                **full, "history_from_utc": start.isoformat(), "history_to_utc": through.isoformat(),
                "deals": [row(3, through)],
            })
            archive = store.deal_archive(profile)
            self.assertEqual(archive["history_to_utc"], through.isoformat())
            self.assertEqual([item["ticket"] for item in archive["deals"]], ["3", "1"])
            self.assertTrue(all("comment" not in item for item in archive["deals"]))
            self.assertIsNone(store.deal_archive({**profile, "login": 11}))
