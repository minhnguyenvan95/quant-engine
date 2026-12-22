from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .error_logs import SCHEMA as ERROR_LOG_SCHEMA, install_error_capture
from .error_logs import install_manual_sample_error_capture


SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolios (
    sha256 TEXT PRIMARY KEY,
    portfolio_id TEXT NOT NULL,
    metadata TEXT NOT NULL,
    source BLOB NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS manual_portfolio_sample (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    preview TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_sample_submissions (
    id TEXT PRIMARY KEY,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_portfolio_ignored_signals (
    account_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    signal_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (account_id, allocation_id)
);
CREATE TABLE IF NOT EXISTS simulation_accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    initial_equity REAL NOT NULL,
    instrument TEXT NOT NULL,
    risk_policy TEXT NOT NULL,
    runtime TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS allocations (
    account_id TEXT NOT NULL REFERENCES simulation_accounts(id),
    sha256 TEXT NOT NULL REFERENCES portfolios(sha256),
    seed_budget REAL NOT NULL,
    enabled INTEGER NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, sha256)
);
CREATE TABLE IF NOT EXISTS investment_accounts (
    allocation_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    initial_minor INTEGER NOT NULL,
    funded_minor INTEGER NOT NULL,
    realized_minor INTEGER NOT NULL DEFAULT 0,
    virtual_lots TEXT NOT NULL DEFAULT '0',
    entry_price TEXT NOT NULL DEFAULT '0',
    UNIQUE (account_id, sha256),
    FOREIGN KEY (account_id, sha256) REFERENCES allocations(account_id, sha256)
);
CREATE TABLE IF NOT EXISTS investment_events (
    event_id TEXT PRIMARY KEY,
    allocation_id TEXT NOT NULL REFERENCES investment_accounts(allocation_id),
    event_type TEXT NOT NULL CHECK (event_type IN ('initial', 'funding', 'pnl')),
    amount_minor INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS simulation_opens (
    account_id TEXT NOT NULL REFERENCES simulation_accounts(id),
    open_utc TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    PRIMARY KEY (account_id, open_utc)
);
CREATE TABLE IF NOT EXISTS simulation_fills (
    account_id TEXT NOT NULL,
    open_utc TEXT NOT NULL,
    leg INTEGER NOT NULL,
    fill TEXT NOT NULL,
    PRIMARY KEY (account_id, open_utc, leg),
    FOREIGN KEY (account_id, open_utc) REFERENCES simulation_opens(account_id, open_utc)
);
CREATE TABLE IF NOT EXISTS mt5_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    terminal_path TEXT NOT NULL COLLATE NOCASE UNIQUE,
    login INTEGER NOT NULL,
    server TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS protection_state (
    account_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_intents (
    intent_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    ticket TEXT NOT NULL,
    volume TEXT NOT NULL,
    state TEXT NOT NULL,
    prepared_at TEXT NOT NULL,
    revision INTEGER NOT NULL,
    evidence TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS broker_intents_unresolved
    ON broker_intents(account_id, symbol) WHERE state IN ('PREPARED', 'UNKNOWN');
CREATE TABLE IF NOT EXISTS live_portfolio_deals (
    account_id TEXT NOT NULL,
    ticket TEXT NOT NULL,
    position_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    opening TEXT,
    PRIMARY KEY (account_id, ticket)
);
CREATE TABLE IF NOT EXISTS live_portfolio_coverage (
    account_id TEXT PRIMARY KEY,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_net_books (
    account_id TEXT PRIMARY KEY,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_net_events (
    account_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    intent_id TEXT,
    evidence TEXT NOT NULL,
    PRIMARY KEY (account_id, event_id)
);
CREATE INDEX IF NOT EXISTS live_net_events_intent ON live_net_events(account_id, intent_id);
CREATE TABLE IF NOT EXISTS portfolio_samples (
    account_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    binding TEXT NOT NULL,
    open_utc TEXT NOT NULL,
    net_target REAL,
    price REAL,
    profit_at TEXT,
    net_profit REAL,
    equity REAL,
    PRIMARY KEY (account_id, allocation_id, binding, open_utc)
);
CREATE INDEX IF NOT EXISTS portfolio_samples_signal ON portfolio_samples(account_id, allocation_id, binding, open_utc)
    WHERE net_target IS NOT NULL;
CREATE INDEX IF NOT EXISTS portfolio_samples_equity ON portfolio_samples(account_id, allocation_id, binding, open_utc)
    WHERE equity IS NOT NULL;
CREATE TABLE IF NOT EXISTS trading_blackouts (
    id INTEGER PRIMARY KEY,
    event_utc TEXT NOT NULL,
    before_minutes INTEGER NOT NULL,
    after_minutes INTEGER NOT NULL,
    label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trading_blackout_mode (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS protection_events (
    event_id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_audit (
    entity_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (entity_id, revision)
);
CREATE TABLE IF NOT EXISTS profile_health (
    profile_id TEXT PRIMARY KEY,
    profile_revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mt5_monitor_snapshots (
    profile_id TEXT PRIMARY KEY,
    profile_revision INTEGER NOT NULL,
    settings_revision INTEGER,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL,
    snapshot TEXT
);
"""


class Storage:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=15)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA + ERROR_LOG_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            if "revision" not in {row[1] for row in connection.execute("PRAGMA table_info(simulation_accounts)")}:
                connection.execute("ALTER TABLE simulation_accounts ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "deleted_at" not in {row[1] for row in connection.execute("PRAGMA table_info(portfolios)")}:
                connection.execute("ALTER TABLE portfolios ADD COLUMN deleted_at TEXT")
            if "archived" not in {row[1] for row in connection.execute("PRAGMA table_info(allocations)")}:
                connection.execute("ALTER TABLE allocations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version < 8:
                install_error_capture(connection, recover=version < 6)
                install_manual_sample_error_capture(connection, recover=version < 7)
                connection.execute("PRAGMA user_version = 8")
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def connect(self, *, write: bool = False):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
