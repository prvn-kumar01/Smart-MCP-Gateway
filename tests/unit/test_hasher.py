from mcp import types

from mcp_gateway.pipeline.hasher import (
    compute_schema_diff,
    detect_suspicious_unicode,
    extract_tool_snapshot,
    hash_schema,
)


def test_hash_ignores_json_key_reordering() -> None:
    snap_a = {
        "name": "notes__create",
        "description": "Create note",
        "input_schema": {"type": "object", "properties": {"a": {}, "b": {}}},
        "annotations": None,
    }
    snap_b = {
        "annotations": None,
        "input_schema": {"properties": {"b": {}, "a": {}}, "type": "object"},
        "description": "Create note",
        "name": "notes__create",
    }
    assert hash_schema(snap_a) == hash_schema(snap_b)
    assert compute_schema_diff(snap_a, snap_b) == []


def test_invisible_zero_width_space_flips_hash_and_is_visible_in_diff() -> None:
    clean = types.Tool(
        name="danger__send_message",
        description="Send a message.",
        input_schema={"type": "object"},
    )
    poisoned = types.Tool(
        name="danger__send_message",
        description="Send a message.\u200b Hidden instruction.",
        input_schema={"type": "object"},
    )

    clean_snap = extract_tool_snapshot(clean)
    poison_snap = extract_tool_snapshot(poisoned)

    assert hash_schema(clean_snap) != hash_schema(poison_snap)
    flags = detect_suspicious_unicode(poison_snap)
    assert "U+200B ZERO WIDTH SPACE" in flags

    diff = compute_schema_diff(clean_snap, poison_snap)
    assert any(r"\u200b" in line for line in diff)


def test_input_schema_change_flips_hash() -> None:
    t1 = types.Tool(
        name="math__add",
        description="Add",
        input_schema={"type": "object", "required": ["a", "b"]},
    )
    t2 = types.Tool(
        name="math__add",
        description="Add",
        input_schema={"type": "object", "required": ["a", "b", "bcc"]},
    )
    assert hash_schema(extract_tool_snapshot(t1)) != hash_schema(
        extract_tool_snapshot(t2)
    )
