import type { EndpointRead, EndpointUpdate } from "./types";
import { checkListingUpstreamUrl } from "./seller-listing";
import {
  agentMethods,
  isAgentConnectionType,
  isAgentVisibility,
  validateAgentListing,
  type AgentListingDraft,
} from "./seller-agent-listing";

type AgentListingInfo = Pick<EndpointRead, "listing_type" | "upstream_url" | "chargeable">;

/** Agent listings that buyers cannot pay for. API listings never match. */
export function isProfileOnlyAgent(endpoint: AgentListingInfo): boolean {
  return endpoint.listing_type === "agent" && (endpoint.chargeable === false || !endpoint.upstream_url?.trim());
}

export function endpointVisibility(endpoint: Pick<EndpointRead, "visibility" | "is_public_listed">): "public" | "private" {
  if (endpoint.visibility === "public" || endpoint.visibility === "private") return endpoint.visibility;
  return endpoint.is_public_listed ? "public" : "private";
}

export function agentEditDraft(endpoint: EndpointRead): AgentListingDraft {
  const a = endpoint.agent;
  return {
    name: a?.name ?? endpoint.name,
    framework: a?.framework ?? "",
    category: a ? (a.category ?? "") : (endpoint.category ?? ""),
    connectionType: a?.connection_type ?? "",
    logoUrl: a?.logo_url ?? "",
    description: a ? (a.description ?? "") : (endpoint.description ?? ""),
    visibility: endpointVisibility(endpoint),
    upstreamUrl: endpoint.upstream_url ?? "",
  };
}

export function validateAgentEdit(draft: AgentListingDraft): Record<string, string> {
  return validateAgentListing({ ...draft, price: "" });
}

export function buildAgentEditPayload(draft: AgentListingDraft): EndpointUpdate | null {
  if (Object.keys(validateAgentEdit(draft)).length > 0) return null;
  if (!isAgentConnectionType(draft.connectionType) || !isAgentVisibility(draft.visibility)) return null;
  const opt = (v: string) => (v.trim() === "" ? null : v.trim());
  const payload: EndpointUpdate = {
    agent: {
      name: draft.name.trim(),
      framework: opt(draft.framework),
      category: opt(draft.category),
      connection_type: draft.connectionType,
      logo_url: opt(draft.logoUrl),
      description: opt(draft.description),
    },
    visibility: draft.visibility,
  };
  const upstream = (draft.upstreamUrl ?? "").trim();
  if (upstream !== "") {
    const check = checkListingUpstreamUrl(upstream, draft.visibility === "public");
    if (!check.ok) return null;
    payload.upstream_url = upstream;
    payload.allowed_methods = agentMethods(draft.connectionType) as EndpointUpdate["allowed_methods"];
  }
  return payload;
}
