import type {
  ApprovalRecord,
  EvalRunRecord,
  GatewayEvent,
  HealthResponse,
  ReplayResponse,
  RoutingStrategy,
  ToolDiffResponse,
  ToolSchemaRecord,
  ToolSearchResponse,
  TracePage,
  TraceRecord,
} from "./types";

const TOKEN_STORAGE_KEY = "mcp_gateway_api_key";

export function getSavedToken(): string {
  return localStorage.getItem(TOKEN_STORAGE_KEY) ?? "";
}

export function saveToken(token: string): void {
  if (token.trim()) {
    localStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
  } else {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
  }
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getSavedToken();
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    const text = await res.text();
    let message = `HTTP ${res.status}`;
    try {
      const parsed = JSON.parse(text) as { detail?: string };
      if (parsed.detail) message = parsed.detail;
    } catch {
      if (text) message = text;
    }
    throw new Error(message);
  }
  return (await res.json()) as T;
}

export const api = {
  health: () => apiFetch<HealthResponse>("/health"),

  listTraces: (params: { status?: string; search?: string; limit?: number } = {}) => {
    const q = new URLSearchParams();
    q.set("limit", String(params.limit ?? 100));
    if (params.status) q.set("status", params.status);
    if (params.search) q.set("search", params.search);
    return apiFetch<TracePage>(`/api/traces?${q.toString()}`);
  },

  getTrace: (traceId: string) => apiFetch<TraceRecord>(`/api/traces/${traceId}`),

  replayTrace: (
    traceId: string,
    payload: { arguments?: Record<string, unknown>; confirm_mutating?: boolean },
  ) =>
    apiFetch<ReplayResponse>(`/api/traces/${traceId}/replay`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listApprovals: (status?: string) => {
    const q = status ? `?status=${encodeURIComponent(status)}` : "";
    return apiFetch<ApprovalRecord[]>(`/api/approvals${q}`);
  },

  decideApproval: (id: string, approve: boolean, note: string) =>
    apiFetch<ApprovalRecord>(`/api/approvals/${id}/${approve ? "approve" : "deny"}`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),

  listTools: () => apiFetch<ToolSchemaRecord[]>("/api/tools"),

  resyncTools: () =>
    apiFetch<{
      pinned: number;
      unchanged: number;
      quarantined: number;
      restored: number;
      drifted_tools: string[];
    }>("/api/tools/resync", { method: "POST" }),

  getToolDiff: (toolName: string) =>
    apiFetch<ToolDiffResponse>(`/api/tools/${encodeURIComponent(toolName)}/diff`),

  approveToolHash: (toolName: string, expectedHash: string) =>
    apiFetch<ToolSchemaRecord>(
      `/api/tools/${encodeURIComponent(toolName)}/approve-hash`,
      {
        method: "POST",
        body: JSON.stringify({ expected_hash: expectedHash }),
      },
    ),

  searchTools: (query: string, topK: number, strategy?: RoutingStrategy) =>
    apiFetch<ToolSearchResponse>("/api/tools/search", {
      method: "POST",
      body: JSON.stringify({ query, top_k: topK, strategy }),
    }),

  runEval: (strategy: RoutingStrategy, topK: number) =>
    apiFetch<EvalRunRecord>("/api/evals/run", {
      method: "POST",
      body: JSON.stringify({ strategy, top_k: topK }),
    }),

  listEvalRuns: () => apiFetch<EvalRunRecord[]>("/api/evals/runs"),
};

export function connectEventStream(
  onEvent: (event: GatewayEvent) => void,
  onStatus: (state: "live" | "reconnecting" | "offline") => void,
): () => void {
  let closed = false;
  let ws: WebSocket | null = null;
  let retryMs = 500;
  let timer: number | undefined;

  const open = () => {
    if (closed) return;
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const token = getSavedToken();
    const qs = token ? `?token=${encodeURIComponent(token)}` : "";
    ws = new WebSocket(`${proto}://${window.location.host}/ws/events${qs}`);

    ws.onopen = () => {
      retryMs = 500;
      onStatus("live");
    };

    ws.onmessage = (msg) => {
      try {
        const parsed = JSON.parse(String(msg.data)) as GatewayEvent;
        onEvent(parsed);
      } catch {
        // Ignore malformed frames.
      }
    };

    ws.onclose = () => {
      if (closed) {
        onStatus("offline");
        return;
      }
      onStatus("reconnecting");
      timer = window.setTimeout(open, retryMs);
      retryMs = Math.min(retryMs * 2, 8000);
    };

    ws.onerror = () => {
      ws?.close();
    };
  };

  open();
  return () => {
    closed = true;
    if (timer !== undefined) window.clearTimeout(timer);
    ws?.close();
  };
}
