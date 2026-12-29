from pathlib import Path

from mcp_gateway.cli import (
    _check_sqlite_fts5,
    _cmd_init,
    build_client_snippets,
    build_parser,
)
from mcp_gateway.observability.otel import trace_tool_call


def test_sqlite_fts5_available() -> None:
    ok, msg = _check_sqlite_fts5()
    assert ok is True
    assert "FTS5" in msg


def test_build_client_snippets() -> None:
    snippets = build_client_snippets("http://127.0.0.1:8000/")
    assert snippets["http_cursor_windsurf"]["mcpServers"]["smart-mcp-gateway"][
        "url"
    ] == "http://127.0.0.1:8000/mcp"
    assert snippets["vscode_mcp_json"]["servers"]["smart-mcp-gateway"]["type"] == "http"
    stdio_args = snippets["claude_desktop_stdio"]["mcpServers"]["smart-mcp-gateway"][
        "args"
    ]
    assert stdio_args[:3] == ["-m", "mcp_gateway", "stdio"]


def test_cli_init_creates_config_without_overwriting(tmp_path: Path) -> None:
    cfg = tmp_path / "gateway.yaml"
    args = build_parser().parse_args(["init", "--config", str(cfg)])
    assert _cmd_init(args) == 0
    original = cfg.read_text(encoding="utf-8")
    assert "meta_tools" in original

    # Running init again must leave existing file untouched.
    cfg.write_text("custom: true\n", encoding="utf-8")
    assert _cmd_init(args) == 0
    assert cfg.read_text(encoding="utf-8") == "custom: true\n"


def test_otel_span_noop_by_default() -> None:
    with trace_tool_call(
        trace_id="t1", full_tool_name="math__add", client_id="dev"
    ) as span:
        assert span is None
