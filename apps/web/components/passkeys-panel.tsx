"use client";

import { Fingerprint, Plus, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import type {
  PasskeyListResponse,
  PasskeyOptionsResponse,
  PasskeyRegisterVerifyResponse,
  PasskeySummary,
} from "@/lib/types";
import {
  formatWebAuthnError,
  isWebAuthnSupported,
  serializeRegistrationCredential,
  toCreationOptions,
  type CreationOptionsJson,
} from "@/lib/webauthn";
import { ErrorBanner, Field } from "./ui";

export function PasskeysPanel({
  reloadKey,
  onChanged,
  onUnauthorized,
}: {
  reloadKey: number;
  onChanged?: () => void;
  onUnauthorized: () => void;
}) {
  const [passkeys, setPasskeys] = useState<PasskeySummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [label, setLabel] = useState("");
  const [busy, setBusy] = useState(false);
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const webAuthnReady = isWebAuthnSupported();

  const load = useCallback(async () => {
    setError(null);
    try {
      const res = await apiFetch<PasskeyListResponse>("/api/auth/passkeys");
      setPasskeys(Array.isArray(res.passkeys) ? res.passkeys : []);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        onUnauthorized();
        return;
      }
      setError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [onUnauthorized]);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  async function addPasskey(e: React.FormEvent) {
    e.preventDefault();
    if (!webAuthnReady) {
      setError("Passkeys are not supported in this browser. Try Chrome, Safari, Edge, or Firefox on a supported device.");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const opts = await apiFetch<PasskeyOptionsResponse>("/api/auth/passkey/register/options", {
        method: "POST",
      });
      const created = await navigator.credentials.create({
        publicKey: toCreationOptions(opts.options as unknown as CreationOptionsJson),
      });
      if (!(created instanceof PublicKeyCredential)) {
        throw new Error("Passkey setup was cancelled.");
      }
      const saved = await apiFetch<PasskeyRegisterVerifyResponse>("/api/auth/passkey/register/verify", {
        method: "POST",
        body: {
          challenge_id: opts.challenge_id,
          credential: serializeRegistrationCredential(created),
          ...(label.trim() ? { label: label.trim() } : {}),
        },
      });
      setLabel("");
      setNotice(`Passkey "${saved.label || "Device Passkey"}" added.`);
      await load();
      onChanged?.();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      setError(formatWebAuthnError(err, "register"));
    } finally {
      setBusy(false);
    }
  }

  async function removePasskey(pk: PasskeySummary) {
    setRemovingId(pk.id);
    setError(null);
    setNotice(null);
    try {
      await apiFetch<undefined>(`/api/auth/passkeys/${encodeURIComponent(pk.id)}`, { method: "DELETE" });
      setPasskeys((prev) => prev.filter((item) => item.id !== pk.id));
      setNotice("Passkey removed.");
      onChanged?.();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      setError(errorMessage(err));
    } finally {
      setRemovingId(null);
    }
  }

  return (
    <section
      aria-labelledby="passkeys-heading"
      data-testid="passkeys-panel"
      className="card min-w-0 scroll-mt-56 space-y-4 p-5 sm:scroll-mt-40 lg:scroll-mt-24"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Fingerprint className="h-5 w-5 flex-none text-kas-400" aria-hidden />
            <h2 id="passkeys-heading" className="text-base font-semibold text-zinc-100">
              Account &amp; Security: Passkeys
            </h2>
          </div>
          <p className="mt-1 text-xs text-zinc-400">
            Sign in with Face ID, Touch ID, Windows Hello, or a hardware security key. Passkeys can also verify live payout changes.
          </p>
        </div>
      </div>

      <ErrorBanner message={error} />
      {notice ? (
        <p className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3 py-2 text-xs text-kas-200">{notice}</p>
      ) : null}

      {!webAuthnReady ? (
        <p className="rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 text-xs text-zinc-400">
          This browser does not expose WebAuthn Passkeys. You can still sign in with Email codes or your Kaspa wallet.
        </p>
      ) : null}

      <form className="flex flex-col gap-3 sm:flex-row sm:items-end" onSubmit={(e) => void addPasskey(e)}>
        <div className="min-w-0 flex-1">
          <Field label="Device label (optional)" htmlFor="passkey-label">
            <input
              id="passkey-label"
              className="input"
              maxLength={120}
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder="MacBook Pro Touch ID or Store iPad"
            />
          </Field>
        </div>
        <button type="submit" className="btn-primary whitespace-nowrap" disabled={busy || !webAuthnReady}>
          <Plus className="h-4 w-4" aria-hidden />
          {busy ? "Waiting for device..." : "Add Passkey"}
        </button>
      </form>

      {loading ? (
        <p className="text-xs text-zinc-500">Loading passkeys...</p>
      ) : passkeys.length === 0 ? (
        <p className="rounded-lg border border-zinc-800/80 bg-zinc-950/70 px-3.5 py-3 text-xs text-zinc-400">
          No passkeys registered yet. Add one above for faster sign-in and payout security checks.
        </p>
      ) : (
        <ul className="divide-y divide-zinc-800/80 rounded-xl border border-zinc-800 bg-zinc-950/70">
          {passkeys.map((pk) => (
            <li key={pk.id} className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-xs">
              <div className="min-w-0">
                <p className="font-medium text-zinc-100">{pk.label || "Registered Passkey"}</p>
                <p className="mt-0.5 text-zinc-500">
                  Added {new Date(pk.created_at).toLocaleDateString()}
                  {pk.last_used_at ? ` · Last used ${new Date(pk.last_used_at).toLocaleDateString()}` : " · Never used"}
                </p>
              </div>
              <button
                type="button"
                className="btn-ghost px-2.5 py-1.5 text-xs text-red-300 hover:bg-red-500/10 hover:text-red-200"
                disabled={removingId === pk.id}
                onClick={() => void removePasskey(pk)}
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden />
                {removingId === pk.id ? "Removing..." : "Remove"}
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
