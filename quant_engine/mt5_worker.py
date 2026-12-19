"""Isolated, bounded calls into a configured MT5 terminal."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import errno
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
from queue import Empty, Queue
import site
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic, sleep

from .mt5_adapter import MT5HistoryMissing, MT5HistoryUnavailable, MT5Profile, MT5Reader, MT5Unavailable, probe_account
from .mt5_execution import send_market_order
from .mt5_usage import TRACE_PREFIX, MeasuredMT5, account_key


_LOCK_WAIT = 4.0
_LOCK_RETRY_INTERVAL = 0.05
_BUSY_EXIT_CODE = 2
_HISTORY_MISSING_EXIT_CODE = 3
_HISTORY_UNAVAILABLE_EXIT_CODE = 4


class MT5Busy(MT5Unavailable):
    pass


class _ObserverTransportError(MT5Unavailable):
    pass


@contextmanager
def _hold_lock(path, deadline):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)

            def acquire():
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        while True:
            try:
                acquire()
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise MT5Busy("MT5 terminal is busy with another operation") from exc
                sleep(min(remaining, _LOCK_RETRY_INTERVAL))
            else:
                break
        yield


def _lease(directory, keys, stack):
    directory.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + _LOCK_WAIT
    for key in sorted(keys):
        name = hashlib.sha256(key.encode()).hexdigest() + ".lock"
        stack.enter_context(_hold_lock(directory / name, deadline))


def _profile_keys(profile):
    return [
        "terminal:" + profile.terminal_path.casefold(), "data:" + (profile.data_path or "").casefold(),
        f"login:{profile.server.casefold()}:{profile.login}",
    ]


def _handle(data):
    directory = Path(data["locks"])
    def measured_api():
        return MeasuredMT5(import_module("MetaTrader5")) if data.get("measure") else None

    if data["operation"] == "probe":
        terminal = data["terminal_path"]
        with ExitStack() as stack:
            _lease(directory, ["terminal:" + terminal.casefold()], stack)
            api = measured_api()
            return probe_account(terminal, api=api) if api is not None else probe_account(terminal)
    profile = MT5Profile(**data["profile"])
    with ExitStack() as stack:
        _lease(directory, _profile_keys(profile), stack)
        api = measured_api()
        reader = MT5Reader(profile, api=api) if api is not None else MT5Reader(profile)
        if data["operation"] == "account":
            return reader.account()
        if data["operation"] == "dashboard":
            return reader.dashboard()
        if data["operation"] == "account_history":
            return reader.account_history()
        if data["operation"] == "instrument":
            return reader.instrument(*data["args"])
        if data["operation"] == "trade":
            return send_market_order(reader, data["args"][0])
        if data["operation"] == "history":
            frame = reader.history_m1(*data["args"])
            return {
                "index": frame.index.as_unit("ns").asi8.tolist(),
                "columns": list(frame.columns),
                "data": frame.to_numpy().tolist(),
            }
        raise ValueError("Unsupported terminal operation")


def _run_worker(payload, timeout, *, usage=None, scope=""):
    trace = None
    try:
        if usage is not None:
            payload = {**payload, "measure": True}
        result = subprocess.run(
            [sys.executable, "-m", "quant_engine.mt5_worker"],
            input=json.dumps(payload).encode(), capture_output=True, timeout=timeout,
            cwd=Path(__file__).resolve().parent.parent,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        trace = result.stderr
        if result.returncode == _BUSY_EXIT_CODE:
            raise MT5Busy("MT5 terminal is busy with another operation")
        if result.returncode == _HISTORY_MISSING_EXIT_CODE:
            first_available = json.loads(result.stdout) if result.stdout else None
            raise MT5HistoryMissing(first_available_utc=first_available)
        if result.returncode == _HISTORY_UNAVAILABLE_EXIT_CODE:
            detail = json.loads(result.stdout) if result.stdout else ""
            raise MT5HistoryUnavailable(detail)
        result.check_returncode()
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        trace = exc.stderr
        raise MT5Unavailable("The MT5 terminal operation failed or timed out") from exc
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise MT5Unavailable("The MT5 terminal operation failed or timed out") from exc
    finally:
        if usage is not None and trace:
            usage.collect(scope, payload["operation"], trace)


def probe_terminal(terminal_path, locks, *, usage=None):
    return _run_worker({"operation": "probe", "terminal_path": terminal_path,
                        "locks": str(Path(locks).resolve())}, 12, usage=usage)


class ProcessMT5Reader:
    def __init__(self, profile: MT5Profile, locks, *, usage=None):
        self.profile = profile
        self.locks = str(Path(locks).resolve())
        self.usage = usage

    def _run(self, operation, args=(), *, timeout):
        payload = {
            "operation": operation, "args": args, "profile": asdict(self.profile), "locks": self.locks,
        }
        if self.usage is None:
            return _run_worker(payload, timeout)
        return _run_worker(payload, timeout, usage=self.usage, scope=account_key(self.profile.server, self.profile.login))

    def account(self):
        return self._run("account", timeout=12)

    def dashboard(self):
        return self._run("dashboard", timeout=15)

    def account_history(self):
        return self._run("account_history", timeout=25)

    def trade(self, intent):
        return self._run("trade", (intent,), timeout=25)

    def instrument(self, symbol):
        return self._run("instrument", (symbol,), timeout=12)

    def history_m1(self, symbol, start, end):
        import pandas as pd

        from .market import completed_m1_range

        completed_m1_range(start, end)
        data = self._run("history", (symbol, start, end), timeout=45)
        index = pd.to_datetime(data["index"], unit="ns", utc=True)
        return pd.DataFrame(data["data"], index=index, columns=data["columns"], dtype=float)


class _ObservationSession(MT5Reader):
    """An observation-only terminal binding owned by one worker process."""

    def __init__(self, profile, api):
        super().__init__(profile, api)
        self.connected = False

    @contextmanager
    def _session(self):
        try:
            if not self.connected:
                if not self._api.initialize(self.profile.terminal_path, timeout=5000):
                    self._api.shutdown()
                    raise MT5Unavailable("Could not connect to the configured MT5 terminal")
                self.connected = True
            yield self._api
        except Exception:
            self.close()
            raise

    def close(self):
        if self.connected:
            self.connected = False
            self._api.shutdown()


def _observation_response(output, value):
    output.write(json.dumps(value, allow_nan=False).encode("ascii") + b"\n")
    output.flush()


def _serve_observer(source, output, *, api=None, watch_parent=False):
    config = json.loads(source.readline(64 * 1024))
    profile = MT5Profile(**config["profile"])
    if not profile.data_path:
        raise ValueError("A verified MT5 data directory is required")
    directory = Path(config["locks"])

    def trace(*values):
        try:
            output.write(TRACE_PREFIX + json.dumps(values).encode("ascii") + b"\n")
            output.flush()
        except OSError:
            pass

    measured = MeasuredMT5(api if api is not None else import_module("MetaTrader5"), trace=trace)
    reader = _ObservationSession(profile, measured)
    commands = Queue()
    finished = Event()

    def listen():
        for line in source:
            commands.put(line)
        commands.put(b"stop\n")
        if watch_parent and not finished.wait(6):
            os._exit(1)  # A terminated parent cannot leave an MT5 call running indefinitely.

    Thread(target=listen, name="mt5-observer-parent", daemon=True).start()
    try:
        while True:
            command = commands.get()
            try:
                with ExitStack() as stack:
                    _lease(directory, _profile_keys(profile), stack)
                    if command == b"stop\n":
                        reader.close()
                        _observation_response(output, {"status": "stopped"})
                        return
                    if command != b"dashboard\n":
                        raise ValueError("Observation workers accept dashboard reads only")
                    snapshot = reader.dashboard()
                _observation_response(output, {"status": "ok", "snapshot": snapshot})
            except MT5Busy:
                _observation_response(output, {"status": "busy"})
                if command == b"stop\n":
                    return
            except (MT5Unavailable, ValueError, OSError):
                _observation_response(output, {"status": "unavailable"})
                if command == b"stop\n":
                    return
    finally:
        finished.set()


class PersistentMT5Observer:
    """Supervise one read-only subprocess with bounded IPC waits and reconnect attempts."""

    def __init__(self, profile, locks, usage, *, command=None):
        self.profile = profile
        self.locks = str(Path(locks).resolve())
        self.usage = usage
        self.scope = account_key(profile.server, profile.login)
        self.command = command or [sys.executable, "-m", "quant_engine.mt5_worker", "--observe"]
        self._guard = Lock()
        self._process = None
        self._responses = None
        self._retry_at = 0.0
        self._failures = 0

    def _start(self):
        process = subprocess.Popen(
            self.command, cwd=Path(__file__).resolve().parent.parent, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        responses = Queue()
        self._process, self._responses = process, responses

        def listen():
            try:
                for line in process.stdout:
                    responses.put(line)
            except OSError:
                pass
            finally:
                responses.put(None)

        Thread(target=listen, name="mt5-observer-result", daemon=True).start()
        data = {"profile": asdict(self.profile), "locks": self.locks}
        process.stdin.write(json.dumps(data).encode("ascii") + b"\n")
        process.stdin.flush()

    def _exchange(self, command, timeout):
        trace = []
        expires = monotonic() + timeout
        try:
            self._process.stdin.write(command + b"\n")
            self._process.stdin.flush()
            if command == b"stop":
                self._process.stdin.close()
            while True:
                line = self._responses.get(timeout=max(0, expires - monotonic()))
                if line is None:
                    raise _ObserverTransportError("MT5 observation worker exited")
                if not line.startswith(TRACE_PREFIX):
                    return json.loads(line)
                trace.append(line)
        except (Empty, OSError, ValueError) as exc:
            raise _ObserverTransportError("MT5 observation worker failed or timed out") from exc
        finally:
            self.usage.collect(self.scope, "dashboard" if command == b"dashboard" else "monitor_stop", b"".join(trace))

    def _terminate(self):
        process, self._process = self._process, None
        if process is None:
            return
        self._responses = None
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                if process.poll() is None:
                    raise
        process.wait(timeout=2)
        process.stdin.close()
        process.stdout.close()

    def dashboard(self):
        with self._guard:
            if monotonic() < self._retry_at:
                raise MT5Unavailable("MT5 observation reconnect is in backoff")
            exited = self._process is not None and self._process.poll() is not None
            if self._failures or exited:
                self.usage.event(self.scope, "dashboard", "reconnect_attempt")
            try:
                if self._process is None or exited:
                    self._terminate()
                    self._start()
                response = self._exchange(b"dashboard", 15)
                if response["status"] == "busy":
                    raise MT5Busy("MT5 terminal is busy with another operation")
                if response["status"] != "ok":
                    raise MT5Unavailable("MT5 dashboard observation failed")
            except MT5Busy:
                raise
            except (MT5Unavailable, OSError, KeyError) as exc:
                if isinstance(exc, (OSError, KeyError, _ObserverTransportError)):
                    self._terminate()
                    self.usage.incomplete = True
                self._failures += 1
                self._retry_at = monotonic() + min(60, 2 ** min(self._failures, 6))
                raise MT5Unavailable("MT5 dashboard observation failed") from exc
            self._failures = 0
            return response["snapshot"]

    def close(self):
        with self._guard:
            if self._process is None:
                return
            try:
                if self._process.poll() is None:
                    self._exchange(b"stop", 5)
                    self._process.wait(timeout=2)
            except (MT5Unavailable, subprocess.TimeoutExpired):
                pass
            finally:
                self._terminate()


if __name__ == "__main__":
    user_packages = site.getusersitepackages()
    if user_packages not in sys.path and os.name == "nt":
        sys.path.append(user_packages)
    try:
        if sys.argv[1:] == ["--observe"]:
            _serve_observer(sys.stdin.buffer, sys.stdout.buffer, watch_parent=True)
        else:
            response = _handle(json.loads(sys.stdin.buffer.read(64 * 1024)))
            sys.stdout.buffer.write(json.dumps(response, allow_nan=False).encode())
    except MT5Busy:
        raise SystemExit(_BUSY_EXIT_CODE)
    except MT5HistoryMissing as exc:
        sys.stdout.buffer.write(json.dumps(exc.first_available_utc).encode())
        raise SystemExit(_HISTORY_MISSING_EXIT_CODE)
    except MT5HistoryUnavailable as exc:
        sys.stdout.buffer.write(json.dumps(exc.detail).encode())
        raise SystemExit(_HISTORY_UNAVAILABLE_EXIT_CODE)
    except (ValueError, MT5Unavailable, OSError, KeyError, ImportError):
        raise SystemExit(1)
