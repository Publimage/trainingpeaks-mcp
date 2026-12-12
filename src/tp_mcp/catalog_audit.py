"""Compare TrainingPeaks MCP contract evidence without calling provider tools."""

import ast
import inspect
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any


def handler_parameters(handler: Callable[..., Any]) -> tuple[set[str], bool]:
    """Return literal keys read by a handler and whether it also uses args opaquely."""
    tree = ast.parse(inspect.getsource(handler))
    keys: set[str] = set()
    accounted: set[int] = set()
    for node in ast.walk(tree):
        owner, key = None, None
        if isinstance(node, ast.Subscript):
            owner, key = node.value, node.slice
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            if node.func.attr == "get":
                owner, key = node.func.value, node.args[0]
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            owner, key = node.comparators[0], node.left
        if (
            isinstance(owner, ast.Name) and owner.id == "args"
            and isinstance(key, ast.Constant) and isinstance(key.value, str)
        ):
            accounted.add(id(owner))
            keys.add(key.value)
    indirect = any(
        isinstance(node, ast.Name) and node.id == "args" and id(node) not in accounted
        for node in ast.walk(tree)
    )
    return keys, indirect


def inspect_source(
    tools: Iterable[dict[str, Any]], handlers: dict[str, Callable[..., Any]], context_parameters: set[str],
) -> list[dict[str, Any]]:
    """Report observable declaration/dispatch drift and label incomplete static coverage."""
    registered = list(tools)
    counts = Counter(tool["name"] for tool in registered)
    issues = []
    for name in sorted(set(counts) ^ handlers.keys()):
        issues.append({"tool": name, "kind": "missing_handler" if name in counts else "missing_schema"})
    for tool in registered:
        name = tool["name"]
        schema = tool["inputSchema"]
        properties = set(schema.get("properties", {}))

        def issue(kind: str, tool_name: str = name, **details: Any) -> None:
            issues.append({"tool": tool_name, "kind": kind, **details})

        if counts[name] > 1:
            issue("duplicate_tool_name")
        if not (tool.get("description") or "").strip():
            issue("missing_description")
        if schema.get("type") != "object":
            issue("invalid_input_schema_type")
        required = set(schema.get("required", []))
        if not required <= properties:
            issue("undeclared_required_parameters", parameters=sorted(required - properties))
        if name not in handlers:
            continue
        used, indirect = handler_parameters(handlers[name])
        if used - properties:
            issue("handler_parameters_not_exposed", parameters=sorted(used - properties))
        if indirect:
            issue("handler_parameters_partially_observed")
        elif properties - used - context_parameters:
            issue("exposed_parameters_not_read", parameters=sorted(properties - used - context_parameters))
    return sorted(issues, key=lambda issue: (issue["tool"], issue["kind"]))


def compare_contracts(source: dict[str, Any], observed: dict[str, Any]) -> dict[str, Any]:
    """Compare a complete, normalized tools/list observation to one source checkout."""
    expected = {tool["name"]: tool for tool in source["tools"]}
    actual = {tool["name"]: tool for tool in observed["tools"]}
    if len(actual) != len(observed["tools"]):
        raise ValueError("Observed MCP tools/list contains duplicate tool names")
    fields = ("description", "inputSchema", "outputSchema", "title", "annotations")
    changed = {
        name: [field for field in fields if expected[name].get(field) != actual[name].get(field)]
        for name in sorted(expected.keys() & actual.keys())
    }
    version = {}
    for field in ("server_name", "server_version", "source_revision"):
        before, after = source.get(field), observed.get(field)
        version[field] = {
            "expected": before,
            "observed": after,
            "status": "unknown" if not before or not after else "match" if before == after else "drift",
        }
    return {
        "missing_tools": sorted(expected.keys() - actual.keys()),
        "unexpected_tools": sorted(actual.keys() - expected.keys()),
        "changed_tools": {name: differences for name, differences in changed.items() if differences},
        "identity": version,
    }
