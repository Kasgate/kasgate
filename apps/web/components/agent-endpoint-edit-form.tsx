"use client";

import { Loader2 } from "lucide-react";
import { useId, useState, type FormEvent } from "react";
import { agentEditDraft, buildAgentEditPayload, validateAgentEdit } from "@/lib/agent-endpoint-edit";
import {
  AGENT_CATEGORIES,
  AGENT_CONNECTION_LABELS,
  AGENT_CONNECTION_TYPES,
  AGENT_DESCRIPTION_MAX,
  AGENT_FRAMEWORK_MAX,
  AGENT_FRAMEWORK_SUGGESTIONS,
  AGENT_LOGO_URL_MAX,
  AGENT_NAME_MAX,
  agentCategoryLabel,
  isAgentConnectionType,
  type AgentListingDraft,
} from "@/lib/seller-agent-listing";
import type { EndpointRead, EndpointUpdate } from "@/lib/types";
import { ErrorBanner, Field } from "./ui";

export function AgentEndpointEditForm({
  initial,
  busy,
  error,
  onSubmit,
  onCancel,
}: {
  initial: EndpointRead;
  busy: boolean;
  error: string | null;
  onSubmit: (payload: EndpointUpdate) => void;
  onCancel: () => void;
}) {
  const uid = useId();
  const [draft, setDraft] = useState<AgentListingDraft>(() => agentEditDraft(initial));
  const [touched, setTouched] = useState(false);
  const errors = validateAgentEdit(draft);
  const show = (key: string) => (touched ? (errors[key] ?? null) : null);
  const set = (key: keyof AgentListingDraft) => (value: string) => setDraft((d) => ({ ...d, [key]: value }));

  function submit(event: FormEvent) {
    event.preventDefault();
    setTouched(true);
    const payload = buildAgentEditPayload(draft);
    if (payload) onSubmit(payload);
  }

  return (
    <form onSubmit={submit} className="space-y-5" noValidate data-agent-edit-form="">
      <ErrorBanner message={error} />
      <Field label="Name" htmlFor={`${uid}-name`} error={show("name")}>
        <input id={`${uid}-name`} className="input" value={draft.name} onChange={(e) => set("name")(e.target.value)} maxLength={AGENT_NAME_MAX} autoComplete="off" />
      </Field>
      <div className="grid gap-5 sm:grid-cols-2">
        <Field label="Framework (optional)" htmlFor={`${uid}-fw`} error={show("framework")}>
          <input id={`${uid}-fw`} className="input" list={`${uid}-fw-list`} value={draft.framework} onChange={(e) => set("framework")(e.target.value)} maxLength={AGENT_FRAMEWORK_MAX} autoComplete="off" />
          <datalist id={`${uid}-fw-list`}>
            {AGENT_FRAMEWORK_SUGGESTIONS.map((f) => <option key={f} value={f} />)}
          </datalist>
        </Field>
        <Field label="Category (optional)" htmlFor={`${uid}-cat`} error={show("category")}>
          <select id={`${uid}-cat`} className="input" value={draft.category} onChange={(e) => set("category")(e.target.value)}>
            <option value="">Choose a category</option>
            {AGENT_CATEGORIES.map((c) => <option key={c} value={c}>{agentCategoryLabel(c)}</option>)}
          </select>
        </Field>
      </div>
      <Field label="Connection type" htmlFor={`${uid}-conn`} error={show("connectionType")}>
        <select id={`${uid}-conn`} className="input" value={draft.connectionType} onChange={(e) => set("connectionType")(e.target.value)}>
          {!isAgentConnectionType(draft.connectionType) ? <option value="">Choose a connection type</option> : null}
          {AGENT_CONNECTION_TYPES.map((c) => <option key={c} value={c}>{AGENT_CONNECTION_LABELS[c]}</option>)}
        </select>
      </Field>
      <Field label="Logo URL (optional)" htmlFor={`${uid}-logo`} error={show("logoUrl")}>
        <input id={`${uid}-logo`} className="input font-mono" value={draft.logoUrl} onChange={(e) => set("logoUrl")(e.target.value)} maxLength={AGENT_LOGO_URL_MAX} inputMode="url" autoComplete="off" spellCheck={false} />
      </Field>
      <Field label="Description (optional)" htmlFor={`${uid}-desc`} error={show("description")} hint={`Up to ${AGENT_DESCRIPTION_MAX} characters.`}>
        <textarea id={`${uid}-desc`} className="input min-h-24" value={draft.description} onChange={(e) => set("description")(e.target.value)} maxLength={AGENT_DESCRIPTION_MAX} />
      </Field>
      <Field label="Agent URL (optional)" htmlFor={`${uid}-url`} error={show("upstreamUrl")} hint="Without an agent URL, this listing is a profile only and is not charged.">
        <input id={`${uid}-url`} className="input font-mono" value={draft.upstreamUrl ?? ""} onChange={(e) => set("upstreamUrl")(e.target.value)} placeholder="https://api.example.com/agent" inputMode="url" autoComplete="off" spellCheck={false} />
      </Field>
      <Field label="Visibility" htmlFor={`${uid}-vis`} error={show("visibility")}>
        <select id={`${uid}-vis`} className="input" value={draft.visibility} onChange={(e) => set("visibility")(e.target.value)}>
          <option value="public">Public</option>
          <option value="private">Private</option>
        </select>
      </Field>
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-secondary" onClick={onCancel} disabled={busy}>Cancel</button>
        <button type="submit" className="btn-primary" disabled={busy}>
          {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
          Save changes
        </button>
      </div>
    </form>
  );
}
