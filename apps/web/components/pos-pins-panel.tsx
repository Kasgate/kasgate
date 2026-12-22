"use client";

import { ExternalLink, KeyRound, Plus, ShieldOff } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { isValidPosPin, posRegisterUrl, type PosPinRecord } from "@/lib/pos";
import { CopyButton } from "./copy-button";
import { ErrorBanner, Spinner } from "./ui";

async function pinsFetch<T>(url: string, init?: { method?: string; body?: unknown }): Promise<T> {
  const res = await fetch(url, {
    method: init?.method ?? "GET",
    credentials: "same-origin",
    cache: "no-store",
    headers: init?.body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
  });
  if (res.status === 401) {
    const err = new Error("Not signed in") as Error & { status?: number };
    err.status = 401;
    throw err;
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = null;
  }
  if (!res.ok) {
    const msg =
      parsed &&
      typeof parsed === "object" &&
      "error" in parsed &&
      typeof (parsed as { error?: unknown }).error === "string"
        ? (parsed as { error: string }).error
        : "Request failed (HTTP " + res.status + ").";
    const err = new Error(msg) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  return parsed as T;
}

function normalizePinsPayload(payload: unknown): PosPinRecord[] {
  if (Array.isArray(payload)) return payload as PosPinRecord[];
  if (payload && typeof payload === "object") {
    const obj = payload as Record<string, unknown>;
    if (Array.isArray(obj.pins)) return obj.pins as PosPinRecord[];
  }
  return [];
}

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return "Never";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function PosPinsPanel({
  merchantId,
  reloadKey,
  onUnauthorized,
}: {
  merchantId: string;
  reloadKey: number;
  onUnauthorized: () => void;
}) {
  const [pins, setPins] = useState<PosPinRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [showCreate, setShowCreate] = useState(false);
  const [label, setLabel] = useState("");
  const [pin, setPin] = useState("");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [originBase, setOriginBase] = useState<string | undefined>(undefined);

  useEffect(() => {
    if (typeof window !== "undefined" && window.location.origin) {
      setOriginBase(window.location.origin);
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const raw = await pinsFetch<unknown>("/api/pos/pins");
      setPins(normalizePinsPayload(raw));
    } catch (err) {
      const status = (err as { status?: number }).status;
      if (status === 401) {
        onUnauthorized();
        return;
      }
      setError(err instanceof Error ? err.message : "Could not load staff PINs.");
    } finally {
      setLoading(false);
    }
  }, [onUnauthorized]);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    const trimmedLabel = label.trim();
    if (!trimmedLabel || trimmedLabel.length > 64) {
      setFormError("Enter a staff label (1-64 characters).");
      return;
    }
    if (!isValidPosPin(pin)) {
      setFormError("PIN must be 4 to 8 digits.");
      return;
    }
    setCreating(true);
    try {
      await pinsFetch<PosPinRecord>("/api/pos/pins", {
        method: "POST",
        body: { label: trimmedLabel, pin },
      });
      setLabel("");
      setPin("");
      setShowCreate(false);
      await load();
    } catch (err) {
      const status = (err as { status?: number }).status;
      if (status === 401) {
        onUnauthorized();
        return;
      }
      setFormError(err instanceof Error ? err.message : "Could not create staff PIN.");
    } finally {
      setCreating(false);
    }
  }

  async function handleRevoke(record: PosPinRecord) {
    setBusyId(record.id);
    setError(null);
    try {
      await pinsFetch<PosPinRecord>("/api/pos/pins/" + encodeURIComponent(record.id), {
        method: "DELETE",
      });
      await load();
    } catch (err) {
      const status = (err as { status?: number }).status;
      if (status === 401) {
        onUnauthorized();
        return;
      }
      setError(err instanceof Error ? err.message : "Could not revoke staff PIN.");
    } finally {
      setBusyId(null);
    }
  }

  const registerHref = "/pos?merchant=" + encodeURIComponent(merchantId);
  const fullRegisterUrl = posRegisterUrl(merchantId, originBase);

  return (
    <section
      className="card p-5 sm:p-6"
      aria-labelledby="pos-pins-heading"
      data-testid="pos-pins-panel"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <KeyRound className="h-4 w-4 text-kas-400" aria-hidden />
            <h2 id="pos-pins-heading" className="text-base font-semibold text-zinc-100">
              Countertop POS &amp; Staff PINs
            </h2>
          </div>
          <p className="mt-1 text-sm text-zinc-400">
            Let cashiers ring up sales and view today&apos;s receipts on any tablet or phone without
            access to your payout settings, API keys, or refunds.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <CopyButton value={fullRegisterUrl} label="Copy /pos link" />
          <a
            href={registerHref}
            target="_blank"
            rel="noreferrer"
            className="btn-secondary min-h-[40px] px-3 text-xs"
            data-testid="open-pos-link"
          >
            <ExternalLink className="h-3.5 w-3.5" aria-hidden />
            Open POS
          </a>
          <button
            type="button"
            className="btn-primary min-h-[40px] px-3 text-xs"
            onClick={() => {
              setFormError(null);
              setShowCreate((prev) => !prev);
            }}
            data-testid="pos-pin-new-btn"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden />
            {showCreate ? "Close" : "New Staff PIN"}
          </button>
        </div>
      </div>

      <div className="mt-4 rounded-lg border border-zinc-800/90 bg-zinc-950/60 px-3 py-2.5 text-xs text-zinc-400">
        <span className="font-medium text-zinc-300">Register URL: </span>
        <code className="break-all font-mono text-kas-300" data-testid="pos-register-url">
          {fullRegisterUrl}
        </code>
      </div>

      {showCreate ? (
        <form
          onSubmit={handleCreate}
          className="mt-4 space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/80 p-4"
          data-testid="pos-pin-create-form"
        >
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="pos-pin-label" className="label">
                Staff or register label
              </label>
              <input
                id="pos-pin-label"
                type="text"
                maxLength={64}
                required
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                placeholder="Front Counter"
                className="input"
                data-testid="pos-pin-label-input"
              />
            </div>
            <div>
              <label htmlFor="pos-pin-code" className="label">
                PIN (4-8 digits)
              </label>
              <input
                id="pos-pin-code"
                type="password"
                inputMode="numeric"
                autoComplete="new-password"
                pattern="[0-9]{4,8}"
                minLength={4}
                maxLength={8}
                required
                value={pin}
                onChange={(e) => setPin(e.target.value.replace(/[^0-9]/g, "").slice(0, 8))}
                placeholder="4 to 8 digits"
                className="input font-mono tracking-widest"
                data-testid="pos-pin-code-input"
              />
            </div>
          </div>
          {formError ? <ErrorBanner message={formError} /> : null}
          <div className="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              className="btn-ghost text-xs"
              onClick={() => setShowCreate(false)}
              disabled={creating}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn-primary text-xs"
              disabled={creating}
              data-testid="pos-pin-submit-btn"
            >
              {creating ? "Creating…" : "Create Staff PIN"}
            </button>
          </div>
        </form>
      ) : null}

      {error ? (
        <div className="mt-4">
          <ErrorBanner message={error} />
        </div>
      ) : null}

      <div className="mt-4">
        {loading ? (
          <div className="flex items-center gap-2 py-4 text-sm text-zinc-400">
            <Spinner />
            <span>Loading staff PINs…</span>
          </div>
        ) : pins.length === 0 ? (
          <p className="rounded-lg border border-dashed border-zinc-800 px-4 py-6 text-center text-sm text-zinc-500">
            No staff PINs yet. Create a 4–8 digit PIN to unlock the countertop register.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[460px] text-left text-sm">
              <thead>
                <tr className="border-b border-zinc-800 text-xs uppercase tracking-wide text-zinc-500">
                  <th className="py-2 pr-3 font-medium">Label</th>
                  <th className="py-2 pr-3 font-medium">Status</th>
                  <th className="py-2 pr-3 font-medium">Last used</th>
                  <th className="py-2 pr-3 font-medium">Created</th>
                  <th className="py-2 text-right font-medium">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-800/70">
                {pins.map((item) => (
                  <tr key={item.id} data-testid={"pos-pin-row-" + item.id}>
                    <td className="py-3 pr-3 font-medium text-zinc-100">{item.label}</td>
                    <td className="py-3 pr-3">
                      <span
                        className={
                          "badge " +
                          (item.is_active
                            ? "border-emerald-800 bg-emerald-950/60 text-emerald-300"
                            : "border-zinc-700 bg-zinc-900 text-zinc-400")
                        }
                      >
                        {item.is_active ? "Active" : "Revoked"}
                      </span>
                    </td>
                    <td className="py-3 pr-3 text-xs text-zinc-400">
                      {formatTimestamp(item.last_used_at)}
                    </td>
                    <td className="py-3 pr-3 text-xs text-zinc-400">
                      {formatTimestamp(item.created_at)}
                    </td>
                    <td className="py-3 text-right">
                      {item.is_active ? (
                        <button
                          type="button"
                          className="btn-danger min-h-[34px] px-2.5 py-1 text-xs"
                          disabled={busyId === item.id}
                          onClick={() => void handleRevoke(item)}
                          data-testid={"pos-pin-revoke-" + item.id}
                        >
                          <ShieldOff className="h-3.5 w-3.5" aria-hidden />
                          {busyId === item.id ? "Revoking…" : "Revoke"}
                        </button>
                      ) : (
                        <span className="text-xs text-zinc-600">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
