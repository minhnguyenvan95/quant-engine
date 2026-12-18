"""Read portfolio export metadata without executing uploaded Python."""

import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from typing import Any


BUNDLED_PATH = Path(__file__).resolve().parent.parent / "trading_portfolio.py"
BUNDLED_SHA256 = "d10da9143e72c869abee819dec8d31d4e214191bdba0ad947b53c5d501dca0ba"
MAX_SOURCE_BYTES = 2 * 1024 * 1024
REQUIRED_METADATA = frozenset({"FROZEN_PLAN", "RESEARCH_RESULTS", "PORTFOLIO_TREE"})
METADATA_KEYS = REQUIRED_METADATA | {
    "ACCOUNT_CONFIG", "ACCOUNT_LIMITS", "RESEARCH_ENVIRONMENT", "VERIFICATION",
    "PORTFOLIO_DIAGRAM_SVG",
}
SVG_TAGS = {"svg", "title", "rect", "path", "g", "text"}
SVG_ATTRIBUTES = {
    "xmlns", "viewBox", "role", "width", "height", "x", "y", "rx", "ry", "d", "fill",
    "stroke", "stroke-width", "font-family", "font-size", "text-anchor",
}


def _read_edges(statements: list[ast.stmt], tree: dict[str, Any]) -> dict[str, Any]:
    nodes = {}
    dispatch = {}
    for stmt in statements:
        if isinstance(stmt, ast.FunctionDef) and stmt.name.startswith("edge_"):
            edge_id = stmt.name.removeprefix("edge_")
            parents = []
            timeframe = None
            operator = None
            for call in ast.walk(stmt):
                if not isinstance(call, ast.Call) or not call.args:
                    continue
                if isinstance(call.func, ast.Attribute):
                    if call.func.attr == "evaluate" and isinstance(call.args[0], ast.Name):
                        parents.append(call.args[0].id.removeprefix("edge_"))
                    if call.func.attr == "signal_state" and len(call.args) == 2:
                        arg = call.args[1]
                        if not isinstance(arg, ast.Constant) or type(arg.value) is not int or not 1 <= arg.value <= 1440:
                            raise ValueError("Invalid signal timeframe")
                        timeframe = arg.value
                    if call.func.attr == "composite_state":
                        operator = _metadata_literal(call.args[0]).get("operator")
                if isinstance(call.func, ast.Name) and call.func.id == "combine_positions":
                    operator = ast.literal_eval(call.args[1])
            nodes[edge_id] = {"timeframe": timeframe, "operator": operator, "parents": parents, "uses": 0}
        if (
            isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "EDGE_FUNCTIONS"
        ):
            if not isinstance(stmt.value, ast.Dict) or dispatch:
                raise ValueError("Invalid edge dispatch")
            for key, value in zip(stmt.value.keys, stmt.value.values):
                if (
                    not isinstance(key, ast.Constant) or not isinstance(key.value, str)
                    or not isinstance(value, ast.Name) or value.id != "edge_" + key.value or key.value in dispatch
                ):
                    raise ValueError("Invalid edge reference")
                dispatch[key.value] = value.id
    if not dispatch:
        return {}
    if dispatch.keys() - nodes.keys() or any(child["id"] not in dispatch for child in tree["children"]):
        raise ValueError("Missing frozen runtime edge")
    pending = list(tree["children"])
    while pending:
        node = pending.pop()
        edge = nodes.get(node["id"])
        if edge is None or edge["parents"] != [child["id"] for child in node["children"]]:
            raise ValueError("Runtime edge graph differs from portfolio tree")
        edge["uses"] += 1
        pending.extend(node["children"])
    return {"dispatch": dispatch, "nodes": {key: node for key, node in nodes.items() if node["uses"]}}


@dataclass(frozen=True)
class PortfolioArtifact:
    portfolio_id: str
    sha256: str
    metadata: dict[str, Any]


def _reject_constant(value: str) -> None:
    raise ValueError(f"Nonfinite JSON constant: {value}")


def _metadata_literal(expression: ast.expr) -> dict[str, Any]:
    if (
        not isinstance(expression, ast.Call)
        or not isinstance(expression.func, ast.Attribute)
        or not isinstance(expression.func.value, ast.Name)
        or expression.func.value.id != "json"
        or expression.func.attr != "loads"
        or len(expression.args) != 1
        or expression.keywords
        or not isinstance(expression.args[0], ast.Constant)
        or not isinstance(expression.args[0].value, str)
    ):
        raise ValueError("Expected a literal json.loads metadata assignment")
    value = json.loads(expression.args[0].value, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("Portfolio metadata must be a JSON object")
    return value


def _metadata_svg(expression: ast.expr) -> str:
    if not isinstance(expression, ast.Constant) or not isinstance(expression.value, str):
        raise ValueError("Expected a literal SVG assignment")
    if not expression.value or len(expression.value) > 1_000_000:
        raise ValueError("Invalid portfolio diagram size")
    try:
        root = ET.fromstring(expression.value)
    except ET.ParseError as exc:
        raise ValueError("Invalid portfolio diagram SVG") from exc
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ValueError("Portfolio diagram must use SVG namespace")
    for node in root.iter():
        local_tag = node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""
        if local_tag not in SVG_TAGS:
            raise ValueError("Unsupported portfolio diagram element")
        node.tag = local_tag
        node.attrib = {key: value for key, value in node.attrib.items() if key in SVG_ATTRIBUTES}
    root.set("xmlns", "http://www.w3.org/2000/svg")
    return ET.tostring(root, encoding="unicode")


def _validate_tree(root: dict[str, Any], portfolio_id: str, run_ids: list[str]) -> None:
    if root.get("id") != portfolio_id:
        raise ValueError("Portfolio tree ID must match the plan")
    pending = [(root, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if (
            visited > 400 or depth > 15 or not isinstance(node, dict)
            or not isinstance(node.get("id"), str)
            or not isinstance(node.get("label"), str)
            or not isinstance(node.get("children"), list)
        ):
            raise ValueError("Invalid portfolio composition tree")
        pending.extend((child, depth + 1) for child in node["children"])
    if [node["id"] for node in root["children"]] != run_ids:
        raise ValueError("Portfolio tree must list frozen constituents in plan order")


def read_artifact(source: bytes) -> PortfolioArtifact:
    if not 0 < len(source) <= MAX_SOURCE_BYTES:
        raise ValueError("Portfolio source must be between 1 byte and 2 MiB")
    try:
        statements = ast.parse(source.decode("utf-8-sig")).body
        metadata = {}
        for statement in statements:
            if not isinstance(statement, ast.Assign):
                continue
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in METADATA_KEYS:
                    if target.id in metadata or len(statement.targets) != 1:
                        raise ValueError("Duplicate or ambiguous portfolio metadata")
                    metadata[target.id] = (
                        _metadata_svg(statement.value) if target.id == "PORTFOLIO_DIAGRAM_SVG"
                        else _metadata_literal(statement.value)
                    )
    except (UnicodeError, SyntaxError, RecursionError) as exc:
        raise ValueError("Invalid portfolio source") from exc
    if REQUIRED_METADATA - metadata.keys():
        raise ValueError("Missing required portfolio metadata")
    plan = metadata["FROZEN_PLAN"]
    portfolio_id = plan.get("id")
    if not isinstance(portfolio_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", portfolio_id) is None:
        raise ValueError("Invalid frozen portfolio ID")
    run_ids = plan.get("run_ids")
    weights = plan.get("weights")
    if (
        not isinstance(run_ids, list)
        or not all(isinstance(run_id, str) and run_id for run_id in run_ids)
        or len(set(run_ids)) != len(run_ids)
        or not isinstance(weights, list)
        or len(weights) != len(run_ids)
        or not all(type(weight) in (float, int) and 0 <= weight <= 1 for weight in weights)
        or (weights and abs(sum(weights) - 1) > 1e-12)
    ):
        raise ValueError("Invalid portfolio constituents or weights")
    _validate_tree(metadata["PORTFOLIO_TREE"], portfolio_id, run_ids)
    metadata["EDGE_GRAPH"] = _read_edges(statements, metadata["PORTFOLIO_TREE"])
    return PortfolioArtifact(portfolio_id, hashlib.sha256(source).hexdigest(), metadata)
