from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_engine.monitor import ConnectedMonitor


class ConnectedMonitorTests(unittest.TestCase):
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
