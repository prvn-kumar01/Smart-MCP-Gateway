import { useCallback, useEffect, useState } from "react";
import { Play, RefreshCw } from "lucide-react";

import { api } from "../api";
import type { ReplayResponse, TraceRecord, TraceSummary } from "../types";

interface Props {
  latestTrace: TraceSummary | null;
}

function DiffViewer({ lines }: { lines: string[] }) {
  if (lines.length === 0) {
    return (
      <div className="mono" style={{ color: "var(--muted)", marginTop: 6 }}>
        No response difference (identical output).
      </div>
    );
  }
  return (
    <div className="diff-box" style={{ marginTop: 6 }}>
      {lines.map((line, idx) => {
        const cls = line.startsWith("+++") || line.startsWith("---") || line.startsWith("@@")
          ? "hdr"
          : line.startsWith("+")
            ? "add"
            : line.startsWith("-")
              ? "del"
              : "";
        return (
          <div key={idx} className={`diff-line ${cls}`}>
            {line}
          </div>
        );
      })}
    </div>
  );
}

export function InspectorTab({ latestTrace }: Props) {
  const [traces, setTraces] = useState<TraceSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<TraceRecord | null>(null);
  const [argsDraft, setArgsDraft] = useState("{}");
  const [confirmMutating, setConfirmMutating] = useState(false);
  const [replayRes, setReplayRes] = useState<ReplayResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setError(null);
      const page = await api.listTraces({
        status: statusFilter || undefined,
        search: search.trim() || undefined,
        limit: 100,
      });
      setTraces(page.items);
      setTotal(page.total);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load traces.");
    }
  }, [statusFilter, search]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!latestTrace) return;
    if (statusFilter && latestTrace.status !== statusFilter) return;
    if (
      search.trim() &&
      !latestTrace.tool_name.toLowerCase().includes(search.trim().toLowerCase())
    ) {
      return;
    }
    setTraces((prev) => {
      if (prev.some((t) => t.trace_id === latestTrace.trace_id)) return prev;
      return [latestTrace, ...prev].slice(0, 100);
    });
    setTotal((t) => t + 1);
  }, [latestTrace, statusFilter, search]);

  const openDetail = async (traceId: string) => {
    setError(null);
    setReplayRes(null);
    setConfirmMutating(false);
    try {
      const detail = await api.getTrace(traceId);
      setSelected(detail);
      setArgsDraft(JSON.stringify(detail.request_args, null, 2));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load trace detail.");
    }
  };

  const handleReplay = async () => {
    if (!selected) return;
    setError(null);
    setBusy(true);
    try {
      const parsed = JSON.parse(argsDraft) as Record<string, unknown>;
      const res = await api.replayTrace(selected.trace_id, {
        arguments: parsed,
        confirm_mutating: confirmMutating,
      });
      setReplayRes(res);
      void load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Replay failed.");
    } finally {
      setBusy(false);
    }
  };

  const maxStage = selected
    ? Math.max(0.01, ...Object.values(selected.stage_timings_ms))
    : 1;

  return (
    <>
      <div className="toolbar">
        <input
          placeholder="Search tool or request..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{ width: 240 }}
        />
        <select
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
        >
          <option value="">All statuses</option>
          <option value="ok">ok</option>
          <option value="error">error</option>
          <option value="timeout">timeout</option>
          <option value="blocked">blocked</option>
        </select>
        <button className="btn" onClick={() => void load()}>
          <RefreshCw size={14} /> Refresh
        </button>
        <span className="mono" style={{ color: "var(--muted)", marginLeft: "auto" }}>
          {total} traces total
        </span>
      </div>

      {error && <div className="error-banner">{error}</div>}

      <div className="split">
        <div className="card" style={{ padding: 0, overflow: "hidden" }}>
          <table>
            <thead>
              <tr>
                <th>Status</th>
                <th>Tool</th>
                <th>Client</th>
                <th>Latency</th>
                <th>Tokens</th>
              </tr>
            </thead>
            <tbody>
              {traces.length === 0 ? (
                <tr>
                  <td colSpan={5} className="empty">
                    No traces yet. Call a tool via /mcp to see live streaming!
                  </td>
                </tr>
              ) : (
                traces.map((t) => (
                  <tr
                    key={t.trace_id}
                    className="clickable"
                    onClick={() => void openDetail(t.trace_id)}
                  >
                    <td>
                      <span className={`pill ${t.status}`}>{t.status}</span>{" "}
                      {t.is_replay && <span className="pill replay">replay</span>}
                    </td>
                    <td className="mono">{t.tool_name}</td>
                    <td style={{ color: "var(--muted)" }}>{t.client_id}</td>
                    <td className="mono">{t.latency_ms.toFixed(1)}ms</td>
                    <td className="mono">{t.token_estimate}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="card">
          {!selected ? (
            <div className="empty">Click any trace row to inspect timings & replay.</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <div>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <span className={`pill ${selected.status}`}>{selected.status}</span>
                  <span className="mono" style={{ fontWeight: 700 }}>
                    {selected.tool_name}
                  </span>
                </div>
                <div className="mono" style={{ color: "var(--muted)", marginTop: 4 }}>
                  id={selected.trace_id} · {selected.latency_ms.toFixed(2)}ms
                  {selected.parent_trace_id
                    ? ` · replay of ${selected.parent_trace_id}`
                    : ""}
                </div>
              </div>

              <div>
                <strong style={{ fontSize: 12, color: "var(--muted)" }}>
                  STAGE WATERFALL
                </strong>
                <div className="waterfall">
                  {Object.entries(selected.stage_timings_ms).map(([stage, ms]) => (
                    <div key={stage} className="wf-row">
                      <span className="mono">{stage}</span>
                      <div className="wf-track">
                        <div
                          className="wf-bar"
                          style={{ width: `${Math.max(4, (ms / maxStage) * 100)}%` }}
                        />
                      </div>
                      <span className="mono" style={{ textAlign: "right" }}>
                        {ms.toFixed(2)}ms
                      </span>
                    </div>
                  ))}
                </div>
              </div>

              {selected.policy_decision && (
                <div>
                  <strong style={{ fontSize: 12, color: "var(--muted)" }}>
                    POLICY DECISION
                  </strong>
                  <pre className="code-box">
                    {JSON.stringify(selected.policy_decision, null, 2)}
                  </pre>
                </div>
              )}

              {selected.guard_findings &&
                (selected.guard_findings.injection_flags.length > 0 ||
                  selected.guard_findings.redacted_secrets.length > 0) && (
                  <div>
                    <strong style={{ fontSize: 12, color: "var(--warn)" }}>
                      RESPONSE GUARD ALERTS
                    </strong>
                    <pre className="code-box">
                      {JSON.stringify(selected.guard_findings, null, 2)}
                    </pre>
                  </div>
                )}

              <div>
                <strong style={{ fontSize: 12, color: "var(--muted)" }}>
                  REPLAY ARGUMENTS (EDITABLE JSON)
                </strong>
                <textarea
                  className="mono"
                  style={{ marginTop: 6 }}
                  value={argsDraft}
                  onChange={(e) => setArgsDraft(e.target.value)}
                />
                <div className="toolbar" style={{ marginTop: 8 }}>
                  <label style={{ display: "flex", gap: 6, fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={confirmMutating}
                      onChange={(e) => setConfirmMutating(e.target.checked)}
                    />
                    confirm_mutating
                  </label>
                  <button
                    className="btn primary"
                    disabled={busy}
                    onClick={() => void handleReplay()}
                    style={{ marginLeft: "auto" }}
                  >
                    <Play size={14} /> {busy ? "Replaying..." : "Replay Call"}
                  </button>
                </div>
              </div>

              {replayRes && (
                <div>
                  <strong style={{ fontSize: 12, color: "var(--accent)" }}>
                    REPLAY DIFF ({replayRes.status} · {replayRes.latency_ms.toFixed(1)}
                    ms)
                  </strong>
                  <DiffViewer lines={replayRes.diff_lines} />
                </div>
              )}

              <div>
                <strong style={{ fontSize: 12, color: "var(--muted)" }}>
                  {selected.response_body ? "RESPONSE" : "ERROR"}
                </strong>
                <pre className="code-box">
                  {JSON.stringify(
                    selected.response_body ?? selected.error_body,
                    null,
                    2,
                  )}
                </pre>
              </div>
            </div>
          )}
        </div>
      </div>
    </>
  );
}
