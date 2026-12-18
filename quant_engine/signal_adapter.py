"""Versioned boundary for the bundled research portfolio."""

import hashlib
from math import isclose, isfinite

import pandas as pd

import trading_portfolio as alpha

from .artifacts import BUNDLED_SHA256
from .market import BAR_FIELDS, utc_minute


MANIFEST = {
    "schema": 1,
    "runtime": "legacy-frozen-v1",
    "artifact_sha256": BUNDLED_SHA256,
    "entrypoint": "portfolio_entrypoint",
    "instrument": "US100",
    "instrument_mapping_requires_verification": True,
    "dataset_sha256": alpha.RESEARCH_ENVIRONMENT["dataset"],
    "source_timezone": alpha.ACCOUNT_CONFIG["source_timezone"],
    "warmup_origin_utc": alpha.RESEARCH_ENVIRONMENT["boundaries_utc"]["data_start"],
    "decision_clock": "observed_m1_open_utc",
    "signal_expiry_seconds": 60,
    "fields": BAR_FIELDS,
    "spread_unit": "broker_points",
    "research_price_point": alpha.ACCOUNT_CONFIG["point_size"],
    "history_mode": "full",
    "gap_policy": "feed_calendar_required_for_connected_mode",
    "budget_linear": True,
    "max_gross_target": 1.0,
    "verification": alpha.VERIFICATION,
}


def history_fingerprint(bars: pd.DataFrame) -> str:
    digest = hashlib.sha256()
    digest.update(bars.index.as_unit("ns").asi8.astype("<i8").tobytes())
    digest.update(bars.loc[:, list(BAR_FIELDS)].to_numpy(dtype="<f8").tobytes())
    return digest.hexdigest()


def calculate_signal(bars: pd.DataFrame, stamp: pd.Timestamp, *, budget: float, account_id: str,
                     allocation_id: str, revision: int, sequence: int, feed_hash: str) -> dict:
    result = alpha.portfolio_entrypoint(bars, as_of_open=stamp, allocated_equity=budget)
    net, gross = result["net_target"], result["gross_target"]
    notional, actual_budget = result["target_notional"], result["allocated_equity"]
    if (
        utc_minute(result["open_utc"]) != stamp
        or not all(isfinite(value) for value in (net, gross, notional, actual_budget))
        or actual_budget != budget or not -1e-12 <= gross <= MANIFEST["max_gross_target"] + 1e-12
        or abs(net) > gross + 1e-12 or not isclose(notional, budget * net, rel_tol=1e-12, abs_tol=1e-10)
    ):
        raise ValueError("Frozen signal output does not satisfy the portfolio contract")
    identity = f"{account_id}:{allocation_id}:{sequence}:{revision}:{feed_hash}:{BUNDLED_SHA256}"
    expiry = stamp + pd.Timedelta(seconds=MANIFEST["signal_expiry_seconds"])
    return {
        **result, "open_utc": stamp.isoformat(),
        "target_id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "account_id": account_id, "allocation_id": allocation_id, "sequence": sequence,
        "config_revision": revision, "feed_sha256": feed_hash, "artifact_sha256": BUNDLED_SHA256,
        "expires_at": expiry.isoformat(), "runtime": MANIFEST["runtime"],
    }
