"""Versioned JSON configuration with serialized optimistic updates."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
from uuid import uuid4

from .engine import RevisionConflict
from .mt5_adapter import MT5Profile
from .risk import RiskPolicy


DEFAULT_GLOBAL = {
    "schema": 1, "revision": 1, "mode": "simulation",
    "risk": {"daily_loss_pct": 4.5, "day_timezone": "Europe/Prague"},
    "approved_terminals": [],
}


def windows_identity(value: str) -> str:
    path = PureWindowsPath(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected a canonical absolute Windows path")
    return str(path).casefold()


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(payload, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Configuration:
    def __init__(self, root, storage):
        self.root = Path(root).resolve()
        self.storage = storage
        with storage.connect(write=True):
            if not (self.root / "global.json").exists():
                _write(self.root / "global.json", DEFAULT_GLOBAL)

    @staticmethod
    def _read(path):
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if payload.get("schema") != 1 or type(payload.get("revision")) is not int:
            raise ValueError("Unsupported or invalid configuration schema")
        return payload

    def global_settings(self):
        payload = self._read(self.root / "global.json")
        if payload["mode"] == "read_only":  # Compatibility with saved workspace settings.
            payload["mode"] = "live"
        return self._validate_global(payload)

    @staticmethod
    def _validate_global(payload):
        if payload.get("mode") not in {"simulation", "live"} or not isinstance(payload.get("approved_terminals"), list):
            raise ValueError("Invalid global execution configuration")
        RiskPolicy(**payload["risk"])
        for path in payload["approved_terminals"]:
            windows_identity(path)
            if PureWindowsPath(path).name.lower() not in {"terminal.exe", "terminal64.exe"}:
                raise ValueError("Invalid approved MT5 terminal")
        return payload

    def write_global(self, payload, *, expected_revision):
        with self.storage.connect(write=True) as connection:
            previous = self.global_settings()
            if previous["revision"] != expected_revision:
                raise RevisionConflict("Global configuration has changed")
            value = self._validate_global({**payload, "schema": 1, "revision": expected_revision + 1})
            _write(self.root / "backups" / "global" / f"{expected_revision}.json", previous)
            _write(self.root / "global.json", value)
            connection.execute(
                "INSERT INTO config_audit (entity_id, revision, occurred_at) VALUES (?, ?, ?)",
                ("global", value["revision"], datetime.now(timezone.utc).isoformat()),
            )
        return value

    def profiles(self):
        return [self._read(path) for path in sorted((self.root / "profiles").glob("*.json"))]

    def profile(self, profile_id):
        if not isinstance(profile_id, str) or not re.fullmatch(r"[a-f0-9]{32}", profile_id):
            raise KeyError("Unknown profile")
        try:
            return self._read(self.root / "profiles" / (profile_id + ".json"))
        except FileNotFoundError as exc:
            raise KeyError("Unknown profile") from exc

    def write_profile(self, data, *, profile_id=None, expected_revision=None):
        profile_id = profile_id or uuid4().hex
        profile = MT5Profile(data["terminal_path"], data["login"], data["server"])
        name = data["name"].strip()
        if not name or len(name) > 80:
            raise ValueError("Invalid profile name")
        terminal = windows_identity(profile.terminal_path)
        data_path = data.get("data_path", "").strip()
        data_identity = windows_identity(data_path) if data_path else None
        currency = data.get("currency", "USD")
        mode = data.get("account_mode", "unknown")
        currency_digits = data.get("currency_digits", 2)
        if (
            not re.fullmatch(r"[A-Z]{3}", currency) or mode not in {"netting", "hedging", "unknown"}
            or type(currency_digits) is not int or not 0 <= currency_digits <= 8
        ):
            raise ValueError("Invalid account currency, precision or mode")
        with self.storage.connect(write=True) as connection:
            previous = next((row for row in self.profiles() if row["id"] == profile_id), None)
            revision = previous["revision"] if previous else 0
            if expected_revision is not None and expected_revision != revision:
                raise RevisionConflict("Profile configuration has changed")
            for row in self.profiles():
                if row["id"] != profile_id and (
                    windows_identity(row["terminal_path"]) == terminal
                    or (data_identity and row["data_path"] and windows_identity(row["data_path"]) == data_identity)
                    or (row["server"].casefold(), row["login"]) == (profile.server.casefold(), profile.login)
                ):
                    raise RevisionConflict("Terminal, data directory or login is already registered")
            payload = {
                "schema": 1, "revision": revision + 1, "id": profile_id, "name": name,
                "terminal_path": profile.terminal_path, "data_path": data_path, "login": profile.login,
                "server": profile.server, "currency": currency, "currency_digits": currency_digits,
                "account_mode": mode, "execution_mode": "live",
                "broker_trade_mode": data.get("broker_trade_mode", "unknown"),
                "program": data.get("program", "unverified"), "stage": data.get("stage", "unverified"),
                "original_capital": data.get("original_capital"), "risk_policy_version": 1,
                "program_terms": data.get("program_terms", {}),
                "mappings": data.get("mappings", {}), "allocations": data.get("allocations", []),
            }
            archived = {row["sha256"] for row in connection.execute(
                "SELECT sha256 FROM portfolios WHERE deleted_at IS NOT NULL")}
            if any(row.get("sha256") in archived for row in payload["allocations"]):
                raise RevisionConflict("The portfolio was deleted")
            self._save_profile(connection, payload, previous)
        return payload

    def _save_profile(self, connection, payload, previous):
        profile_id = payload["id"]
        if previous:
            _write(self.root / "backups" / profile_id / f"{previous['revision']}.json", previous)
        _write(self.root / "profiles" / (profile_id + ".json"), payload)
        connection.execute(
            "INSERT INTO config_audit (entity_id, revision, occurred_at) VALUES (?, ?, ?)",
            (profile_id, payload["revision"], datetime.now(timezone.utc).isoformat()),
        )

    def remove_portfolio_allocations(self, connection, sha256):
        for profile in self.profiles():
            existing = profile.get("allocations", [])
            remaining = [row for row in existing if row.get("sha256") != sha256]
            if len(remaining) != len(existing):
                self._save_profile(connection, {
                    **profile, "allocations": remaining, "revision": profile["revision"] + 1,
                }, profile)

    def get_approved_profile(self, profile_id):
        profile = self.profile(profile_id)
        if not self.terminal_is_approved(profile["terminal_path"], self.approved_terminal_paths()) or not profile["data_path"]:
            raise ValueError("Approve the local terminal path and configure its data directory before probing")
        return profile

    @staticmethod
    def terminal_is_approved(path, approved):
        return windows_identity(path) in approved

    def approved_terminal_paths(self):
        return {windows_identity(path) for path in self.global_settings()["approved_terminals"]}
