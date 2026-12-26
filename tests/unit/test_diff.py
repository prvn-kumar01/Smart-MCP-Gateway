from mcp_gateway.pipeline.runner import (
    compute_json_diff,
    estimate_tokens,
    is_mutating_tool_name,
)


def test_compute_json_diff_ignores_key_order() -> None:
    assert compute_json_diff({"a": 1, "b": 2}, {"b": 2, "a": 1}) == []


def test_compute_json_diff_reports_value_change() -> None:
    lines = compute_json_diff({"sum": 30}, {"sum": 109})
    assert any("-  \"sum\": 30" in line for line in lines)
    assert any("+  \"sum\": 109" in line for line in lines)


def test_is_mutating_tool_name() -> None:
    assert is_mutating_tool_name("notes__create_note") is True
    assert is_mutating_tool_name("danger__execute_sql") is True
    assert is_mutating_tool_name("notes__search_notes") is False
    assert is_mutating_tool_name("math__add") is False


def test_estimate_tokens_positive() -> None:
    assert estimate_tokens({"hello": "world"}) >= 1
