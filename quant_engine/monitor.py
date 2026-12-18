"""Observe approved MT5 profiles on a bounded schedule while the service runs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
from threading import Event, Lock, Thread
from time import monotonic

from .mt5_adapter import MT5Unavailable
from .mt5_worker import MT5Busy


LOG = logging.getLogger(__name__)


class ConnectedMonitor:
    def __init__(self, application, *, interval=15.0, workers=4, persistent=False):
        self.application = application
        self.interval = interval
        self.workers = workers
        self.persistent = persistent
        self._observers = {}
        self.next_profile = 0
        self.stopped = Event()
        self.thread = Thread(target=self._run, name="mt5-monitor", daemon=True)
        self._checks = {}
        self._check_lock = Lock()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        self.thread.join(timeout=16)

    def _run(self):
        pending = {}
        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="mt5-observe") as pool:
            try:
                while not self.stopped.is_set():
                    self._schedule(pool, pending)
                    self.stopped.wait(self.interval)
            finally:
                for _, observer in self._observers.values():
                    pool.submit(observer.close)

    def heartbeat(self, profile):
        if not profile["connection_configured"]:
            return {"status": "not_configured", "checked_at": None}
        if self.stopped.is_set() or not self.thread.is_alive():
            return {"status": "stopped", "checked_at": None}
        with self._check_lock:
            checked = self._checks.get(profile["id"])
        if not checked or checked[0] != profile["revision"]:
            return {"status": "starting", "checked_at": None}
        _, ended, stamp, status, blockers, runtime = checked
        if monotonic() - ended > max(45, self.interval * 3):
            status = "stale"
        result = {"status": status, "checked_at": stamp, "execution_blockers": blockers if status == "ok" else []}
        if status == "ok" and runtime is not None:
            result["portfolio_runtime"] = runtime
        return result

    def _observe(self, profile, observer=None):
        status = "error"
        blockers = []
        runtime = None
        try:
            if observer is None:
                snapshot = self.application.monitor_profile(profile["id"])
            else:
                snapshot = self.application.monitor_profile(profile["id"], observer=observer)
            if snapshot is not None:
                blockers = snapshot["execution_readiness"]["blockers"]
                runtime = snapshot.get("portfolio_runtime")
        except MT5Busy:
            status = "busy"
            raise
        else:
            status = "ok"
        finally:
            stamp = datetime.now(timezone.utc).isoformat()
            with self._check_lock:
                self._checks[profile["id"]] = (profile["revision"], monotonic(), stamp, status, blockers, runtime)

    def _schedule(self, pool, pending):
        for profile_id, future in list(pending.items()):
            if not future.done():
                continue
            del pending[profile_id]
            try:
                future.result()
            except MT5Unavailable:
                LOG.debug("Configured terminal unavailable: %s", profile_id)
            except Exception:
                LOG.exception("MT5 observation failed: %s", profile_id)
        try:
            profiles = self.application.profiles()
        except Exception:
            LOG.exception("MT5 profile list unavailable")
            return
        profiles = [profile for profile in profiles if profile["connection_configured"]]
        revisions = {profile["id"]: profile["revision"] for profile in profiles}
        for profile_id, (revision, observer) in list(self._observers.items()):
            if profile_id not in pending and revisions.get(profile_id) != revision:
                del self._observers[profile_id]
                pool.submit(observer.close)
        if not profiles:
            return
        start = self.next_profile % len(profiles)
        for offset, profile in enumerate(profiles[start:] + profiles[:start]):
            if len(pending) >= self.workers:
                break
            if profile["id"] not in pending:
                observer = None
                if self.persistent:
                    current = self._observers.get(profile["id"])
                    if current is None:
                        current = profile["revision"], self.application.start_mt5_observer(profile)
                        self._observers[profile["id"]] = current
                    observer = current[1]
                pending[profile["id"]] = pool.submit(self._observe, profile, observer)
                self.next_profile = start + offset + 1
