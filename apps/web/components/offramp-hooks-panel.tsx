"use client";

import { ExternalLink, Landmark, Save, Send } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import {
  checkOfframpConfigBody,
  isSafeHttpsUrl,
  isValidMinUsd,
  normalizeOfframpConfig,
  CASH_OUT_KAS_NOTE,
  CASH_OUT_KAS_PATH,
  OFFRAMP_TRIGGER_EVENTS,
  type OfframpConfigView,
  type OfframpTriggerEvent,
} from "@/lib/pay-phase-c";
import { ErrorBanner, Spinner } from "./ui";

type Status = { kind: "ok" | "error"; text: string } | null;

async function offrampFetch(url: string, method: "GET" | "PUT" | "POST", body?: unknown): Promise<{ status: number; data: unknown }> {
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    cache: "no-store",
    headers: method === "GET" ? undefined : { "Content-Type": "application/json" },
    body: method === "GET" ? undefined : JSON.stringify(body ?? {}),
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  return { status: res.status, data };
}

function errorText(data: unknown, fallback: string): string {
  if (data && typeof data === "object" && typeof (data as { error?: unknown }).error === "string") {
    return (data as { error: string }).error;
  }
  return fallback;
}

const EVENT_LABELS: Record<OfframpTriggerEvent, string> = {
  "payment.confirmed": "Payment confirmed",
  "settlement.completed": "Settlement completed",
};

export function OfframpHooksPanel({
  reloadKey,
  onUnauthorized,
  sellKasEnabled = false,
}: {
  reloadKey: number;
  onUnauthorized: () => void;
  sellKasEnabled?: boolean;
}) {
  const [config, setConfig] = useState<OfframpConfigView | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [enabled, setEnabled] = useState(false);
  const [webhookUrl, setWebhookUrl] = useState("");
  const [minUsd, setMinUsd] = useState("0.00");
  const [events, setEvents] = useState<OfframpTriggerEvent[]>([]);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [saveStatus, setSaveStatus] = useState<Status>(null);
  const [testStatus, setTestStatus] = useState<Status>(null);

  const applyConfig = useCallback((view: OfframpConfigView) => {
    setConfig(view);
    setEnabled(view.enabled);
    setWebhookUrl(view.webhook_url);
    setMinUsd(view.min_usd);
    setEvents(view.auto_trigger_events);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const { status, data } = await offrampFetch("/api/pay/offramp", "GET");
      if (status === 401) {
        onUnauthorized();
        return;
      }
      if (status < 200 || status >= 300) {
        setLoadError(errorText(data, "Could not load off-ramp settings right now."));
        return;
      }
      applyConfig(normalizeOfframpConfig(data));
    } catch {
      setLoadError("Could not reach KasGate right now. Try again shortly.");
    } finally {
      setLoading(false);
    }
  }, [applyConfig, onUnauthorized]);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  function toggleEvent(event: OfframpTriggerEvent) {
    setEvents((prev) => (prev.includes(event) ? prev.filter((e) => e !== event) : [...prev, event]));
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    setSaveStatus(null);
    const trimmedUrl = webhookUrl.trim();
    if (trimmedUrl !== "" && !isSafeHttpsUrl(trimmedUrl)) {
      setSaveStatus({ kind: "error", text: "Enter a public https:// webhook URL (no localhost or private addresses)." });
      return;
    }
    if (enabled && trimmedUrl === "") {
      setSaveStatus({ kind: "error", text: "Add an https:// webhook URL before enabling off-ramp hooks." });
      return;
    }
    const trimmedMin = minUsd.trim() === "" ? "0.00" : minUsd.trim();
    if (!isValidMinUsd(trimmedMin)) {
      setSaveStatus({ kind: "error", text: "Minimum USD must be between 0 and 1,000,000 with at most 2 decimals." });
      return;
    }
    const body = {
      enabled,
      webhook_url: trimmedUrl === "" ? null : trimmedUrl,
      min_usd: trimmedMin,
      auto_trigger_events: events,
    };
    const checked = checkOfframpConfigBody(body);
    if (!checked.ok) {
      setSaveStatus({ kind: "error", text: checked.error });
      return;
    }
    setSaving(true);
    try {
      const { status, data } = await offrampFetch("/api/pay/offramp", "PUT", checked.value);
      if (status === 401) {
        onUnauthorized();
        return;
      }
      if (status < 200 || status >= 300) {
        setSaveStatus({ kind: "error", text: errorText(data, "Could not save off-ramp settings.") });
        return;
      }
      const view = normalizeOfframpConfig(data);
      if (!view.available) {
        applyConfig(view);
        return;
      }
      setConfig(view);
      setSaveStatus({ kind: "ok", text: "Off-ramp settings saved." });
    } catch {
      setSaveStatus({ kind: "error", text: "Could not reach KasGate right now. Try again shortly." });
    } finally {
      setSaving(false);
    }
  }

  async function handleTest() {
    setTestStatus(null);
    setTesting(true);
    try {
      const { status, data } = await offrampFetch("/api/pay/offramp/test", "POST", {});
      if (status === 401) {
        onUnauthorized();
        return;
      }
      if (status < 200 || status >= 300) {
        setTestStatus({ kind: "error", text: errorText(data, "The test event could not be sent.") });
        return;
      }
      const rec = data && typeof data === "object" ? (data as Record<string, unknown>) : {};
      if (rec.available === false) {
        setConfig((prev) => (prev ? { ...prev, available: false } : prev));
        return;
      }
      if (rec.delivered === false) {
        setTestStatus({ kind: "error", text: "Test event sent, but your webhook did not accept it." });
        return;
      }
      setTestStatus({ kind: "ok", text: "Signed test event sent to your webhook." });
    } catch {
      setTestStatus({ kind: "error", text: "Could not reach KasGate right now. Try again shortly." });
    } finally {
      setTesting(false);
    }
  }

  return (
    <section className="card p-5 sm:p-6" aria-labelledby="offramp-hooks-heading" data-testid="offramp-hooks-panel">
      <div className="flex items-center gap-2">
        <Landmark className="h-4 w-4 text-kas-400" aria-hidden />
        <h2 id="offramp-hooks-heading" className="text-base font-semibold text-zinc-100">
          Non-Custodial Off-Ramp Hooks
        </h2>
      </div>
      <p className="mt-1 text-sm text-zinc-400">
        Notify your own off-ramp partner when payments confirm or settle. KasGate only sends signed event notices to the
        webhook you choose and never takes custody of your funds.
      </p>

      {sellKasEnabled ? (
      <div className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3.5" data-testid="cash-out-kas">
        <a
          href={CASH_OUT_KAS_PATH}
          target="_blank"
          rel="noopener noreferrer"
          className="btn-secondary inline-flex min-h-[40px] items-center gap-1.5 px-3 text-sm"
          data-testid="cash-out-kas-link"
        >
          <ExternalLink className="h-4 w-4" aria-hidden />
          Cash out KAS
        </a>
        <p className="mt-2 text-xs leading-relaxed text-zinc-400" data-testid="cash-out-kas-note">
          {CASH_OUT_KAS_NOTE}
        </p>
      </div>
      ) : null}

      {loading ? (
        <div className="mt-4">
          <Spinner label="Loading off-ramp settings…" />
        </div>
      ) : loadError ? (
        <div className="mt-4">
          <ErrorBanner message={loadError} />
        </div>
      ) : config && !config.available ? (
        <div
          className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/60 px-3.5 py-3 text-sm text-zinc-400"
          role="status"
          data-testid="offramp-unavailable"
        >
          Off-ramp partner hooks are not available on this gateway yet. Nothing to configure for now; check back later.
        </div>
      ) : config ? (
        <div className="mt-4 space-y-5">
          {config.partners.length > 0 ? (
            <div data-testid="offramp-partners">
              <h3 className="text-xs font-medium uppercase tracking-wider text-zinc-400">Off-ramp partners</h3>
              <ul className="mt-2 grid gap-2 sm:grid-cols-2">
                {config.partners.map((partner) => (
                  <li key={partner.id + partner.url} className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3">
                    <a
                      href={partner.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1.5 text-sm font-medium text-teal-300 hover:text-teal-200"
                      data-testid="offramp-partner-link"
                    >
                      {partner.name}
                      <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                    </a>
                    {partner.description ? <p className="mt-1 text-xs text-zinc-400">{partner.description}</p> : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          <form onSubmit={(e) => void handleSave(e)} className="space-y-4" data-testid="offramp-form">
            <label className="flex items-center gap-2.5 text-sm text-zinc-200">
              <input
                type="checkbox"
                className="h-4 w-4 accent-teal-500"
                checked={enabled}
                onChange={(e) => setEnabled(e.target.checked)}
                data-testid="offramp-enabled"
              />
              Enable off-ramp webhook notifications
            </label>

            <div>
              <label htmlFor="offramp-webhook-url" className="label">
                HTTPS webhook URL
              </label>
              <input
                id="offramp-webhook-url"
                type="url"
                inputMode="url"
                className="input mt-1 w-full font-mono text-xs"
                placeholder="https://partner.example.com/kasgate/offramp"
                value={webhookUrl}
                onChange={(e) => setWebhookUrl(e.target.value)}
                autoComplete="off"
                spellCheck={false}
                data-testid="offramp-webhook-url"
              />
            </div>

            <div>
              <label htmlFor="offramp-min-usd" className="label">
                Minimum amount (USD)
              </label>
              <input
                id="offramp-min-usd"
                type="text"
                inputMode="decimal"
                className="input mt-1 w-full sm:max-w-xs"
                placeholder="0.00"
                value={minUsd}
                onChange={(e) => setMinUsd(e.target.value)}
                data-testid="offramp-min-usd"
              />
              <p className="mt-1 text-xs text-zinc-500">Only payments at or above this USD amount trigger a notice.</p>
            </div>

            <fieldset>
              <legend className="label">Send a notice when</legend>
              <div className="mt-1.5 flex flex-wrap gap-4">
                {OFFRAMP_TRIGGER_EVENTS.map((event) => (
                  <label key={event} className="flex items-center gap-2 text-sm text-zinc-200">
                    <input
                      type="checkbox"
                      className="h-4 w-4 accent-teal-500"
                      checked={events.includes(event)}
                      onChange={() => toggleEvent(event)}
                      data-testid={"offramp-event-" + event}
                    />
                    <span>
                      {EVENT_LABELS[event]} <code className="font-mono text-xs text-zinc-500">{event}</code>
                    </span>
                  </label>
                ))}
              </div>
            </fieldset>

            <div className="flex flex-wrap items-center gap-2">
              <button type="submit" className="btn-primary min-h-[40px] px-3 text-sm" disabled={saving} data-testid="offramp-save">
                <Save className="h-4 w-4" aria-hidden />
                {saving ? "Saving…" : "Save settings"}
              </button>
              <button
                type="button"
                className="btn-secondary min-h-[40px] px-3 text-sm"
                disabled={testing || !config.enabled}
                onClick={() => void handleTest()}
                data-testid="offramp-test"
              >
                <Send className="h-4 w-4" aria-hidden />
                {testing ? "Sending…" : "Send signed test event"}
              </button>
            </div>

            {saveStatus ? (
              <p
                className={"text-sm " + (saveStatus.kind === "ok" ? "text-emerald-300" : "text-red-400")}
                role={saveStatus.kind === "ok" ? "status" : "alert"}
                data-testid="offramp-save-status"
              >
                {saveStatus.text}
              </p>
            ) : null}
            {testStatus ? (
              <p
                className={"text-sm " + (testStatus.kind === "ok" ? "text-emerald-300" : "text-red-400")}
                role={testStatus.kind === "ok" ? "status" : "alert"}
                data-testid="offramp-test-status"
              >
                {testStatus.text}
              </p>
            ) : null}
          </form>
        </div>
      ) : null}
    </section>
  );
}
