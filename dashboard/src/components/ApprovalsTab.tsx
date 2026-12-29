import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, RefreshCw, XCircle } from "lucide-react";

import { api } from "../api";
import type { ApprovalRecord } from "../types";

interface Props {
  refreshKey: number;
  onCountChange: (count: number) => void;
}

function formatCountdown(expiresAt: string, nowMs: number): string {
  const diff = Math.floor((new Date(expiresAt).getTime() - nowMs) / 1000);
  if (diff <= 0) return "expired";
  return `${diff}s left`;
}

export function ApprovalsTab({ refreshKey, onCountChange }: Props) {
  const [items, setItems] = useState<ApprovalRecord[]>([]);
  const [filter, setFilter] = useState("pending");
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const load = useCallback(async () => {
    try {
      setError(null);
      const rows = await api.listApprovals(filter || undefined);
      setItems(rows);
      if (filter === "pending") {
        onCountChange(rows.length);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load approvals.");
    }
  }, [filter, onCountChange]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const decide = async (id: string, approve: boolean) => {
    setError(null);
    try {
      await api.decideApproval(id, approve, notes[id] ?? "");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Decision failed.");
      await load();
    }
  };

  return (
    <>
      <div className="toolbar">
        <select value={filter} onChange={(e) => setFilter(e.target.value)}>
          <option value="pending">Pending</option>
          <option value="">All history</option>
          <option value="approved">Approved</option>
          <option value="denied">Denied</option>
          <option value="expired">Expired</option>
          <option value="cancelled">Cancelled</option>
        </select>
        <button className="btn" onClick={() => void load()}>
          <RefreshCw size={14} /> Refresh
        </button>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {items.length === 0 ? (
        <div className="card empty">No {filter || ""} approval requests.</div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          {items.map((ap) => (
            <div key={ap.id} className="card">
              <div className="toolbar" style={{ marginBottom: 8 }}>
                <span className={`pill ${ap.risk_level}`}>{ap.risk_level}</span>
                <span className={`pill ${ap.status}`}>{ap.status}</span>
                <span className="mono" style={{ fontWeight: 700 }}>
                  {ap.tool_name}
                </span>
                <span className="mono" style={{ color: "var(--muted)" }}>
                  rule={ap.rule_id}
                </span>
                {ap.status === "pending" && (
                  <span
                    className="mono"
                    style={{ marginLeft: "auto", color: "var(--warn)" }}
                  >
                    {formatCountdown(ap.expires_at, nowMs)}
                  </span>
                )}
              </div>

              <div style={{ color: "var(--text)", marginBottom: 6 }}>{ap.reason}</div>
              {ap.triage_summary && (
                <div style={{ color: "var(--purple)", fontSize: 12, marginBottom: 6 }}>
                  Triage: {ap.triage_summary}
                </div>
              )}

              <pre className="code-box">
                {JSON.stringify(ap.request_args, null, 2)}
              </pre>

              {ap.status === "pending" ? (
                <div className="toolbar" style={{ marginTop: 10 }}>
                  <input
                    placeholder="Optional reviewer note..."
                    value={notes[ap.id] ?? ""}
                    onChange={(e) =>
                      setNotes((prev) => ({ ...prev, [ap.id]: e.target.value }))
                    }
                    style={{ flex: 1, minWidth: 200 }}
                  />
                  <button
                    className="btn success"
                    onClick={() => void decide(ap.id, true)}
                  >
                    <CheckCircle2 size={14} /> Approve
                  </button>
                  <button
                    className="btn danger"
                    onClick={() => void decide(ap.id, false)}
                  >
                    <XCircle size={14} /> Deny
                  </button>
                </div>
              ) : (
                <div className="mono" style={{ color: "var(--muted)", marginTop: 8 }}>
                  decided_by={ap.decided_by ?? "-"}
                  {ap.decision_note ? ` · note="${ap.decision_note}"` : ""}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </>
  );
}
