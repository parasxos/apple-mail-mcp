"""inputSchema snapshot for the 21-tool surface.

The accepted parameters were frozen at v0.10.  The 2026-08-24 snapshot adds
machine-readable constraints for behavior already enforced or bounded by the
tools (docs/v1-contract.md §8). Descriptions remain excluded: prose may evolve,
but properties, types, defaults, constraints, and required fields require
an explicit snapshot update. 2026-09-28 adds optional triage exclusions.
2026-12-30 excludes titles too: MCP SDKs before 2.4 generate them from the
parameter names, later ones leave them out, and both are supported.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from pathlib import Path

from email_mcp import server
from tests._mcp_sdk import sdk_attr

SNAPSHOT = Path(__file__).parent / "snapshots" / "input_schemas.json"


def _strip_labels(node):
    """Drop every `description` and `title`, recursively — the snapshot
    freezes shapes (properties, types, defaults, required), never prose.
    A label is a string: a parameter of either name is a schema, and stays."""
    if isinstance(node, dict):
        return {k: _strip_labels(v) for k, v in node.items()
                if k not in ("description", "title") or not isinstance(v, str)}
    if isinstance(node, list):
        return [_strip_labels(x) for x in node]
    return node


def _current_schemas(monkeypatch) -> dict:
    """{tool name: inputSchema} for the full 21-tool surface."""
    monkeypatch.delenv("EMAIL_MCP_READ_ONLY", raising=False)
    mcp = server._build_mcp_server()
    try:
        pairs = {t.name: sdk_attr(t, "inputSchema", "input_schema")
                 for t in asyncio.run(mcp.list_tools())}
    except Exception:
        # FastMCP API drift fallback: enumerate the tool manager directly.
        pairs = {t.name: t.parameters
                 for t in mcp._tool_manager.list_tools()}
    return {name: _strip_labels(schema)
            for name, schema in sorted(pairs.items())}


def _render(schemas: dict) -> str:
    """Canonical byte form: sorted keys, 2-space indent, trailing newline —
    regenerating an unchanged surface is a byte-identical file."""
    return json.dumps(schemas, indent=2, sort_keys=True) + "\n"


def test_input_schemas_match_snapshot(monkeypatch):
    current = _current_schemas(monkeypatch)
    assert len(current) == 21  # +create_draft, additive 2026-08-02
    if not SNAPSHOT.exists():
        # The freeze must be self-defending: a deleted snapshot fails loudly
        # instead of silently re-freezing whatever the code now emits
        # (audit finding F7). Restore it from git, or regenerate DELIBERATELY:
        #   python -c "from tests.test_schema_snapshot import *; \
        #              SNAPSHOT.write_text(_render(_current_schemas(...)))"
        pytest.fail(
            "tests/snapshots/input_schemas.json is missing — the inputSchema "
            "freeze (contract §8) cannot be verified. Restore it via "
            "`git checkout tests/snapshots/` or regenerate deliberately."
        )
    frozen = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert current == frozen, (
        "inputSchema drift against tests/snapshots/input_schemas.json — "
        "tool inputs follow the v1 additive contract (docs/v1-contract.md §8). If the "
        "change is genuinely intended, regenerate the snapshot and say so "
        "explicitly in the change description."
    )


def test_snapshot_regeneration_is_byte_stable(monkeypatch):
    first = _render(_current_schemas(monkeypatch))
    second = _render(_current_schemas(monkeypatch))
    assert first == second  # two builds, identical bytes
    assert first == SNAPSHOT.read_text(encoding="utf-8")


def test_only_labels_are_left_out_of_the_snapshot():
    assert _strip_labels({"title": "Args", "properties": {
        "title": {"type": "string", "title": "Title", "description": "Prose"},
        "limit": {"default": 50, "title": "Limit"}}}) == {"properties": {
            "title": {"type": "string"}, "limit": {"default": 50}}}
