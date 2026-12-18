"""Attach a checked MT5 M1 archive to an immutable live portfolio revision."""

from dataclasses import dataclass
import hashlib
from functools import lru_cache
from hashlib import file_digest
import json
from pathlib import Path
from shutil import copyfileobj
from uuid import uuid4

import numpy as np
import pandas as pd

import trading_portfolio as alpha

from .market import BAR_FIELDS, utc_minute, validate_m1
from .mt5_execution import TradeBlocked
from .mt5_clock import FTMO_MARKET_CLOCK, broker_label, utc_from_label


SYMBOL = "US100.cash"
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MINUTE = pd.Timedelta(minutes=1)
CONTRACT_FIELDS = ("point", "trade_tick_size", "trade_contract_size", "volume_min", "volume_max", "volume_step",
                   "trade_tick_value_profit", "trade_tick_value_loss", "currency_profit", "trade_calc_mode")


def portfolio_feed(mapping, sha256):
    if mapping.get("portfolio_sha") == sha256 and mapping.get("feed_verified") is True:
        return mapping
    feed = (mapping.get("portfolio_feeds") or {}).get(sha256)
    return feed if feed and feed.get("feed_verified") is True else None


def contract_snapshot(observed):
    contract = observed["contract"]
    if not observed["contract_observed"] or observed["symbol"] != SYMBOL:
        raise TradeBlocked("The MT5 instrument could not be verified as US100.cash.")
    try:
        quote_value = float(contract["trade_contract_size"]) * float(contract["trade_tick_size"])
        linear = contract["currency_profit"] == "USD" and all(
            np.isclose(float(contract[key]), quote_value, rtol=1e-7, atol=1e-12)
            for key in ("trade_tick_value_profit", "trade_tick_value_loss")
        )
        result = {key: contract[key] for key in CONTRACT_FIELDS}
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise TradeBlocked("MT5 did not return usable USD contract economics.") from exc
    if not linear:
        raise TradeBlocked("The live contract needs a verified linear USD tick value.")
    return result


def compare_overlap(expected, observed):
    if (len(expected) < 20 or not expected.index.equals(observed.index)
            or not np.allclose(expected.loc[:, list(BAR_FIELDS)].to_numpy(),
                               observed.loc[:, list(BAR_FIELDS)].to_numpy(), rtol=0, atol=1e-8)):
        raise TradeBlocked("The archive overlap does not match completed M1 bars from this MT5 account.")


def archive_digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def publish_archive(source, directory, digest):
    """Publish from the archive directory so the file inherits that directory's ACL."""
    temporary = directory / f".{uuid4().hex}.tmp"
    try:
        with source.open("rb") as incoming, temporary.open("xb") as outgoing:
            copyfileobj(incoming, outgoing, length=1024 * 1024)
        temporary.replace(directory / (digest + ".tsv"))
    finally:
        temporary.unlink(missing_ok=True)


def dataset_fingerprint(digest, source_timezone):
    identity = {"file_sha256": digest, "source_timezone": source_timezone}
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def match_broker_clock(overlap, reader, *, ftmo=False):
    start, end = overlap.index[0], overlap.index[-1] + MINUTE
    clocks = (None, FTMO_MARKET_CLOCK) if ftmo else (None,)
    bounds = [(clock, broker_label(start, clock), broker_label(end, clock)) for clock in clocks]
    raw = reader.history_m1(
        SYMBOL, min(first for _, first, _ in bounds).isoformat(), max(last for _, _, last in bounds).isoformat(),
    )
    matched = []
    for clock, first, last in bounds:
        try:
            sample = raw.loc[(raw.index >= first) & (raw.index < last)]
            sample = sample.set_axis(sample.index.map(lambda stamp: utc_from_label(stamp, clock)))
            compare_overlap(overlap, sample)
        except ValueError:
            continue
        matched.append(clock)
    if len(matched) != 1:
        raise TradeBlocked("The archive does not uniquely match this MT5 account's completed M1 feed and clock.")
    return matched[0]


def load_archive(path, metadata, *, require_recent=True):
    environment = metadata.get("RESEARCH_ENVIRONMENT") or {}
    boundaries = environment.get("boundaries_utc") or {}
    config = metadata.get("ACCOUNT_CONFIG") or {}
    try:
        start = utc_minute(boundaries["data_start"])
        end = utc_minute(boundaries["data_end"])
        archive = validate_m1(alpha.load_mt5(path, source_timezone=config["source_timezone"]))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        raise TradeBlocked("Use a complete MT5 M1 tab-separated archive in the portfolio's source timezone.") from exc
    if archive.index[0] != start or end not in archive.index:
        raise TradeBlocked(f"The archive must start at {start.isoformat()} and include {end.isoformat()}.")
    periods = (metadata.get("VERIFICATION") or {}).get("periods") or []
    counts = [item["bars"] for item in periods if isinstance(item, dict) and type(item.get("bars")) is int]
    if counts and len(archive.loc[:end]) < max(counts):
        raise TradeBlocked("The archive contains fewer bars than the frozen portfolio verification period.")
    now = pd.Timestamp.now(tz="UTC").floor("min")
    if archive.index[-1] >= now or (require_recent and now - archive.index[-1] > pd.Timedelta(days=7)):
        raise TradeBlocked("Supply completed bars through the recent MT5 session to verify the live overlap.")
    return archive


@lru_cache(maxsize=4)
def _stored_archive(path: Path, digest: str, metadata_json: str):
    try:
        if archive_digest(path) != digest:
            raise TradeBlocked("The attached M1 archive has changed.")
        return load_archive(path, json.loads(metadata_json), require_recent=False)
    except PermissionError as exc:
        raise TradeBlocked("The live worker cannot read the verified M1 archive. Check its file permissions.") from exc


@dataclass
class LiveFeed:
    archive: pd.DataFrame
    tail: pd.DataFrame | None = None

    @classmethod
    def open(cls, directory, mapping, metadata_json):
        digest = mapping["archive_digest"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise TradeBlocked("Attach a verified M1 archive before live execution.")
        return cls(_stored_archive(directory / (digest + ".tsv"), digest, metadata_json))

    def completed(self, reader, stamp, reviewed_start):
        # Retain the broker overlap so corrections cannot silently change an already processed minute.
        base = self.archive if self.tail is None else self.tail
        overlap = base.iloc[-30:]
        broker = reader.history_m1(SYMBOL, overlap.index[0].isoformat(), stamp.isoformat())
        cutoff = overlap.index[-1]
        compare_overlap(overlap, broker.loc[:cutoff])
        if broker.index[-1] != stamp - MINUTE:
            raise TradeBlocked("MT5 has not published the latest completed M1 candle.")
        previous = base if self.tail is not None else self.archive.iloc[0:0]
        self.tail = pd.concat([previous.loc[previous.index < overlap.index[0]], broker])
        appended = self.tail.loc[self.tail.index > self.archive.index[-1]]
        frame = pd.concat([self.archive, appended])
        session_start = max(pd.Timestamp(reviewed_start).ceil("min"), self.archive.index[-1] + MINUTE)
        if session_start < stamp:
            recent = frame.loc[session_start:stamp - MINUTE]
            if len(recent) != int((stamp - session_start) / MINUTE):
                raise TradeBlocked("An M1 candle is missing within the reviewed execution window.")
        return frame
