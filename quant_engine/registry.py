"""Storage and execution identity for immutable portfolio revisions."""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path

from .artifacts import BUNDLED_PATH, BUNDLED_SHA256, MAX_SOURCE_BYTES, PortfolioArtifact, read_artifact
from .frozen_signals import load_frozen_signals, supports_frozen_signals
from .simulator import InstalledReplay
from .storage import Storage


REPLAY_PORTFOLIOS = Path(__file__).with_name("replay_portfolios")


class PortfolioRegistry:
    def __init__(self, storage: Storage):
        self.storage = storage
        # Only deployed replay modules can run Python. Uploads stay in the artifact store.
        self._installed_replays = {
            hashlib.sha256(path.read_bytes()).hexdigest(): path.stem
            for path in REPLAY_PORTFOLIOS.glob("*.py")
            if path.is_file() and path.stem.isidentifier() and not path.stem.startswith("_")
        }
        source = BUNDLED_PATH.read_bytes()
        if hashlib.sha256(source).hexdigest() != BUNDLED_SHA256:
            raise RuntimeError("Bundled frozen strategy failed its integrity check")
        artifact = read_artifact(source)
        with self.storage.connect(write=True) as connection:
            self._store(connection, artifact, source, restore=False)

    def register(self, source: bytes, *, trusted_seed: bool = False) -> dict:
        if trusted_seed:
            if hashlib.sha256(source).hexdigest() != BUNDLED_SHA256:
                raise ValueError("Invalid bundled source")
            artifact = read_artifact(source)
        else:
            artifact = self._inspect_upload(source)
        with self.storage.connect(write=True) as connection:
            self._store(connection, artifact, source)
        return self.get(artifact.sha256)

    @staticmethod
    def _store(connection, artifact, source, *, restore=True):
        payload = json.dumps(artifact.metadata, ensure_ascii=False, allow_nan=False)
        connection.execute(
            "INSERT INTO portfolios (sha256, portfolio_id, metadata, source) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (sha256) DO UPDATE SET metadata=excluded.metadata, deleted_at=NULL"
            " WHERE portfolios.deleted_at IS NULL OR ?",
            (artifact.sha256, artifact.portfolio_id, payload, source, restore),
        )

    @staticmethod
    def _inspect_upload(source: bytes) -> PortfolioArtifact:
        if not 0 < len(source) <= MAX_SOURCE_BYTES:
            raise ValueError("Invalid portfolio source size")
        try:
            result = subprocess.run(
                [sys.executable, "-m", "quant_engine.artifact_worker"],
                input=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, check=True,
                cwd=BUNDLED_PATH.parent,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            metadata = json.loads(result.stdout)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            raise ValueError("Portfolio metadata could not be validated") from exc
        return PortfolioArtifact(metadata["FROZEN_PLAN"]["id"], hashlib.sha256(source).hexdigest(), metadata)

    def _record(self, row) -> dict:
        signal_compatible = supports_frozen_signals(row["source"])
        return {
            "sha256": row["sha256"],
            "portfolio_id": row["portfolio_id"],
            "metadata": json.loads(row["metadata"]),
            "imported_at": row["imported_at"],
            "executable": row["sha256"] == BUNDLED_SHA256,
            "signal_compatible": signal_compatible,
            "replay_compatible": signal_compatible or row["sha256"] in self._installed_replays,
        }

    def get(self, sha256: str) -> dict:
        with self.storage.connect() as connection:
            row = connection.execute(
                "SELECT sha256, portfolio_id, metadata, imported_at, source FROM portfolios WHERE sha256 = ? AND deleted_at IS NULL",
                (sha256,),
            ).fetchone()
        if row is None:
            raise KeyError("Unknown portfolio revision")
        return self._record(row)

    def list(self) -> list[dict]:
        with self.storage.connect() as connection:
            rows = connection.execute(
                "SELECT sha256, portfolio_id, metadata, imported_at, source FROM portfolios"
                " WHERE deleted_at IS NULL ORDER BY imported_at, sha256",
            ).fetchall()
        return [self._record(row) for row in rows]

    def _active_source(self, sha256: str) -> bytes:
        with self.storage.connect() as connection:
            row = connection.execute("SELECT source FROM portfolios WHERE sha256=? AND deleted_at IS NULL", (sha256,)).fetchone()
        if row is None:
            raise KeyError("Unknown portfolio revision")
        return row["source"]

    def signal_adapter(self, sha256: str):
        return load_frozen_signals(self._active_source(sha256))

    def replay_adapter(self, sha256: str):
        source = self._active_source(sha256)
        module_name = self._installed_replays.get(sha256)
        if module_name is None or supports_frozen_signals(source):
            return load_frozen_signals(source)
        module = import_module(f".replay_portfolios.{module_name}", __package__)
        return InstalledReplay(module.ACCOUNT_CONFIG, module.replay)

    def archive_source_timezone(self, sha256: str) -> str:
        # A verified archive can outlive the imported revision that established its timestamps.
        with self.storage.connect() as connection:
            row = connection.execute("SELECT metadata FROM portfolios WHERE sha256=?", (sha256,)).fetchone()
        if row is None:
            raise KeyError("Unknown archive verification revision")
        return json.loads(row["metadata"])["ACCOUNT_CONFIG"]["source_timezone"]

    def delete(self, sha256: str, *, connection=None) -> None:
        transaction = self.storage.connect(write=True) if connection is None else nullcontext(connection)
        with transaction as db:
            if not db.execute("SELECT 1 FROM portfolios WHERE sha256 = ?", (sha256,)).fetchone():
                raise KeyError("Unknown portfolio revision")
            db.execute("UPDATE portfolios SET deleted_at = CURRENT_TIMESTAMP WHERE sha256 = ? AND deleted_at IS NULL",
                       (sha256,))
            db.execute("UPDATE simulation_accounts SET revision = revision + 1 WHERE id IN"
                       " (SELECT account_id FROM allocations WHERE sha256 = ? AND archived = 0)", (sha256,))
            db.execute("UPDATE allocations SET enabled = 0, archived = 1 WHERE sha256 = ?", (sha256,))
