export type TraceStatus = "ok" | "error" | "timeout" | "blocked";
export type SchemaStatus = "trusted" | "quarantined";
export type ApprovalStatus = "pending" | "approved" | "denied" | "expired" | "cancelled";
export type RiskLevel = "low" | "medium" | "high" | "critical";
export type RoutingStrategy = "bm25" | "vector" | "hybrid";

export interface HealthResponse {
  status: "ok" | "degraded" | "down";
  auth_enabled: boolean;
  routing_mode: string;
  routing_strategy: string;
  dropped_traces: number;
  upstreams: Record<
    string,
    { status: string; transport: string; tool_count: number; error: string | null }
  >;
}

export interface TraceSummary {
  trace_id: string;
  parent_trace_id: string | null;
  client_id: string;
  server_name: string | null;
  tool_name: string;
  status: TraceStatus;
  latency_ms: number;
  token_estimate: number;
  is_replay: boolean;
  created_at: string;
}

export interface TraceRecord extends TraceSummary {
  raw_tool_name: string | null;
  request_args: Record<string, unknown>;
  response_body: Record<string, unknown> | null;
  error_body: Record<string, unknown> | null;
  stage_timings_ms: Record<string, number>;
  policy_decision: {
    action: string;
    rule_id: string;
    reason: string;
    risk_level: RiskLevel;
  } | null;
  guard_findings: {
    redacted_secrets: string[];
    redacted_pii: string[];
    injection_flags: string[];
    wrapped_untrusted: boolean;
  } | null;
}

export interface TracePage {
  items: TraceSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface ReplayResponse {
  original_trace_id: string;
  replay_trace_id: string;
  status: TraceStatus;
  latency_ms: number;
  original_response: Record<string, unknown> | null;
  replay_response: Record<string, unknown> | null;
  replay_error: Record<string, unknown> | null;
  diff_lines: string[];
}

export interface ApprovalRecord {
  id: string;
  trace_id: string;
  client_id: string;
  tool_name: string;
  request_args: Record<string, unknown>;
  rule_id: string;
  reason: string;
  risk_level: RiskLevel;
  triage_summary: string | null;
  status: ApprovalStatus;
  decided_by: string | null;
  decision_note: string | null;
  created_at: string;
  expires_at: string;
  decided_at: string | null;
}

export interface ToolSchemaRecord {
  tool_name: string;
  server_name: string;
  raw_tool_name: string;
  canonical_hash: string;
  pinned_hash: string;
  status: SchemaStatus;
  schema_snapshot: Record<string, unknown>;
  pinned_snapshot: Record<string, unknown>;
  diff_lines: string[];
  suspicious_unicode: string[];
  first_seen_at: string;
  last_seen_at: string;
  approved_at: string | null;
  approved_by: string | null;
}

export interface SchemaEventRecord {
  id: number;
  tool_name: string;
  event_type: string;
  old_hash: string | null;
  new_hash: string;
  diff_lines: string[];
  actor: string;
  created_at: string;
}

export interface ToolDiffResponse {
  tool_name: string;
  status: SchemaStatus;
  pinned_hash: string;
  current_hash: string;
  diff_lines: string[];
  suspicious_unicode: string[];
  events: SchemaEventRecord[];
}

export interface ToolSearchHit {
  tool_name: string;
  description: string;
  score: number;
  bm25_rank: number | null;
  vector_rank: number | null;
  input_schema: Record<string, unknown>;
}

export interface ToolSearchResponse {
  query: string;
  strategy: RoutingStrategy;
  latency_ms: number;
  tokens_full_catalog: number;
  tokens_returned: number;
  token_savings_pct: number;
  hits: ToolSearchHit[];
}

export interface EvalRunRecord {
  id: number | null;
  strategy: RoutingStrategy;
  k: number;
  query_count: number;
  catalog_size: number;
  recall_at_k: number;
  precision_at_k: number;
  mrr: number;
  avg_latency_ms: number;
  p95_latency_ms: number;
  avg_full_tokens: number;
  avg_routed_tokens: number;
  token_savings_pct: number;
  failures: Array<{ query: string; expected: string[]; predicted: string[] }>;
  created_at: string;
}

export interface GatewayEvent {
  type:
    | "connected"
    | "ping"
    | "trace_completed"
    | "approval_requested"
    | "approval_resolved"
    | "schema_drifted"
    | "schema_approved";
  timestamp: string;
  data?: Record<string, unknown>;
}
