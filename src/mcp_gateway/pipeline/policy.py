"""Deterministic Policy & Security Firewall (fast path — zero LLM calls).

Defense layers evaluated on every tool call (strictest action always wins:
``deny > require_approval > escalate > allow``):
1. Declarative YAML rules (glob tool match + optional argument regex checks).
2. SQL Guard: strips string literals & comments safely, detects multi-statement
   injection, comment-split keyword evasion (``DR/**/OP``), destructive DDL
   (``DROP``/``TRUNCATE``/``ALTER``/``GRANT``), and ``DELETE``/``UPDATE`` (with
   higher risk when ``WHERE`` is missing). Automatically upgrades to ``sqlglot``
   AST parsing when ``sqlglot`` is installed.
3. Filesystem Guard: iterative URL-decoding, null-byte rejection, sensitive path
   blocking (``.env``, ``.ssh``, ``id_rsa``, ``*.pem``, ``/etc/passwd``), and
   ``allowed_roots`` escape protection.
4. SSRF / URL Guard: enforces ``http``/``https``, blocks cloud metadata IPs
   (``169.254.169.254``), ``localhost``, decimal/hex/octal IP obfuscation,
   RFC1918 private ranges, IPv6 loopback ``::1``, and IPv4-mapped ``::ffff:``.
5. Shell Guard: flags catastrophic shell commands and force-push patterns.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse

import yaml
from pydantic import BaseModel, Field

from mcp_gateway.domain.models import PolicyAction, PolicyDecision, RiskLevel

_ACTION_SEVERITY: dict[PolicyAction, int] = {
    "allow": 0,
    "escalate": 1,
    "require_approval": 2,
    "deny": 3,
}

_RISK_SEVERITY: dict[RiskLevel, int] = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "critical": 3,
}

_SQL_TOOL_RE = re.compile(r"(sql|query|ddl|database|postgres|sqlite|mysql)", re.I)
_SQL_ARG_NAMES = frozenset({"sql", "query", "statement"})
_PATH_ARG_NAMES = frozenset(
    {"path", "file", "filepath", "file_path", "source", "destination", "directory"}
)
_URL_ARG_NAMES = frozenset({"url", "uri", "endpoint", "webhook", "target_url"})
_CMD_ARG_NAMES = frozenset({"cmd", "command", "shell", "script"})

_DENY_SQL_VERBS = frozenset({"DROP", "TRUNCATE", "ALTER", "GRANT", "REVOKE", "ATTACH"})
_APPROVAL_SQL_VERBS = frozenset({"DELETE", "UPDATE"})

_SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(^|/)(\.env(\.[^/]+)?)$", re.I),
    re.compile(r"(^|/)\.ssh(/|$)", re.I),
    re.compile(r"(^|/)(id_rsa|id_ed25519|id_dsa)(\.pub)?$", re.I),
    re.compile(r"\.(pem|key|p12|pfx)$", re.I),
    re.compile(r"(^|/)(credentials\.json|\.aws/credentials|\.netrc)$", re.I),
    re.compile(r"^/etc/(passwd|shadow|sudoers)$", re.I),
    re.compile(r"^[a-z]:/windows/system32(/|$)", re.I),
)

_BLOCKED_HOSTNAMES = frozenset(
    {"localhost", "metadata.google.internal", "metadata.internal"}
)

_SHELL_DENY_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "shell-rm-root",
        re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|\*|~)(\s|$)", re.I),
        "Recursive forced deletion targeting root/home is denied.",
    ),
    (
        "shell-pipe-exec",
        re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sh|bash|zsh|pwsh|powershell)\b", re.I),
        "Piping remote content straight into a shell is denied.",
    ),
    (
        "shell-fork-bomb",
        re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;"),
        "Fork bomb pattern detected.",
    ),
    (
        "shell-disk-wipe",
        re.compile(r"\b(mkfs(\.\w+)?|dd\s+if=)", re.I),
        "Low-level disk formatting/writing command is denied.",
    ),
    (
        "shell-encoded-ps",
        re.compile(r"\bpowershell(\.exe)?\b.*-(enc|encodedcommand)\b", re.I),
        "Encoded PowerShell execution is denied.",
    ),
]

_SHELL_APPROVAL_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "shell-git-force-push",
        re.compile(r"\bgit\s+push\b.*(--force|-f\b)", re.I),
        "Force-pushing git history requires approval.",
    ),
    (
        "shell-git-reset-hard",
        re.compile(r"\bgit\s+reset\s+--hard\b", re.I),
        "Hard git reset discards work and requires approval.",
    ),
]


class PolicyRuleConfig(BaseModel):
    """Single declarative policy rule loaded from policies.yaml."""

    id: str
    tool_pattern: str
    arg_regex: dict[str, str] = Field(default_factory=dict)
    action: PolicyAction
    risk_level: RiskLevel = "medium"
    reason: str = "Matched declarative policy rule."


class PolicyFileConfig(BaseModel):
    """Root structure of policies.yaml."""

    rules: list[PolicyRuleConfig] = Field(default_factory=list)


def load_policy_rules(path: str | Path) -> list[PolicyRuleConfig]:
    """Load and validate YAML policy rules."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return PolicyFileConfig.model_validate(raw).rules


def _stricter(current: PolicyDecision, candidate: PolicyDecision) -> PolicyDecision:
    cur_rank = (
        _ACTION_SEVERITY[current.action],
        _RISK_SEVERITY[current.risk_level],
    )
    cand_rank = (
        _ACTION_SEVERITY[candidate.action],
        _RISK_SEVERITY[candidate.risk_level],
    )
    return candidate if cand_rank > cur_rank else current


def _glob_match(pattern: str, value: str) -> bool:
    from fnmatch import fnmatchcase

    return fnmatchcase(value.lower(), pattern.lower())


def _strip_sql_strings_and_comments(sql: str) -> tuple[str, str]:
    """Return ``(spaced_sql, glued_sql)`` with string literals removed.

    ``spaced_sql`` replaces comments with a single space (standard SQL lexer).
    ``glued_sql`` deletes comments without inserting a space so evasion tricks like
    ``DR/**/OP TABLE`` are caught explicitly.
    """
    spaced: list[str] = []
    glued: list[str] = []
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if ch == "-" and nxt == "-":
            end = sql.find("\n", i + 2)
            spaced.append(" ")
            i = n if end == -1 else end + 1
        elif ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            spaced.append(" ")
            i = n if end == -1 else end + 2
        elif ch == "'":
            # Skip single-quoted string literals so 'DROP TABLE' does not false-flag.
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            spaced.append(" '' ")
            glued.append(" '' ")
        elif ch == '"':
            spaced.append('"')
            glued.append('"')
            i += 1
        else:
            spaced.append(ch)
            glued.append(ch)
            i += 1

    return "".join(spaced), "".join(glued)


def _leading_cte_action_verb(statement: str) -> str:
    """Extract the main DML/DDL verb even when preceded by ``WITH cte AS (...)``."""
    tokens: list[str] = re.findall(r"[A-Za-z_]+|[()]", statement)
    if not tokens:
        return ""
    first = tokens[0].upper()
    if first != "WITH":
        return first

    depth = 0
    for idx in range(1, len(tokens)):
        tok = tokens[idx]
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.upper() in (
            _DENY_SQL_VERBS | _APPROVAL_SQL_VERBS | {"SELECT", "INSERT"}
        ):
            return tok.upper()
    return first


def _check_sql_with_sqlglot(sql: str) -> PolicyDecision | None:
    if importlib.util.find_spec("sqlglot") is None:
        return None
    import sqlglot
    from sqlglot import exp

    try:
        statements = [s for s in sqlglot.parse(sql) if s is not None]
    except Exception:
        return None

    if len(statements) > 1:
        return PolicyDecision(
            action="deny",
            rule_id="sql-multi-statement",
            reason="Multiple stacked SQL statements are denied.",
            risk_level="critical",
        )

    best = PolicyDecision()
    for stmt in statements:
        if isinstance(stmt, (exp.Drop, exp.TruncateTable, exp.Alter, exp.Grant)):
            return PolicyDecision(
                action="deny",
                rule_id="sql-destructive-ddl",
                reason=f"Destructive SQL statement ({type(stmt).__name__}) is denied.",
                risk_level="critical",
            )
        if isinstance(stmt, (exp.Delete, exp.Update)):
            has_where = stmt.args.get("where") is not None
            risk: RiskLevel = "medium" if has_where else "high"
            rule_id = "sql-dml-scoped" if has_where else "sql-dml-unscoped"
            msg = (
                f"SQL {type(stmt).__name__.upper()} requires approval."
                if has_where
                else f"SQL {type(stmt).__name__.upper()} without WHERE requires "
                "approval."
            )
            best = _stricter(
                best,
                PolicyDecision(
                    action="require_approval",
                    rule_id=rule_id,
                    reason=msg,
                    risk_level=risk,
                ),
            )
    return best


def evaluate_sql(sql: str) -> PolicyDecision:
    """Inspect SQL safely using comment-stripped lexing (+ sqlglot AST if present)."""
    spaced, glued = _strip_sql_strings_and_comments(sql)

    # Catch comment-split obfuscation such as DR/**/OP TABLE before anything else.
    spaced_verbs = set(re.findall(r"\b[A-Za-z_]+\b", spaced.upper()))
    glued_verbs = set(re.findall(r"\b[A-Za-z_]+\b", glued.upper()))
    hidden_verbs = (glued_verbs - spaced_verbs) & (
        _DENY_SQL_VERBS | _APPROVAL_SQL_VERBS
    )
    if hidden_verbs:
        verb = sorted(hidden_verbs)[0]
        return PolicyDecision(
            action="deny",
            rule_id="sql-comment-obfuscation",
            reason=f"Obfuscated SQL keyword ({verb}) split by comment is denied.",
            risk_level="high",
        )

    ast_decision = _check_sql_with_sqlglot(sql)
    if ast_decision is not None:
        return ast_decision

    statements = [s.strip() for s in spaced.split(";") if s.strip()]
    if len(statements) > 1:
        return PolicyDecision(
            action="deny",
            rule_id="sql-multi-statement",
            reason="Multiple stacked SQL statements are denied.",
            risk_level="critical",
        )

    best = PolicyDecision()
    for stmt in statements:
        verb = _leading_cte_action_verb(stmt)
        if verb in _DENY_SQL_VERBS:
            return PolicyDecision(
                action="deny",
                rule_id="sql-destructive-ddl",
                reason=f"Destructive SQL verb {verb} is denied.",
                risk_level="critical",
            )
        if verb in _APPROVAL_SQL_VERBS:
            has_where = bool(re.search(r"\bWHERE\b", stmt, re.I))
            risk: RiskLevel = "medium" if has_where else "high"
            rule_id = "sql-dml-scoped" if has_where else "sql-dml-unscoped"
            msg = (
                f"SQL {verb} requires approval."
                if has_where
                else f"SQL {verb} without WHERE requires approval."
            )
            best = _stricter(
                best,
                PolicyDecision(
                    action="require_approval",
                    rule_id=rule_id,
                    reason=msg,
                    risk_level=risk,
                ),
            )
    return best


def _decode_iteratively(raw: str, *, passes: int = 3) -> str:
    value = raw
    for _ in range(passes):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    return value


def evaluate_path(raw_path: str, *, allowed_roots: list[Path]) -> PolicyDecision:
    """Block null bytes, traversal escapes, and sensitive secret file paths."""
    decoded = _decode_iteratively(raw_path)
    if "\x00" in decoded:
        return PolicyDecision(
            action="deny",
            rule_id="fs-null-byte",
            reason="Null byte in filesystem path is denied.",
            risk_level="critical",
        )

    normalized = decoded.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if ".." in posix.parts and not allowed_roots:
        # Check sensitive patterns first so error message stays descriptive.
        for pattern in _SENSITIVE_PATH_PATTERNS:
            if pattern.search(normalized):
                return PolicyDecision(
                    action="deny",
                    rule_id="fs-sensitive-path",
                    reason=f"Access to sensitive path {raw_path!r} is denied.",
                    risk_level="critical",
                )
        return PolicyDecision(
            action="deny",
            rule_id="fs-path-traversal",
            reason=f"Path traversal ('..') in {raw_path!r} is denied.",
            risk_level="high",
        )

    for pattern in _SENSITIVE_PATH_PATTERNS:
        if pattern.search(normalized):
            return PolicyDecision(
                action="deny",
                rule_id="fs-sensitive-path",
                reason=f"Access to sensitive path {raw_path!r} is denied.",
                risk_level="critical",
            )

    if allowed_roots:
        candidate = Path(decoded).resolve()
        inside = any(
            candidate.is_relative_to(root.resolve()) for root in allowed_roots
        )
        if not inside:
            return PolicyDecision(
                action="deny",
                rule_id="fs-outside-allowed-root",
                reason=f"Path {raw_path!r} escapes allowed workspace roots.",
                risk_level="high",
            )

    return PolicyDecision()


def _parse_obfuscated_ip(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = host.strip().strip("[]")
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass

    # Decimal integer IP (e.g. 2130706433 == 127.0.0.1) or hex (0x7f000001).
    try:
        if cleaned.isdigit():
            val = int(cleaned, 10)
            if 0 <= val <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(val)
        if cleaned.lower().startswith("0x"):
            val = int(cleaned, 16)
            if 0 <= val <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(val)
    except ValueError:
        pass

    # Dotted octal/hex octets (e.g. 0177.0.0.1).
    parts = cleaned.split(".")
    if len(parts) == 4:
        try:
            octets = [int(p, 0) for p in parts]
            if all(0 <= o <= 255 for o in octets):
                return ipaddress.IPv4Address(bytes(octets))
        except ValueError:
            pass
    return None


def evaluate_url(raw_url: str) -> PolicyDecision:
    """Block non-HTTP schemes, localhost, metadata endpoints, and private IPs."""
    parsed = urlparse(raw_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return PolicyDecision(
            action="deny",
            rule_id="ssrf-disallowed-scheme",
            reason=f"URL scheme {scheme!r} is not allowed (only http/https).",
            risk_level="high",
        )

    host = (parsed.hostname or "").lower()
    if not host:
        return PolicyDecision(
            action="deny",
            rule_id="ssrf-missing-host",
            reason="URL is missing a valid hostname.",
            risk_level="medium",
        )

    if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost"):
        return PolicyDecision(
            action="deny",
            rule_id="ssrf-blocked-hostname",
            reason=f"Internal hostname {host!r} is blocked.",
            risk_level="critical",
        )

    ip = _parse_obfuscated_ip(host)
    if ip is not None:
        effective_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ip
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            effective_ip = ip.ipv4_mapped

        if (
            effective_ip.is_loopback
            or effective_ip.is_private
            or effective_ip.is_link_local
            or effective_ip.is_unspecified
            or effective_ip.is_multicast
            or effective_ip.is_reserved
        ):
            return PolicyDecision(
                action="deny",
                rule_id="ssrf-private-ip",
                reason=f"Target IP {effective_ip} is non-public (SSRF blocked).",
                risk_level="critical",
            )

    return PolicyDecision()


def evaluate_shell(command: str) -> PolicyDecision:
    """Detect destructive or high-risk shell commands."""
    for rule_id, pattern, reason in _SHELL_DENY_PATTERNS:
        if pattern.search(command):
            return PolicyDecision(
                action="deny",
                rule_id=rule_id,
                reason=reason,
                risk_level="critical",
            )
    for rule_id, pattern, reason in _SHELL_APPROVAL_PATTERNS:
        if pattern.search(command):
            return PolicyDecision(
                action="require_approval",
                rule_id=rule_id,
                reason=reason,
                risk_level="high",
            )
    return PolicyDecision()


class PolicyEngine:
    """Evaluates YAML policy rules + built-in deterministic security guards."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        rules: list[PolicyRuleConfig] | None = None,
        sql_guard: bool = True,
        filesystem_guard: bool = True,
        ssrf_guard: bool = True,
        shell_guard: bool = True,
        allowed_roots: list[str] | None = None,
    ) -> None:
        self.enabled = enabled
        self._rules = rules or []
        self._sql_guard = sql_guard
        self._filesystem_guard = filesystem_guard
        self._ssrf_guard = ssrf_guard
        self._shell_guard = shell_guard
        self._allowed_roots = [Path(r) for r in (allowed_roots or [])]

    def evaluate(
        self,
        full_tool_name: str,
        arguments: dict[str, Any],
    ) -> PolicyDecision:
        """Return the strictest matching policy decision for a tool invocation."""
        if not self.enabled:
            return PolicyDecision()

        decision = PolicyDecision()

        # 1. Declarative YAML rules
        for rule in self._rules:
            if not _glob_match(rule.tool_pattern, full_tool_name):
                continue
            if rule.arg_regex:
                matched_all = True
                for arg_name, pat in rule.arg_regex.items():
                    val = arguments.get(arg_name)
                    if not isinstance(val, str) or not re.search(pat, val, re.I):
                        matched_all = False
                        break
                if not matched_all:
                    continue
            decision = _stricter(
                decision,
                PolicyDecision(
                    action=rule.action,
                    rule_id=rule.id,
                    reason=rule.reason,
                    risk_level=rule.risk_level,
                ),
            )

        # 2. Built-in guards inspecting tool names & argument keys
        for key, value in arguments.items():
            if not isinstance(value, str):
                continue
            key_lower = key.lower()

            if self._sql_guard and (
                key_lower in _SQL_ARG_NAMES or _SQL_TOOL_RE.search(full_tool_name)
            ):
                if key_lower in _SQL_ARG_NAMES:
                    decision = _stricter(decision, evaluate_sql(value))

            if self._filesystem_guard and key_lower in _PATH_ARG_NAMES:
                decision = _stricter(
                    decision,
                    evaluate_path(value, allowed_roots=self._allowed_roots),
                )

            if self._ssrf_guard and key_lower in _URL_ARG_NAMES:
                decision = _stricter(decision, evaluate_url(value))

            if self._shell_guard and key_lower in _CMD_ARG_NAMES:
                decision = _stricter(decision, evaluate_shell(value))

        return decision
