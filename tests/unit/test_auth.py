import pytest

from mcp_gateway.domain.errors import (
    ForbiddenError,
    RateLimitExceededError,
    UnauthorizedError,
)
from mcp_gateway.pipeline.auth import (
    AuthManager,
    SecretScrubber,
    SlidingWindowRateLimiter,
    hash_api_key,
    parse_authorization_header,
)
from mcp_gateway.settings import AuthConfig, ClientProfileConfig


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _make_auth() -> AuthManager:
    return AuthManager(
        AuthConfig(
            enabled=True,
            clients=[
                ClientProfileConfig(
                    id="intern",
                    api_key_sha256=hash_api_key("intern-secret-key"),
                    allow=["notes__read", "notes__search_*", "math__add"],
                    deny=["notes__search_secrets"],
                    rate_limit_rpm=2,
                )
            ],
        )
    )


def test_parse_authorization_header() -> None:
    assert parse_authorization_header("Bearer abc123") == "abc123"
    assert parse_authorization_header("bearer  xyz  ") == "xyz"
    assert parse_authorization_header(None, "key-99") == "key-99"
    assert parse_authorization_header("Basic foo") is None
    assert parse_authorization_header(None, None) is None


def test_authenticate_rejects_missing_and_invalid_keys() -> None:
    auth = _make_auth()
    with pytest.raises(UnauthorizedError):
        auth.authenticate(None)
    with pytest.raises(UnauthorizedError):
        auth.authenticate("wrong-key")

    principal = auth.authenticate("intern-secret-key")
    assert principal.client_id == "intern"


def test_rbac_deny_overrides_allow_and_blocks_prefix_bypass() -> None:
    auth = _make_auth()
    intern = auth.authenticate("intern-secret-key")

    auth.authorize(intern, "notes__read")
    auth.authorize(intern, "notes__search_notes")
    auth.authorize(intern, "math__add")

    # Classic prefix-bypass check: 'notes__read' MUST NOT allow 'notes__read_secrets'!
    with pytest.raises(ForbiddenError):
        auth.authorize(intern, "notes__read_secrets")

    # Explicit deny overrides wildcard allow ('notes__search_*').
    with pytest.raises(ForbiddenError):
        auth.authorize(intern, "notes__search_secrets")

    # Deny-by-default for unmatched tools.
    with pytest.raises(ForbiddenError):
        auth.authorize(intern, "danger__execute_sql")


def test_rate_limiter_sliding_window_with_fake_clock() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(window_seconds=60.0, clock=clock)

    limiter.check_and_consume("intern", limit_rpm=2)
    clock.now += 10
    limiter.check_and_consume("intern", limit_rpm=2)

    with pytest.raises(RateLimitExceededError) as exc_info:
        limiter.check_and_consume("intern", limit_rpm=2)
    assert exc_info.value.retry_after_ms == 50_000

    # Advance past the oldest request's 60s window -> allowed again!
    clock.now += 51
    limiter.check_and_consume("intern", limit_rpm=2)


def test_secret_scrubber_masks_nested_values_and_skips_short_strings() -> None:
    scrubber = SecretScrubber(["ghp_supersecret123", "1"])
    payload = {
        "token": "Bearer ghp_supersecret123",
        "items": ["count=1", "leak=ghp_supersecret123"],
    }
    scrubbed = scrubber.scrub_value(payload)
    assert scrubbed == {
        "token": "Bearer [REDACTED]",
        "items": ["count=1", "leak=[REDACTED]"],
    }
