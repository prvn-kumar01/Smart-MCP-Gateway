"""Schema canonicalization, SHA-256 TOFU pinning, and rug-pull detection.

Security guarantees:
- Canonical JSON (sort_keys=True, compact separators, ensure_ascii=False) ensures
  harmless key reordering never causes false positives while even a single invisible
  Unicode character (e.g. U+200B zero-width space) flips the SHA-256 hash.
- Quarantined tools are BOTH hidden from LLM tools/list (blocking description-level
  prompt injection before invocation) AND rejected on tools/call (fail-closed).
- Re-approving a drifted hash enforces an expected_hash check (TOCTOU protection).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
from typing import Any

from mcp import types

from mcp_gateway.domain.errors import ConflictError, SchemaQuarantinedError
from mcp_gateway.domain.models import (
    SchemaSyncSummary,
    ToolSchemaRecord,
    utc_now_iso,
)
from mcp_gateway.mcp_layer.namespacing import decode_tool_name
from mcp_gateway.storage.registry_repo import SchemaRegistryRepository

logger = logging.getLogger(__name__)

_SUSPICIOUS_CODEPOINTS: dict[int, str] = {
    0x200B: "U+200B ZERO WIDTH SPACE",
    0x200C: "U+200C ZERO WIDTH NON-JOINER",
    0x200D: "U+200D ZERO WIDTH JOINER",
    0x2060: "U+2060 WORD JOINER",
    0xFEFF: "U+FEFF BYTE ORDER MARK",
    0x202A: "U+202A LRE BIDI OVERRIDE",
    0x202B: "U+202B RLE BIDI OVERRIDE",
    0x202C: "U+202C PDF BIDI POP",
    0x202D: "U+202D LRO BIDI OVERRIDE",
    0x202E: "U+202E RLO BIDI OVERRIDE",
    0x2066: "U+2066 LRI BIDI ISOLATE",
    0x2067: "U+2067 RLI BIDI ISOLATE",
    0x2068: "U+2068 FSI BIDI ISOLATE",
    0x2069: "U+2069 PDI BIDI ISOLATE",
}


def extract_tool_snapshot(tool: types.Tool) -> dict[str, Any]:
    """Extract security-relevant tool fields into a deterministic JSON dict."""
    annotations = (
        tool.annotations.model_dump(mode="json", exclude_none=True)
        if tool.annotations is not None
        else None
    )
    return {
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": tool.input_schema,
        "annotations": annotations,
    }


def canonical_json(payload: dict[str, Any]) -> str:
    """Serialize canonically so key order & whitespace never alter the hash."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def hash_schema(snapshot: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest over canonical tool schema JSON."""
    return hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()


def detect_suspicious_unicode(payload: Any) -> list[str]:
    """Find invisible/bidi control characters hidden inside strings."""
    found: set[str] = set()
    serialized = json.dumps(payload, ensure_ascii=False)
    for char in serialized:
        label = _SUSPICIOUS_CODEPOINTS.get(ord(char))
        if label is not None:
            found.add(label)
    return sorted(found)


def _format_for_diff(snapshot: dict[str, Any]) -> list[str]:
    # Use ensure_ascii=True so hidden characters render visibly as \u200b etc.
    text = json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=True)
    return text.splitlines()


def compute_schema_diff(
    pinned: dict[str, Any],
    current: dict[str, Any],
) -> list[str]:
    """Return human-readable unified diff exposing even invisible Unicode chars."""
    before = _format_for_diff(pinned)
    after = _format_for_diff(current)
    if before == after:
        return []
    return list(
        difflib.unified_diff(
            before,
            after,
            fromfile="pinned",
            tofile="current",
            lineterm="",
        )
    )


class SchemaGuard:
    """Maintains SHA-256 pins and blocks/hides quarantined drifted tools."""

    def __init__(self, registry: SchemaRegistryRepository) -> None:
        self._registry = registry
        self._quarantined_cache: set[str] = set()

    async def load_cache(self) -> None:
        """Warm the in-memory quarantine set from SQLite on startup."""
        self._quarantined_cache = await self._registry.get_quarantined_names()

    async def sync_tools(
        self,
        tools: list[types.Tool],
        *,
        actor: str = "system",
    ) -> SchemaSyncSummary:
        """Verify live namespaced tools against pinned hashes and persist updates."""
        summary = SchemaSyncSummary()
        now = utc_now_iso()

        for tool in tools:
            server_name, raw_tool_name = decode_tool_name(tool.name)
            snapshot = extract_tool_snapshot(tool)
            current_hash = hash_schema(snapshot)
            suspicious = detect_suspicious_unicode(snapshot)

            existing = await self._registry.get_tool(tool.name)
            if existing is None:
                record = ToolSchemaRecord(
                    tool_name=tool.name,
                    server_name=server_name,
                    raw_tool_name=raw_tool_name,
                    canonical_hash=current_hash,
                    pinned_hash=current_hash,
                    status="trusted",
                    schema_snapshot=snapshot,
                    pinned_snapshot=snapshot,
                    diff_lines=[],
                    suspicious_unicode=suspicious,
                    first_seen_at=now,
                    last_seen_at=now,
                    approved_at=now,
                    approved_by=actor,
                )
                await self._registry.upsert_tool(record)
                await self._registry.insert_event(
                    tool_name=tool.name,
                    event_type="pinned",
                    old_hash=None,
                    new_hash=current_hash,
                    diff_lines=[],
                    actor=actor,
                    created_at=now,
                )
                summary.pinned += 1
                continue

            if current_hash == existing.pinned_hash:
                was_quarantined = existing.status == "quarantined"
                updated = existing.model_copy(
                    update={
                        "canonical_hash": current_hash,
                        "schema_snapshot": snapshot,
                        "status": "trusted",
                        "diff_lines": [],
                        "suspicious_unicode": suspicious,
                        "last_seen_at": now,
                    }
                )
                await self._registry.upsert_tool(updated)
                if was_quarantined:
                    await self._registry.insert_event(
                        tool_name=tool.name,
                        event_type="restored",
                        old_hash=existing.canonical_hash,
                        new_hash=current_hash,
                        diff_lines=[],
                        actor=actor,
                        created_at=now,
                    )
                    summary.restored += 1
                else:
                    summary.unchanged += 1
                continue

            # Drift detected! Quarantine and preserve the original pinned snapshot.
            diff_lines = compute_schema_diff(existing.pinned_snapshot, snapshot)
            hash_changed_since_last = current_hash != existing.canonical_hash
            updated = existing.model_copy(
                update={
                    "canonical_hash": current_hash,
                    "schema_snapshot": snapshot,
                    "status": "quarantined",
                    "diff_lines": diff_lines,
                    "suspicious_unicode": suspicious,
                    "last_seen_at": now,
                }
            )
            await self._registry.upsert_tool(updated)
            if existing.status != "quarantined" or hash_changed_since_last:
                await self._registry.insert_event(
                    tool_name=tool.name,
                    event_type="drifted",
                    old_hash=existing.pinned_hash,
                    new_hash=current_hash,
                    diff_lines=diff_lines,
                    actor=actor,
                    created_at=now,
                )
                logger.warning(
                    "RUG-PULL DETECTED: tool %r quarantined (pinned=%s current=%s)",
                    tool.name,
                    existing.pinned_hash[:12],
                    current_hash[:12],
                )
            summary.quarantined += 1
            summary.drifted_tools.append(tool.name)

        await self.load_cache()
        return summary

    def is_quarantined(self, full_tool_name: str) -> bool:
        return full_tool_name in self._quarantined_cache

    def ensure_trusted(self, full_tool_name: str) -> None:
        """Fail-closed check blocking execution of any quarantined tool."""
        if full_tool_name in self._quarantined_cache:
            raise SchemaQuarantinedError(
                f"Tool {full_tool_name!r} is quarantined because its schema changed "
                "from the pinned SHA-256 hash. Inspect /api/tools diff and approve."
            )

    def filter_trusted(self, tools: list[types.Tool]) -> list[types.Tool]:
        """Hide quarantined tools from LLMs so poisoned descriptions never load."""
        if not self._quarantined_cache:
            return tools
        return [t for t in tools if t.name not in self._quarantined_cache]

    async def approve_hash(
        self,
        tool_name: str,
        *,
        expected_hash: str,
        actor: str = "operator",
    ) -> ToolSchemaRecord:
        """Re-pin a tool only if its current hash matches ``expected_hash``."""
        existing = await self._registry.get_tool(tool_name)
        if existing is None:
            raise KeyError(f"Tool {tool_name!r} not found in schema registry.")

        expected = expected_hash.lower()
        if existing.canonical_hash.lower() != expected:
            raise ConflictError(
                f"Schema hash changed again before approval for {tool_name!r}. "
                f"Expected {expected[:12]}, current is {existing.canonical_hash[:12]}."
            )

        now = utc_now_iso()
        updated = existing.model_copy(
            update={
                "pinned_hash": existing.canonical_hash,
                "pinned_snapshot": existing.schema_snapshot,
                "status": "trusted",
                "diff_lines": [],
                "approved_at": now,
                "approved_by": actor,
            }
        )
        await self._registry.upsert_tool(updated)
        await self._registry.insert_event(
            tool_name=tool_name,
            event_type="approved",
            old_hash=existing.pinned_hash,
            new_hash=existing.canonical_hash,
            diff_lines=existing.diff_lines,
            actor=actor,
            created_at=now,
        )
        await self.load_cache()
        return updated
