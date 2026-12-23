"use client";

import { ExternalLink, Globe, QrCode as QrIcon, ShieldCheck, Wallet, X } from "lucide-react";
import { createPortal } from "react-dom";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { KASPA_NETWORK, NETWORK_LABEL } from "@/lib/config";
import {
  detectWalletAvailability,
  getWalletAdapter,
  getWalletAdapters,
  readLastWalletId,
  saveLastWalletId,
  type WalletAccount,
  type WalletAdapter,
  type WalletId,
} from "@/lib/wallets";

export interface WalletContextValue {
  adapters: WalletAdapter[];
  availability: Record<WalletId, boolean>;
  selectedId: WalletId | null;
  account: WalletAccount | null;
  activeAdapter: WalletAdapter | null;
  modalOpen: boolean;
  openModal: () => void;
  closeModal: () => void;
  selectWallet: (id: WalletId) => WalletAdapter;
  connectWallet: (id: WalletId, expectedGatewayNetwork?: string) => Promise<WalletAccount>;
  disconnectWallet: () => Promise<void>;
  refreshAvailability: () => void;
}

const WalletContext = createContext<WalletContextValue | null>(null);

export function WalletProvider({ children }: { children: ReactNode }) {
  const [availability, setAvailability] = useState<Record<WalletId, boolean>>({
    kasware: false,
    kastle: false,
    kaspacom: true,
    qr: true,
  });
  const [selectedId, setSelectedId] = useState<WalletId | null>(null);
  const [account, setAccount] = useState<WalletAccount | null>(null);
  const [modalOpen, setModalOpen] = useState(false);

  const adapters = useMemo(() => getWalletAdapters(), []);

  const refreshAvailability = useCallback(() => {
    setAvailability(detectWalletAvailability());
  }, []);

  useEffect(() => {
    const saved = readLastWalletId();
    if (saved) setSelectedId(saved);
    refreshAvailability();
    window.addEventListener("kasware#initialized", refreshAvailability);
    const timer = window.setTimeout(refreshAvailability, 800);
    return () => {
      window.removeEventListener("kasware#initialized", refreshAvailability);
      window.clearTimeout(timer);
    };
  }, [refreshAvailability]);

  const selectWallet = useCallback((id: WalletId): WalletAdapter => {
    setSelectedId(id);
    saveLastWalletId(id);
    return getWalletAdapter(id);
  }, []);

  const connectWallet = useCallback(
    async (id: WalletId, expectedGatewayNetwork: string = KASPA_NETWORK): Promise<WalletAccount> => {
      const adapter = selectWallet(id);
      const connected = await adapter.connect(expectedGatewayNetwork);
      setAccount(connected);
      return connected;
    },
    [selectWallet],
  );

  const disconnectWallet = useCallback(async () => {
    if (selectedId) {
      const adapter = getWalletAdapter(selectedId);
      if (adapter.disconnect) {
        await adapter.disconnect().catch(() => undefined);
      }
    }
    setAccount(null);
  }, [selectedId]);

  const activeAdapter = useMemo(
    () => (selectedId ? getWalletAdapter(selectedId) : null),
    [selectedId],
  );

  const value = useMemo<WalletContextValue>(
    () => ({
      adapters,
      availability,
      selectedId,
      account,
      activeAdapter,
      modalOpen,
      openModal: () => {
        refreshAvailability();
        setModalOpen(true);
      },
      closeModal: () => setModalOpen(false),
      selectWallet,
      connectWallet,
      disconnectWallet,
      refreshAvailability,
    }),
    [
      adapters,
      availability,
      selectedId,
      account,
      activeAdapter,
      modalOpen,
      refreshAvailability,
      selectWallet,
      connectWallet,
      disconnectWallet,
    ],
  );

  return <WalletContext.Provider value={value}>{children}</WalletContext.Provider>;
}

export function useWallet(): WalletContextValue {
  const ctx = useContext(WalletContext);
  if (!ctx) {
    throw new Error("useWallet must be used inside WalletProvider.");
  }
  return ctx;
}

export interface WalletConnectorModalProps {
  open: boolean;
  onClose: () => void;
  onSelect: (id: WalletId) => void;
  mode?: "connect" | "pay";
  busyId?: WalletId | null;
  error?: string | null;
  hideQrOption?: boolean;
}

export function WalletConnectorModal({
  open,
  onClose,
  onSelect,
  mode = "connect",
  busyId = null,
  error = null,
  hideQrOption = false,
}: WalletConnectorModalProps) {
  const { adapters, availability, selectedId, refreshAvailability } = useWallet();

  useEffect(() => {
    if (!open) return;
    refreshAvailability();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose, refreshAvailability]);

  if (!open || typeof document === "undefined") return null;

  const visibleAdapters = hideQrOption ? adapters.filter((a) => a.id !== "qr") : adapters;

  function badgeFor(adapter: WalletAdapter): { text: string; tone: string } {
    if (adapter.id === "qr") {
      return { text: "Mobile & Hardware", tone: "border-teal-500/40 bg-teal-500/10 text-teal-200" };
    }
    if (adapter.id === "kaspacom") {
      return availability.kaspacom && typeof window !== "undefined" && (window.kaspacom || window.kaspaCom)
        ? { text: "Detected", tone: "border-emerald-500/40 bg-emerald-500/10 text-emerald-200" }
        : { text: "Web Wallet", tone: "border-sky-500/40 bg-sky-500/10 text-sky-200" };
    }
    if (availability[adapter.id]) {
      return { text: "Detected", tone: "border-emerald-500/40 bg-emerald-500/10 text-emerald-200" };
    }
    return { text: "Install", tone: "border-zinc-700 bg-zinc-900 text-zinc-400" };
  }

  // Portal to document.body so .card backdrop-blur ancestors cannot trap the fixed overlay.
  return createPortal(
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-labelledby="wallet-connector-title"
      data-testid="wallet-connector-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="w-full max-w-md min-w-0 rounded-2xl border border-zinc-800 bg-zinc-950 p-5 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 id="wallet-connector-title" className="text-base font-semibold text-zinc-100">
              {mode === "pay" ? "Choose a Kaspa wallet to pay" : "Connect a Kaspa wallet"}
            </h2>
            <p className="mt-1 text-xs text-zinc-400">
              Expected network: <strong className="text-zinc-200">{NETWORK_LABEL}</strong>. KasGate checks your wallet
              network before signing or sending.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close wallet selector"
            data-testid="wallet-modal-close"
            className="rounded-lg border border-zinc-800 p-1.5 text-zinc-400 transition hover:border-zinc-700 hover:text-zinc-100"
          >
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>

        <ul className="mt-4 space-y-2.5" data-testid="wallet-modal-options">
          {visibleAdapters.map((adapter) => {
            const badge = badgeFor(adapter);
            const isSelected = selectedId === adapter.id;
            const isBusy = busyId === adapter.id;
            const isExtensionMissing =
              (adapter.id === "kasware" || adapter.id === "kastle") && !availability[adapter.id];

            return (
              <li key={adapter.id} className="min-w-0">
                <div
                  className={
                    "flex min-w-0 items-center justify-between gap-3 rounded-xl border p-3 transition " +
                    (isSelected
                      ? "border-teal-500/60 bg-teal-500/10"
                      : "border-zinc-800 bg-zinc-900/60 hover:border-zinc-700")
                  }
                >
                  <button
                    type="button"
                    disabled={busyId !== null}
                    onClick={() => onSelect(adapter.id)}
                    data-testid={"wallet-option-" + adapter.id}
                    className="flex min-w-0 flex-1 items-center gap-3 text-left disabled:opacity-50"
                  >
                    <span className="flex h-9 w-9 flex-none items-center justify-center rounded-lg border border-zinc-800 bg-zinc-950 text-teal-300">
                      {adapter.id === "qr" ? (
                        <QrIcon className="h-4 w-4" aria-hidden />
                      ) : adapter.id === "kaspacom" ? (
                        <Globe className="h-4 w-4" aria-hidden />
                      ) : (
                        <Wallet className="h-4 w-4" aria-hidden />
                      )}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-zinc-100">
                          {isBusy ? "Waiting for " + adapter.label + "…" : adapter.label}
                        </span>
                        <span className={"rounded-full border px-2 py-0.5 text-[10px] font-medium " + badge.tone}>
                          {badge.text}
                        </span>
                      </span>
                      <span className="mt-0.5 block truncate text-xs text-zinc-400">{adapter.badgeHint}</span>
                    </span>
                  </button>

                  {isExtensionMissing && adapter.installUrl ? (
                    <a
                      href={adapter.installUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-700 px-2.5 py-1.5 text-xs text-zinc-300 hover:border-zinc-500 hover:text-zinc-100"
                      data-testid={"wallet-install-" + adapter.id}
                    >
                      Get
                      <ExternalLink className="h-3 w-3" aria-hidden />
                    </a>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>

        {error ? (
          <p
            className="mt-3 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-200"
            role="alert"
            data-testid="wallet-modal-error"
          >
            {error}
          </p>
        ) : null}

        <div className="mt-4 flex items-center gap-2 border-t border-zinc-800 pt-3 text-[11px] text-zinc-500">
          <ShieldCheck className="h-3.5 w-3.5 flex-none text-teal-400" aria-hidden />
          <span>Non custodial. KasGate never asks for your seed phrase or private key.</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}
