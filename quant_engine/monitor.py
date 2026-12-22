"""Observe approved MT5 profiles on a bounded schedule while the service runs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
from threading import Event, Lock, Thread
from time import monotonic, time

from .error_logs import ErrorLogs
from .mt5_adapter import MT5Unavailable
from .mt5_worker import MT5Busy


LOG = logging.getLogger(__name__)
_MONITOR_INTERVAL_SECONDS = 30.0
_M1_POLL_OFFSET_SECONDS = 5.0
_HEARTBEAT_MAX_AGE_SECONDS = 45


class MonitorSnapshots:
    """Publish process-independent dashboard snapshots with an expiring heartbeat."""

    def __init__(self, storage, *, persistent=False):
        self.storage = storage
        self.persistent = persistent

    def clear(self, profile_id=None):
        with self.storage.connect(write=True) as db:
            if profile_id is None:
                db.execute("DELETE FROM mt5_monitor_snapshots")
            else:
                db.execute("DELETE FROM mt5_monitor_snapshots WHERE profile_id=?", (profile_id,))

    def record(self, profile, status, *, settings_revision=None, snapshot=None, error=None):
        stamp = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(snapshot) if snapshot is not None else None
        with self.storage.connect(write=True) as db:
            reasons = {} if status == "ok" else {status: error or "Could not refresh the MT5 account."}
            ErrorLogs.update_blockers(db, "MT5 monitor", profile["id"], None, reasons)
            ErrorLogs.update_blockers(db, "MT5 worker heartbeat", profile["id"], None, {})
            db.execute("""INSERT INTO mt5_monitor_snapshots VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (profile_id) DO UPDATE SET
                    profile_revision=excluded.profile_revision, checked_at=excluded.checked_at, status=excluded.status,
                    settings_revision=CASE WHEN excluded.snapshot IS NULL AND excluded.profile_revision=profile_revision
                        THEN settings_revision ELSE excluded.settings_revision END,
                    snapshot=CASE WHEN excluded.snapshot IS NULL AND excluded.profile_revision=profile_revision
                        THEN snapshot ELSE excluded.snapshot END""",
                (profile["id"], profile["revision"], settings_revision, stamp, status, payload))

    def _record(self, profile):
        with self.storage.connect() as db:
            return db.execute("SELECT * FROM mt5_monitor_snapshots WHERE profile_id=? AND profile_revision=?",
                              (profile["id"], profile["revision"])).fetchone()

    def heartbeat(self, profile):
        if not profile["connection_configured"]:
            return {"status": "not_configured", "checked_at": None}
        row = self._record(profile)
        if row is None:
            return {"status": "starting", "checked_at": None}
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])).total_seconds()
        status = row["status"] if 0 <= age <= _HEARTBEAT_MAX_AGE_SECONDS else "stale"
        if status == "stale":
            with self.storage.connect(write=True) as db:
                unchanged = db.execute(
                    "SELECT 1 FROM mt5_monitor_snapshots WHERE profile_id=? AND profile_revision=? AND checked_at=?",
                    (profile["id"], profile["revision"], row["checked_at"]),
                ).fetchone()
                if unchanged:
                    ErrorLogs.update_blockers(db, "MT5 worker heartbeat", profile["id"], None, {
                        "stale": f"The MT5 worker has no fresh account check. Last check: {row['checked_at']}.",
                    })
        result = {"status": status, "checked_at": row["checked_at"]}
        if status == "ok" and row["snapshot"]:
            snapshot = json.loads(row["snapshot"])
            result.update(execution_blockers=snapshot["execution_readiness"]["blockers"],
                          portfolio_runtime=snapshot["portfolio_runtime"])
        return result

    def snapshot(self, profile, settings_revision):
        row = self._record(profile)
        if row and row["snapshot"] and row["settings_revision"] == settings_revision:
            return json.loads(row["snapshot"])
        return None


class ConnectedMonitor:
    def __init__(self, application, *, interval=_MONITOR_INTERVAL_SECONDS, workers=4, persistent=False, snapshots=None):
        self.application = application
        self.snapshots = snapshots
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
                while True:
                    # Start on :05 and :35 to calculate and read the M1 signal within the same minute.
                    delay = self.interval - (time() - _M1_POLL_OFFSET_SECONDS) % self.interval
                    if self.stopped.wait(delay):
                        break
                    self._schedule(pool, pending)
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
        if monotonic() - ended > _HEARTBEAT_MAX_AGE_SECONDS:
            status = "stale"
        result = {"status": status, "checked_at": stamp, "execution_blockers": blockers if status == "ok" else []}
        if status == "ok" and runtime is not None:
            result["portfolio_runtime"] = runtime
        return result

    def _observe(self, profile, observer=None):
        status = "error"
        error = None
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
        except MT5Busy as exc:
            status = "busy"
            error = str(exc) or "MT5 is busy. The order state could not be refreshed."
            raise
        except (MT5Unavailable, ValueError, OSError) as exc:
            error = str(exc) or "Could not refresh the MT5 account."
            raise
        except Exception as exc:
            error = f"MT5 observation failed ({type(exc).__name__}). See the worker log for details."
            raise
        else:
            status = "ok"
        finally:
            stamp = datetime.now(timezone.utc).isoformat()
            with self._check_lock:
                self._checks[profile["id"]] = (profile["revision"], monotonic(), stamp, status, blockers, runtime)
            if self.snapshots is not None and status != "ok":
                self.snapshots.record(profile, status, error=error)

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
