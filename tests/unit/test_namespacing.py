import pytest

from mcp_gateway.domain.errors import InvalidToolNameError
from mcp_gateway.mcp_layer.namespacing import decode_tool_name, encode_tool_name


def test_encode_and_decode_round_trip() -> None:
    full = encode_tool_name("notes", "create_note")
    assert full == "notes__create_note"
    assert decode_tool_name(full) == ("notes", "create_note")


def test_tool_name_with_double_underscore_decodes_cleanly() -> None:
    full = encode_tool_name("github", "repo__list")
    assert full == "github__repo__list"
    assert decode_tool_name(full) == ("github", "repo__list")


@pytest.mark.parametrize(
    "bad_server",
    ["", "my__server", "bad server", "../etc", "-leading-dash"],
)
def test_encode_rejects_invalid_server_names(bad_server: str) -> None:
    with pytest.raises(InvalidToolNameError):
        encode_tool_name(bad_server, "search")


@pytest.mark.parametrize(
    "bad_full_name",
    ["", "no_separator", "__tool", "server__", "a__b__c" * 30, "notes__bad tool"],
)
def test_decode_rejects_invalid_names(bad_full_name: str) -> None:
    with pytest.raises(InvalidToolNameError):
        decode_tool_name(bad_full_name)
