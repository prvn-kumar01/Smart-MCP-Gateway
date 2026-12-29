import { useCallback, useEffect, useState } from "react";
import { Play } from "lucide-react";

import { api } from "../api";
import type { EvalRunRecord, RoutingStrategy } from "../types";

export function EvalsTab() {
  const [runs, setRuns] = useState<EvalRunRecord[]>([]);
  const [strategy, setStrategy] = useState<RoutingStrategy>("bm25");
  const [topK, setTopK] = useState(5);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setError(null);
      setRuns(await api.listEvalRuns());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load eval runs.");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleRun = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.runEval(strategy, topK);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Eval failed.");
    } finally {
      setBusy(false);
    }
  };

  const latest = runs[0] ?? null;
  const maxTokens = latest ? Math.max(1, latest.avg_full_tokens) : 1;

  return (
    <>
      <div className="toolbar">
        <select
          value={strategy}
          onChange={(e) => setStrategy(e.target.value as RoutingStrategy)}
        >
          <option value="bm25">bm25 (SQLite FTS5)</option>
          <option value="hybrid">hybrid (RRF + FastEmbed if installed)</option>
        </select>
        <select
          value={topK}
          onChange={(e) => setTopK(Number(e.target.value))}
        >
          <option value={3}>top_k = 3</option>
          <option value={5}>top_k = 5</option>
        </select>
        <button
          className="btn primary"
          disabled={busy}
          onClick={() => void handleRun()}
        >
          <Play size={14} /> {busy ? "Running..." : "Run 60-Tool Benchmark"}
        </button>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {latest && (
        <>
          <div className="kpi-grid">
            <div className="kpi">
              <div className="label">Recall@{latest.k}</div>
              <div className="value" style={{ color: "var(--ok)" }}>
                {(latest.recall_at_k * 100).toFixed(1)}%
              </div>
              <div className="sub">{latest.query_count} labeled queries</div>
            </div>
            <div className="kpi">
              <div className="label">MRR</div>
              <div className="value">{latest.mrr.toFixed(2)}</div>
              <div className="sub">Precision@{latest.k} = {latest.precision_at_k}</div>
            </div>
            <div className="kpi">
              <div className="label">Token Savings</div>
              <div className="value" style={{ color: "var(--accent)" }}>
                {latest.token_savings_pct.toFixed(1)}%
              </div>
              <div className="sub">
                {latest.avg_full_tokens} → {latest.avg_routed_tokens} tok/turn
              </div>
            </div>
            <div className="kpi">
              <div className="label">Routing Latency</div>
              <div className="value">{latest.avg_latency_ms.toFixed(2)}ms</div>
              <div className="sub">p95 = {latest.p95_latency_ms.toFixed(2)}ms</div>
            </div>
          </div>

          <div className="card">
            <strong style={{ fontSize: 12, color: "var(--muted)" }}>
              PROMPT TOKEN FOOTPRINT COMPARISON ({latest.catalog_size} TOOLS)
            </strong>
            <svg viewBox="0 0 600 96" style={{ width: "100%", marginTop: 10 }}>
              <text x="0" y="22" fill="#8b96ad" fontSize="12">
                Full Catalog ({latest.avg_full_tokens} tok)
              </text>
              <rect x="0" y="30" width="580" height="18" rx="6" fill="#242b3a" />
              <rect x="0" y="30" width="580" height="18" rx="6" fill="#f87171" opacity="0.8" />

              <text x="0" y="68" fill="#8b96ad" fontSize="12">
                Routed Top-{latest.k} ({latest.avg_routed_tokens} tok)
              </text>
              <rect x="0" y="76" width="580" height="18" rx="6" fill="#242b3a" />
              <rect
                x="0"
                y="76"
                width={Math.max(8, (latest.avg_routed_tokens / maxTokens) * 580)}
                height="18"
                rx="6"
                fill="#34d399"
              />
            </svg>
          </div>
        </>
      )}

      <div className="card" style={{ padding: 0, overflow: "hidden" }}>
        <table>
          <thead>
            <tr>
              <th>Strategy</th>
              <th>k</th>
              <th>Recall@k</th>
              <th>MRR</th>
              <th>Avg Latency</th>
              <th>Tokens Saved</th>
              <th>Failures</th>
            </tr>
          </thead>
          <tbody>
            {runs.length === 0 ? (
              <tr>
                <td colSpan={7} className="empty">
                  Click "Run 60-Tool Benchmark" to measure routing accuracy & savings.
                </td>
              </tr>
            ) : (
              runs.map((r, i) => (
                <tr key={r.id ?? i}>
                  <td className="mono">{r.strategy}</td>
                  <td className="mono">{r.k}</td>
                  <td className="mono">{(r.recall_at_k * 100).toFixed(1)}%</td>
                  <td className="mono">{r.mrr.toFixed(2)}</td>
                  <td className="mono">{r.avg_latency_ms.toFixed(2)}ms</td>
                  <td className="mono" style={{ color: "var(--ok)" }}>
                    {r.token_savings_pct.toFixed(1)}%
                  </td>
                  <td className="mono">{r.failures.length}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </>
  );
}
