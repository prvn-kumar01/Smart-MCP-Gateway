import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  BarChart3,
  KeyRound,
  ShieldAlert,
  ShieldCheck,
  Wrench,
} from "lucide-react";

import { api, connectEventStream, getSavedToken, saveToken } from "./api";
import { ApprovalsTab } from "./components/ApprovalsTab";
import { EvalsTab } from "./components/EvalsTab";
import { InspectorTab } from "./components/InspectorTab";
import { ToolsTab } from "./components/ToolsTab";
import type {
  ApprovalRecord,
  GatewayEvent,
  HealthResponse,
  TraceSummary,
} from "./types";

type TabKey = "inspector" | "approvals" | "tools" | "evals";

const TAB_TITLES: Record<TabKey, string> = {
  inspector: "Live Trace Inspector & Replay",
  approvals: "HITL Approvals Queue",
  tools: "Tools, Schema Drift & Router Playground",
  evals: "Router Benchmarks & Token Savings",
};

export default function App() {
  const [tab, setTab] = useState<TabKey>("inspector");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [wsState, setWsState] = useState<"live" | "reconnecting" | "offline">(
    "offline",
  );
  const [pendingCount, setPendingCount] = useState(0);
  const [latestTrace, setLatestTrace] = useState<TraceSummary | null>(null);
  const [approvalBump, setApprovalBump] = useState(0);
  const [toolsBump, setToolsBump] = useState(0);
  const [showKeyBox, setShowKeyBox] = useState(false);
  const [keyDraft, setKeyDraft] = useState(getSavedToken());

  const refreshShell = useCallback(async () => {
    try {
      const h = await api.health();
      setHealth(h);
    } catch {
      setHealth(null);
    }
    try {
      const pending = await api.listApprovals("pending");
      setPendingCount(pending.length);
    } catch {
      // Ignore if auth key not set yet.
    }
  }, []);

  useEffect(() => {
    void refreshShell();
    const id = window.setInterval(() => void refreshShell(), 15000);
    return () => window.clearInterval(id);
  }, [refreshShell]);

  useEffect(() => {
    const handleEvent = (ev: GatewayEvent) => {
      if (ev.type === "trace_completed" && ev.data) {
        const t = ev.data as unknown as TraceSummary;
        setLatestTrace(t);
      } else if (ev.type === "approval_requested") {
        setApprovalBump((x) => x + 1);
        setPendingCount((c) => c + 1);
      } else if (ev.type === "approval_resolved") {
        setApprovalBump((x) => x + 1);
        const rec = ev.data as unknown as ApprovalRecord | undefined;
        if (rec && rec.status !== "pending") {
          void api
            .listApprovals("pending")
            .then((rows) => setPendingCount(rows.length))
            .catch(() => undefined);
        }
      } else if (ev.type === "schema_drifted" || ev.type === "schema_approved") {
        setToolsBump((x) => x + 1);
      } else if (ev.type === "connected") {
        // Resync state missed while disconnected.
        void refreshShell();
        setApprovalBump((x) => x + 1);
        setToolsBump((x) => x + 1);
      }
    };

    const disconnect = connectEventStream(handleEvent, setWsState);
    return disconnect;
  }, [refreshShell]);

  const handleSaveKey = () => {
    saveToken(keyDraft);
    setShowKeyBox(false);
    window.location.reload();
  };

  const healthDot =
    health?.status === "ok"
      ? "ok"
      : health?.status === "degraded"
        ? "warn"
        : "err";
  const wsDot =
    wsState === "live" ? "ok" : wsState === "reconnecting" ? "warn" : "err";

  return (
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-icon">
            <ShieldCheck size={18} />
          </div>
          <div>
            <h1>Smart MCP Gateway</h1>
            <span>Proxy · Router · Debugger</span>
          </div>
        </div>

        <nav className="nav">
          <button
            className={`nav-btn ${tab === "inspector" ? "active" : ""}`}
            onClick={() => setTab("inspector")}
          >
            <Activity size={16} />
            Live Inspector
          </button>
          <button
            className={`nav-btn ${tab === "approvals" ? "active" : ""}`}
            onClick={() => setTab("approvals")}
          >
            <ShieldAlert size={16} />
            Approvals Queue
            {pendingCount > 0 && (
              <span className="badge-count">{pendingCount}</span>
            )}
          </button>
          <button
            className={`nav-btn ${tab === "tools" ? "active" : ""}`}
            onClick={() => setTab("tools")}
          >
            <Wrench size={16} />
            Tools & Drift
          </button>
          <button
            className={`nav-btn ${tab === "evals" ? "active" : ""}`}
            onClick={() => setTab("evals")}
          >
            <BarChart3 size={16} />
            Router Evals
          </button>
        </nav>

        <div className="sidebar-footer">
          <div className="status-row">
            <span>
              <span className={`dot ${healthDot}`} />
              Gateway
            </span>
            <span className="mono">{health?.status ?? "offline"}</span>
          </div>
          <div className="status-row">
            <span>
              <span className={`dot ${wsDot}`} />
              Stream
            </span>
            <span className="mono">{wsState}</span>
          </div>
          <button className="btn" onClick={() => setShowKeyBox((v) => !v)}>
            <KeyRound size={14} />
            {getSavedToken() ? "API Key Saved" : "Set API Key"}
          </button>
          {showKeyBox && (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <input
                type="password"
                placeholder="Bearer token (if auth on)"
                value={keyDraft}
                onChange={(e) => setKeyDraft(e.target.value)}
              />
              <button className="btn primary" onClick={handleSaveKey}>
                Save & Reconnect
              </button>
            </div>
          )}
        </div>
      </aside>

      <main className="main">
        <header className="topbar">
          <h2>{TAB_TITLES[tab]}</h2>
          <div className="toolbar">
            {health && (
              <span className="mono" style={{ color: "var(--muted)" }}>
                mode={health.routing_mode}/{health.routing_strategy} · dropped=
                {health.dropped_traces}
              </span>
            )}
          </div>
        </header>

        <div className="content">
          {tab === "inspector" && <InspectorTab latestTrace={latestTrace} />}
          {tab === "approvals" && (
            <ApprovalsTab
              refreshKey={approvalBump}
              onCountChange={setPendingCount}
            />
          )}
          {tab === "tools" && <ToolsTab refreshKey={toolsBump} />}
          {tab === "evals" && <EvalsTab />}
        </div>
      </main>
    </div>
  );
}
