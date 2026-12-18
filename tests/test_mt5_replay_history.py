from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import pandas as pd

from quant_engine.demo import demo_bars
from quant_engine.mt5_adapter import MT5HistoryUnavailable, MT5Profile
from quant_engine.mt5_replay_history import MT5ReplayHistory


def sample_bars(start, end):
    index = pd.date_range(start, end, freq="D", inclusive="left")
    return demo_bars().iloc[:len(index)].set_axis(index)


class MT5ReplayHistoryTests(unittest.TestCase):
    def test_reuses_completed_months_after_a_failed_download_and_reopen(self):
        start = "2025-08-21T00:00:00+00:00"
        sep = "2025-09-01T00:00:00+00:00"
        oct_ = "2025-10-01T00:00:00+00:00"
        end = "2025-10-10T00:00:00+00:00"
        reader = Mock(profile=MT5Profile(r"C:\MT5\terminal64.exe", 1, "Broker"))
        reader.history_m1.side_effect = [
            sample_bars(oct_, end),
            sample_bars(sep, oct_),
            MT5HistoryUnavailable("Terminal error -2."),
        ]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "replay-m1.sqlite3"
            with self.assertRaisesRegex(MT5HistoryUnavailable, r"2025-08-21.*Terminal error -2"):
                MT5ReplayHistory(path).load(reader, "profile", "US100.cash", start, end)
            self.assertEqual(
                [call.args for call in reader.history_m1.call_args_list],
                [("US100.cash", oct_, end), ("US100.cash", sep, oct_), ("US100.cash", start, sep)],
            )

            reader.history_m1.reset_mock()
            reader.history_m1.side_effect = lambda symbol, left, right: sample_bars(left, right)
            reopened = MT5ReplayHistory(path)
            bars, stats = reopened.load(reader, "profile", "US100.cash", start, end)
            reader.history_m1.assert_called_once_with("US100.cash", start, sep)
            self.assertEqual(stats["cached_bars"], 39)
            self.assertEqual(stats["downloaded_bars"], 11)
            self.assertTrue(bars.index.is_monotonic_increasing)
            self.assertFalse(bars.index.has_duplicates)

            reader.history_m1.reset_mock()
            later = "2025-10-13T00:00:00+00:00"
            overlap, stats = reopened.load(reader, "profile", "US100.cash", sep, later)
            reader.history_m1.assert_called_once_with("US100.cash", end, later)
            self.assertEqual(stats["cached_bars"], 39)
            self.assertEqual(stats["downloaded_bars"], 3)
            pd.testing.assert_frame_equal(overlap.iloc[:-3], bars.loc[sep:])

            reader.history_m1.reset_mock()
            reopened.load(reader, "profile", "DifferentSymbol", sep, oct_)
            reader.history_m1.assert_called_once_with("DifferentSymbol", sep, oct_)

    def test_partial_terminal_response_keeps_the_returned_bars_and_retries_the_gap(self):
        start = "2025-09-01T00:00:00+00:00"
        available = "2025-09-08T00:00:00+00:00"
        end = "2025-10-01T00:00:00+00:00"
        reader = Mock(profile=MT5Profile(r"C:\MT5\terminal64.exe", 2, "Broker"))
        reader.history_m1.side_effect = [sample_bars(available, end), sample_bars(start, available)]
        with TemporaryDirectory() as directory:
            history = MT5ReplayHistory(Path(directory) / "replay-m1.sqlite3")
            with self.assertRaisesRegex(MT5HistoryUnavailable, "provided partial history"):
                history.load(reader, "profile", "US100.cash", start, end)
            bars, stats = history.load(reader, "profile", "US100.cash", start, end)
            reader.history_m1.assert_called_with("US100.cash", start, available)
            self.assertEqual(stats["downloaded_bars"], 7)
            self.assertEqual(stats["cached_bars"], 23)
            self.assertEqual(len(bars), 30)
