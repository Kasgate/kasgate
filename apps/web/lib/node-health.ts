import { AGENT_ROLES, type AgentRole, type NodeHealth } from "./types";

export type NodeHealthState = "synced" | "syncing" | "down";

export interface NodeHealthView {
  state: NodeHealthState;
  latencyMs?: number;
  /** Fraction 0-1 of successful checks in the last 24 hours. */
  uptime24h?: number;
  lastCheckedAt?: string;
}

/**
 * kasrelay-v1 node_health: true is Synced, false is Syncing, null with last_checked_at set is Down
 * (the last check failed). All-null (never checked), absent or malformed data shows no badge.
 */
export function readNodeHealth(raw: NodeHealth | null | undefined): NodeHealthView | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as unknown as Record<string, unknown>;
  const checkedAt = typeof r.last_checked_at === "string" && !Number.isNaN(Date.parse(r.last_checked_at)) ? r.last_checked_at : undefined;

  let state: NodeHealthState;
  if (r.is_synced === true) state = "synced";
  else if (r.is_synced === false) state = "syncing";
  else if (r.is_synced === null && checkedAt !== undefined) state = "down";
  else return null;

  const view: NodeHealthView = { state };
  if (typeof r.latency_ms === "number" && Number.isInteger(r.latency_ms) && r.latency_ms >= 0) view.latencyMs = r.latency_ms;
  if (typeof r.uptime_24h === "number" && Number.isFinite(r.uptime_24h) && r.uptime_24h >= 0 && r.uptime_24h <= 1) view.uptime24h = r.uptime_24h;
  if (checkedAt !== undefined) view.lastCheckedAt = checkedAt;
  return view;
}

export const NODE_HEALTH_LABEL: Record<NodeHealthState, string> = { synced: "Synced", syncing: "Syncing", down: "Down" };

/** UTC so server and client render the same text. */
export function formatCheckedAt(iso: string): string {
  const d = new Date(iso);
  return `${d.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

/** Tooltip lines built only from fields the gateway sent. */
export function nodeHealthDetails(view: NodeHealthView): string[] {
  const lines: string[] = [];
  if (view.state === "down") lines.push("The last health check failed");
  if (view.state === "syncing") lines.push("The node is still catching up with the network");
  if (view.latencyMs !== undefined) lines.push(`Latency ${view.latencyMs.toLocaleString("en-US")} ms (last check)`);
  if (view.uptime24h !== undefined) lines.push(`Uptime ${(view.uptime24h * 100).toFixed(1)}% over 24 hours`);
  if (view.lastCheckedAt !== undefined) lines.push(`Last checked ${formatCheckedAt(view.lastCheckedAt)}`);
  return lines;
}

export const ROLE_LABELS: Partial<Record<AgentRole, string>> = { "kaspa-node": "Kaspa Node / RPC" };

/** Parses `?role=`: only known role tags, anything else means no filter. */
export function parseRole(value: string | string[] | null | undefined): AgentRole | null {
  const v = Array.isArray(value) ? value[0] : value;
  return typeof v === "string" && (AGENT_ROLES as readonly string[]).includes(v) ? (v as AgentRole) : null;
}
