"""Read declarative signal graphs from compatible frozen exports."""

import ast
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from math import isfinite

import numpy as np
import pandas as pd

import trading_portfolio as alpha

from .artifacts import BUNDLED_PATH, METADATA_KEYS, _metadata_literal, read_artifact
from .market import utc_minute, validate_m1
from .replay_session import WeeklyClose, weekend_flat_mask


def _template(module):
    varying = METADATA_KEYS | {"EDGE_FUNCTIONS"}
    return [
        node for node in module.body
        if not (
            isinstance(node, ast.FunctionDef) and node.name.startswith("edge_")
            or isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id in varying
        )
    ]


def _ast_structure(value):
    if isinstance(value, ast.AST):
        # Python 3.12 introduced type_params. Empty lists describe the same syntax on older versions.
        fields = tuple((key, _ast_structure(field)) for key, field in ast.iter_fields(value)
                       if key != "type_params" or field)
        return type(value).__name__, fields
    if isinstance(value, list):
        return tuple(_ast_structure(item) for item in value)
    return value


def _template_digest(module):
    return sha256(repr(_ast_structure(_template(module))).encode("utf-8")).hexdigest()


# Exact AST of the exporter with broker-local weekly closes, independent of its portfolio graph and metadata.
_WEEKLY_TEMPLATE = "095313c5ad21af1e10f96f8a0fad8b65295415f9c7aeedb7048d896edfc1d666"


@lru_cache(maxsize=1)
def _installed_template():
    return _template_digest(ast.parse(BUNDLED_PATH.read_bytes()))


_EDGE_SIGNATURE = ast.dump(ast.parse("def edge(runtime): pass").body[0].args)


@dataclass(frozen=True)
class _Edge:
    kind: str
    definition: str | dict
    parents: tuple[str, ...] = ()
    minutes: int = 0


def _call(node, name, count):
    return (isinstance(node, ast.Call) and ast.unparse(node.func) == name
            and not node.keywords and len(node.args) == count)


def _edge(node, parents):
    if (node.decorator_list or node.returns is not None or getattr(node, "type_params", ())
            or ast.dump(node.args) != _EDGE_SIGNATURE or len(node.body) != 1
            or not isinstance(node.body[0], ast.Return)):
        raise ValueError("Unsupported frozen edge declaration")
    call = node.body[0].value
    if _call(call, "runtime.signal_state", 2):
        code, minutes = call.args
        if (parents or not isinstance(code, ast.Constant) or not isinstance(code.value, str)
                or len(code.value) > 16_384 or not isinstance(minutes, ast.Constant)
                or type(minutes.value) is not int or not 1 <= minutes.value <= 1440):
            raise ValueError("Invalid frozen signal")
        return _Edge("signal", code.value, minutes=minutes.value)

    if _call(call, "runtime.composite_state", 2):
        definition, arguments = call.args
        definition = _metadata_literal(definition)
        if definition.get("operator") not in alpha.OPERATORS or definition.get("semantics_version") != 1:
            raise ValueError("Unsupported composite operator")
        kind = "composite"
    elif _call(call, "combine_positions", 2):
        arguments, definition = call.args
        if not isinstance(definition, ast.Constant) or definition.value not in ("vote", "consensus"):
            raise ValueError("Unsupported position vote")
        definition, kind = definition.value, "vote"
    else:
        raise ValueError("Unsupported frozen edge expression")
    if (not parents or not isinstance(arguments, ast.List) or len(arguments.elts) != len(parents)
            or any(not _call(arg, "runtime.evaluate", 1) or not isinstance(arg.args[0], ast.Name)
                   or arg.args[0].id != "edge_" + parent for arg, parent in zip(arguments.elts, parents))):
        raise ValueError("Frozen edge inputs do not match the portfolio graph")
    return _Edge(kind, definition, tuple(parents))


class _GraphRuntime(alpha._SignalRuntime):
    def __init__(self, bars, edges):
        super().__init__(bars, ())
        self.edges = edges

    def get(self, edge_id):
        if edge_id not in self.states:
            edge = self.edges[edge_id]
            if edge.kind == "signal":
                state = self.signal_state(edge.definition, edge.minutes)
            else:
                states = [self.get(parent) for parent in edge.parents]
                state = (self.composite_state(edge.definition, states) if edge.kind == "composite"
                         else alpha.combine_positions(states, edge.definition))
            self.states[edge_id] = state
        return self.states[edge_id]


def prepare_live_bars(completed_m1, stamp):
    raw = validate_m1(completed_m1)
    if stamp <= raw.index[-1]:
        raise ValueError("Invalid completed M1 history")
    close = raw["close"].iloc[-1]
    marker = pd.DataFrame([[close] * 4 + [0.] * 3], index=[stamp], columns=list(alpha.FIELDS))
    history = pd.concat([raw.loc[alpha.INCEPTION:], marker])
    del raw
    bars, _ = alpha.tradable_bars(history)
    return bars


@dataclass(frozen=True)
class FrozenSignals:
    plan: dict
    edges: dict
    account_config: dict
    account_limits: dict
    weekly_close: WeeklyClose | None = None

    def is_weekly_flat(self, stamp):
        return self.weekly_close is not None and self.weekly_close.is_flat(stamp)

    def replay(self, m1, *, initial_equity, close_at_end, history_end=None):
        bars, _ = alpha.tradable_bars(m1.loc[m1.index >= alpha.INCEPTION])
        if bars.empty:
            raise ValueError("No tradable M1 candles in the replay range")
        target, gross = alpha.plan_exposures(self.plan, _GraphRuntime(bars, self.edges), bars)
        flat = (self.weekly_close.flat_mask(bars.index) if self.weekly_close
                else weekend_flat_mask(bars.index, history_end=history_end))
        target[flat] = 0.
        gross[flat] = 0.
        config = {**self.account_config, "initial_equity": initial_equity}
        limits = alpha.Limits(**self.account_limits)
        market = alpha.market_inputs(bars, config)
        account = alpha.simulate_account(market, target, config, limits, close_at_end=close_at_end,
                                         rebalance=self.plan["rebalance"])
        return alpha._replay_frame(bars.index, target, gross, account)

    def verify_development(self, archive, metadata):
        verification = metadata["VERIFICATION"]
        boundaries = metadata["RESEARCH_ENVIRONMENT"]["boundaries_utc"]
        stop = utc_minute(boundaries["validation_start"])
        prefix = archive.loc[(archive.index >= alpha.INCEPTION) & (archive.index < stop)]
        bars, _ = alpha.tradable_bars(prefix)
        # The export attests the raw development signal before applying account close rules.
        target, _ = alpha.plan_exposures(self.plan, _GraphRuntime(bars, self.edges), bars)
        actual = sha256(np.ascontiguousarray(target, dtype="<f8")).hexdigest()
        if actual != verification.get("development_target_sha256"):
            raise ValueError("The M1 archive did not reproduce the frozen development signals.")
        return len(target)

    def target(self, completed_m1, *, as_of_open, allocated_equity):
        stamp, equity = utc_minute(as_of_open), float(allocated_equity)
        if not isfinite(equity) or equity < 0:
            raise ValueError("Invalid signal budget")
        bars = prepare_live_bars(completed_m1, stamp)
        net, gross = (0., 0.) if self.is_weekly_flat(stamp) else self.live_exposure(bars)
        return {"open_utc": stamp, "net_target": net, "gross_target": gross,
                "allocated_equity": equity, "target_notional": net * equity}

    def live_exposure(self, bars):
        runtime = _GraphRuntime(bars, self.edges)
        # The edge calculations still use the complete history. Only the final weights need aggregating.
        current = {key: runtime.get(key)[-1:].copy() for key in self.plan["run_ids"]}
        net, gross = alpha.plan_exposures(self.plan, current, bars.iloc[-1:])
        net, gross = float(net[0]), float(gross[0])
        if not isfinite(net) or not isfinite(gross) or not 0 <= gross <= 1 + 1e-12 or abs(net) > gross + 1e-12:
            raise ValueError("Invalid frozen signal exposure")
        return net, gross


@lru_cache(maxsize=16)
def load_frozen_signals(source: bytes):
    artifact = read_artifact(source)
    module = ast.parse(source)
    graph = artifact.metadata.get("EDGE_GRAPH", {})
    template = _template_digest(module)
    if template not in (_installed_template(), _WEEKLY_TEMPLATE) or not graph:
        raise ValueError("Unsupported frozen portfolio template")
    nodes = graph["nodes"]
    definitions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name.startswith("edge_")]
    if not 0 < len(nodes) <= 64 or len(definitions) != len(nodes):
        raise ValueError("Unexpected frozen portfolio edges")
    edges = {}
    for node in definitions:
        edge_id = node.name.removeprefix("edge_")
        if edge_id not in nodes or edge_id in edges:
            raise ValueError("Unknown or duplicate frozen edge")
        edges[edge_id] = _edge(node, nodes[edge_id]["parents"])
    plan = artifact.metadata["FROZEN_PLAN"]
    alpha.plan_weights(plan)
    if any(root not in graph["dispatch"] for root in plan["run_ids"]):
        raise ValueError("Missing portfolio dispatch for a root edge")
    config = artifact.metadata["ACCOUNT_CONFIG"]
    weekly_close = WeeklyClose.from_config(config) if template == _WEEKLY_TEMPLATE else None
    return FrozenSignals(plan, edges, config, artifact.metadata["ACCOUNT_LIMITS"], weekly_close)


@lru_cache(maxsize=32)
def supports_frozen_signals(source: bytes) -> bool:
    try:
        load_frozen_signals(source)
    except (ValueError, TypeError, SyntaxError, KeyError, RecursionError, OverflowError):
        return False
    return True
