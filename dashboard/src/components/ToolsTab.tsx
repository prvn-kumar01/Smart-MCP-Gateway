import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, RefreshCw, Search, ShieldCheck } from "lucide-react";

import { api } from "../api";
import type {
  ToolDiffResponse,
  ToolSchemaRecord,
  ToolSearchResponse,
} from "../types";

interface Props {
  refreshKey: number;
}

export function ToolsTab({ refreshKey }: Props) {
  const [tools, setTools] = useState<ToolSchemaRecord[]>([]);
  const [query, setQuery] = useState("");
  const [searchRes, setSearchRes] = useState<ToolSearchResponse | null>(null);
  const [diff, setDiff] = useState<ToolDiffResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setError(null);
      setTools(await api.listTools());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load tools.");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const handleResync = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.resyncTools();
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Resync failed.");
    } finally {
      setBusy(false);
    }
  };

  const handleSearch = async () => {
    if (!query.trim()) return;
    setError(null);
    try {
      setSearchRes(await api.searchTools(query.trim(), 5));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Search failed.");
    }
  };

  const openDiff = async (toolName: string) => {
    setError(null);
    try {
      setDiff(await api.getToolDiff(toolName));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load diff.");
    }
  };

  const approveHash = async () => {
    if (!diff) return;
    setError(null);
    try {
      await api.approveToolHash(diff.tool_name, diff.current_hash);
      setDiff(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Approval failed.");
    }
  };

  return (
    <>
      <div className="card">
        <strong style={{ fontSize: 12, color: "var(--muted)" }}>
          ROUTER PLAYGROUND (POST /api/tools/search)
        </strong>
        <div className="toolbar" style={{ marginTop: 8 }}>
          <input
            placeholder="Try: 'create a note' or 'add two numbers'"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && void handleSearch()}
            style={{ flex: 1, minWidth: 240 }}
          />
          <button className="btn primary" onClick={() => void handleSearch()}>
            <Search size={14} /> Discover Top-5
          </button>
          <button className="btn" disabled={busy} onClick={() => void handleResync()}>
            <RefreshCw size={14} /> {busy ? "Syncing..." : "Resync Upstreams"}
          </button>
        </div>

        {searchRes && (
          <div style={{ marginTop: 12 }}>
            <div className="mono" style={{ color: "var(--ok)", marginBottom: 6 }}>
              {searchRes.strategy} · {searchRes.latency_ms.toFixed(2)}ms ·{" "}
              {searchRes.tokens_full_catalog} → {searchRes.tokens_returned} tokens (
              {searchRes.token_savings_pct.toFixed(1)}% saved)
            </div>
            {searchRes.hits.length === 0 ? (
              <div style={{ color: "var(--muted)" }}>No matching allowed tools.</div>
            ) : (
              searchRes.hits.map((hit, idx) => (
                <div
                  key={hit.tool_name}
                  style={{
                    padding: "6px 0",
                    borderTop: "1px solid var(--border)",
                    display: "flex",
                    gap: 10,
                  }}
                >
                  <span className="mono" style={{ color: "var(--accent)" }}>
                    #{idx + 1}
                  </span>
                  <span className="mono">{hit.tool_name}</span>
                  <span style={{ color: "var(--muted)", fontSize: 12 }}>
                    {hit.description}
                  </span>
                </div>
              ))
            )}
          </div>
        )}
      </div>

      {error && <div className="error-banner">{error}</div>}

      <div className="split">
        <div className="card" style={{ padding: 0, overflow: "hidden" }}>
          <table>
            <thead>
              <tr>
                <th>Status</th>
                <th>Tool</th>
                <th>Pinned SHA-256</th>
                <th>Alerts</th>
              </tr>
            </thead>
            <tbody>
              {tools.length === 0 ? (
                <tr>
                  <td colSpan={4} className="empty">
                    No tools registered yet.
                  </td>
                </tr>
              ) : (
                tools.map((t) => (
                  <tr
                    key={t.tool_name}
                    className="clickable"
                    onClick={() => void openDiff(t.tool_name)}
                  >
                    <td>
                      <span className={`pill ${t.status}`}>{t.status}</span>
                    </td>
                    <td className="mono">{t.tool_name}</td>
                    <td className="mono" style={{ color: "var(--muted)" }}>
                      {t.pinned_hash.slice(0, 12)}…
                    </td>
                    <td>
                      {t.suspicious_unicode.length > 0 && (
                        <span className="pill high">
                          <AlertTriangle size={11} /> Unicode
                        </span>
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="card">
          {!diff ? (
            <div className="empty">
              Select a tool to inspect its SHA-256 pin, drift diff & audit events.
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <div className="toolbar">
                <span className={`pill ${diff.status}`}>{diff.status}</span>
                <span className="mono" style={{ fontWeight: 700 }}>
                  {diff.tool_name}
                </span>
              </div>
              <div className="mono" style={{ color: "var(--muted)", fontSize: 11 }}>
                pinned: {diff.pinned_hash.slice(0, 24)}…
                <br />
                current: {diff.current_hash.slice(0, 24)}…
              </div>
              {diff.suspicious_unicode.length > 0 && (
                <div className="error-banner">
                  Hidden Unicode detected: {diff.suspicious_unicode.join(", ")}
                </div>
              )}
              {diff.diff_lines.length > 0 ? (
                <>
                  <div className="diff-box">
                    {diff.diff_lines.map((line, i) => (
                      <div
                        key={i}
                        className={`diff-line ${
                          line.startsWith("+")
                            ? "add"
                            : line.startsWith("-")
                              ? "del"
                              : line.startsWith("@")
                                ? "hdr"
                                : ""
                        }`}
                      >
                        {line}
                      </div>
                    ))}
                  </div>
                  <button className="btn success" onClick={() => void approveHash()}>
                    <ShieldCheck size={14} /> Approve New Hash (TOCTOU checked)
                  </button>
                </>
              ) : (
                <div style={{ color: "var(--ok)", fontSize: 13 }}>
                  Matches pinned SHA-256 baseline — zero drift.
                </div>
              )}
              <div>
                <strong style={{ fontSize: 12, color: "var(--muted)" }}>
                  AUDIT EVENTS
                </strong>
                {diff.events.map((ev) => (
                  <div
                    key={ev.id}
                    className="mono"
                    style={{
                      fontSize: 11,
                      color: "var(--muted)",
                      padding: "4px 0",
                      borderTop: "1px solid var(--border)",
                    }}
                  >
                    {ev.event_type} · {ev.actor} · {ev.new_hash.slice(0, 10)}…
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </>
  );
}
