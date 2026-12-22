from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from quant_engine.error_logs import ErrorLogs
from quant_engine.monitor import ConnectedMonitor, MonitorSnapshots
from quant_engine.storage import Storage


class ConnectedMonitorTests(unittest.TestCase):
    def test_monitor_logs_the_start_of_each_outage(self):
        profile = {"id": "account", "revision": 1}
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "monitor.sqlite3")
            monitor = MonitorSnapshots(storage)
            logs = ErrorLogs(storage)
            monitor.record(profile, "error")
            monitor.record(profile, "error")
            entry, = logs.page()["entries"]
            self.assertEqual((entry["source"], entry["profile_id"]), ("MT5 monitor", profile["id"]))
            logs.clear()
            monitor.record(profile, "error")
            self.assertEqual(logs.page()["entries"], [])
            monitor.record(profile, "ok")
            monitor.record(profile, "error")
            self.assertEqual(len(logs.page()["entries"]), 1)
            monitor.record(profile, "busy", error="MT5 terminal lock timed out.")
            busy = logs.page()["entries"][0]
            self.assertEqual((busy["source"], busy["message"]), ("MT5 monitor", "MT5 terminal lock timed out."))

    def test_default_monitor_polls_twice_per_minute_without_schedule_drift(self):
        monitor = ConnectedMonitor(SimpleNamespace())
        with (
            patch("quant_engine.monitor.time", side_effect=[0, 5.25, 35.25]),
            patch.object(monitor.stopped, "wait", side_effect=[False, False, True]) as wait,
            patch.object(monitor, "_schedule") as schedule,
        ):
            monitor._run()
        self.assertEqual(wait.call_args_list, [call(5), call(29.75), call(29.75)])
        self.assertEqual(schedule.call_count, 2)

    def test_worker_snapshot_survives_a_new_dashboard_reader_and_respects_revisions(self):
        profile = {"id": "account", "revision": 2, "connection_configured": True}
        snapshot = {"execution_readiness": {"blockers": []}, "portfolio_runtime": {"status": "tracking"}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "monitor.sqlite3"
            writer = MonitorSnapshots(Storage(path))
            writer.record(profile, "ok", settings_revision=4, snapshot=snapshot)
            reader = MonitorSnapshots(Storage(path))
            self.assertEqual(reader.heartbeat(profile)["portfolio_runtime"], snapshot["portfolio_runtime"])
            self.assertEqual(reader.snapshot(profile, 4), snapshot)
            self.assertIsNone(reader.snapshot(profile, 5))
            self.assertIsNone(reader.snapshot({**profile, "revision": 3}, 4))
            writer.record(profile, "busy")
            self.assertEqual(reader.heartbeat(profile)["status"], "busy")
            self.assertEqual(reader.snapshot(profile, 4), snapshot)
            with writer.storage.connect(write=True) as db:
                stale = datetime.now(timezone.utc) - timedelta(seconds=46)
                db.execute("UPDATE mt5_monitor_snapshots SET checked_at=?", (stale.isoformat(),))
            self.assertEqual(reader.heartbeat(profile)["status"], "stale")
            self.assertEqual(reader.heartbeat(profile)["status"], "stale")
            heartbeat = [row for row in ErrorLogs(writer.storage).page()["entries"]
                         if row["source"] == "MT5 worker heartbeat"]
            self.assertEqual(len(heartbeat), 1)
            self.assertIn("no fresh account check", heartbeat[0]["message"])
            writer.clear(profile["id"])
            self.assertIsNone(reader.snapshot(profile, 4))

    def test_reads_all_approved_profiles_without_browser(self):
        profiles = [{"id": str(index), "revision": 1, "connection_configured": index < 3} for index in range(4)]
        observed = set()
        complete = Event()

        def dashboard(profile_id):
            observed.add(profile_id)
            if len(observed) == 3:
                complete.set()

        application = SimpleNamespace(profiles=lambda: profiles, monitor_profile=dashboard)
        with ConnectedMonitor(application, interval=0.01, workers=1):
            self.assertTrue(complete.wait(timeout=2))
        self.assertEqual(observed, {"0", "1", "2"})

    def test_heartbeat_expires_and_is_scoped_to_profile_revision(self):
        profile = {"id": "account", "revision": 1, "connection_configured": True}
        blockers = [{"code": "execution_worker_unavailable", "message": "Execution worker unavailable."}]
        monitor = ConnectedMonitor(SimpleNamespace(
            monitor_profile=lambda _: {"execution_readiness": {"blockers": blockers}},
        ))
        self.assertEqual(monitor.heartbeat(profile)["status"], "stopped")
        with patch.object(monitor.thread, "is_alive", return_value=True):
            self.assertEqual(monitor.heartbeat(profile)["status"], "starting")
            with patch("quant_engine.monitor.monotonic", return_value=100):
                monitor._observe(profile)
                self.assertEqual(monitor.heartbeat(profile)["status"], "ok")
                self.assertEqual(monitor.heartbeat(profile)["execution_blockers"], blockers)
                self.assertEqual(monitor.heartbeat({**profile, "revision": 2})["status"], "starting")
            with patch("quant_engine.monitor.monotonic", return_value=146):
                self.assertEqual(monitor.heartbeat(profile)["status"], "stale")
                self.assertEqual(monitor.heartbeat(profile)["execution_blockers"], [])
