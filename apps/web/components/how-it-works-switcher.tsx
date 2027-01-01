"use client";

import { ArrowDown, ArrowRight, Database, PackageCheck, Receipt, Send, Wallet, Zap } from "lucide-react";
import { useId, useRef, useState, type KeyboardEvent } from "react";
import { IS_TESTNET } from "@/lib/config";

type TabId = "direct" | "vault";

const ALL_TABS: readonly {
  id: TabId;
  label: string;
  summary: string;
  steps: readonly { title: string; body: string; icon: typeof Send }[];
}[] = [
  {
    id: "direct",
    label: "Direct L1 Call",
    summary: "Direct Kaspa L1 from the 0.6 KAS minimum. One payment on the Kaspa network itself (L1) settles each call straight to the merchant.",
    steps: [
      { title: "1. API Call Initiated", body: "Client making request", icon: Send },
      { title: "2. Immediate L1 Settlement", body: "Kaspa blockDAG transaction that pays the seller and the KasGate fee", icon: Zap },
      { title: "3. Data Delivered", body: "Verified response / unlock", icon: PackageCheck },
    ],
  },
  {
    id: "vault",
    label: "Micro Call Vault",
    summary: "Optional for repeat calls of any size: the buyer prepays a small balance (the vault) once.",
    steps: [
      { title: "1. Vault Funded Once", body: "Prepaid L1 balance for micro calls", icon: Wallet },
      { title: "2. Offchain Metering", body: "Instant signed receipts per API call", icon: Receipt },
      { title: "3. Batched L1 Settlement", body: "Batched onchain payout; unused funds refundable", icon: Database },
    ],
  },
];

/** Homepage: pill-tab "How it works" switcher (Direct L1 Call vs Micro-Call Vault), a 3-step flow joined by arrows. */
export function HowItWorksSwitcher() {
  const TABS = IS_TESTNET ? ALL_TABS : ALL_TABS.filter((t) => t.id === "direct");
  const showTabs = TABS.length > 1;
  const [tab, setTab] = useState<TabId>("direct");
  const uid = useId();
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const current = TABS.find((t) => t.id === tab) ?? TABS[0]!;

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft" && e.key !== "Home" && e.key !== "End") return;
    e.preventDefault();
    const index = TABS.findIndex((t) => t.id === tab);
    const next =
      e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : (index + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length;
    setTab(TABS[next]!.id);
    tabRefs.current[next]?.focus();
  };

  return (
    <div className="mx-auto max-w-5xl" data-how-it-works="">
      {showTabs ? (
        <div className="flex justify-center">
          <div
            className="inline-flex gap-1 rounded-full border border-[#72b9a8]/15 bg-[#111a1b] p-1"
            role="tablist"
            aria-label="How it works"
            onKeyDown={onKeyDown}
          >
            {TABS.map((t, i) => (
              <button
                key={t.id}
                ref={(el) => {
                  tabRefs.current[i] = el;
                }}
                type="button"
                role="tab"
                id={uid + "-tab-" + t.id}
                aria-selected={tab === t.id}
                aria-controls={uid + "-panel-" + t.id}
                tabIndex={tab === t.id ? 0 : -1}
                data-how-tab={t.id}
                onClick={() => setTab(t.id)}
                className={
                  "min-h-[44px] whitespace-nowrap rounded-full px-4 text-sm font-medium transition sm:px-6 " +
                  (tab === t.id ? "bg-[#72b9a8] text-[#0a1412]" : "text-zinc-400 hover:text-zinc-100")
                }
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <h3 className="text-center text-base font-medium text-zinc-100" data-how-single="">
          {current.label}
        </h3>
      )}
      <div role={showTabs ? "tabpanel" : undefined} id={uid + "-panel-" + current.id} aria-labelledby={showTabs ? uid + "-tab-" + current.id : undefined} className={showTabs ? "mt-6" : "mt-3"} data-how-panel={current.id}>
        <p className="mx-auto max-w-2xl text-center text-sm text-zinc-400">{current.summary}</p>
        <ol className="mt-8 flex flex-col items-stretch gap-2 sm:flex-row sm:items-start sm:gap-0">
          {current.steps.map((step, i) => (
            <li key={step.title} className="flex min-w-0 flex-col items-center sm:flex-1 sm:flex-row sm:items-start">
              <div className="flex w-full min-w-0 flex-col items-center px-2 text-center" data-how-step={i + 1}>
                <span className="flex h-11 w-11 items-center justify-center rounded-full border border-[#72b9a8]/40 bg-[#131d1e] text-kas-300 shadow-[0_0_16px_rgba(114,185,168,0.15)]">
                  <step.icon className="h-5 w-5" aria-hidden />
                </span>
                <h3 className="mt-3 text-sm font-semibold text-zinc-100 sm:text-base">{step.title}</h3>
                <p className="mt-1 text-sm text-zinc-400">{step.body}</p>
              </div>
              {i < current.steps.length - 1 ? (
                <span className="flex flex-none items-center justify-center py-2 text-kas-400 sm:mt-3 sm:py-0" aria-hidden>
                  <ArrowRight className="hidden h-5 w-5 sm:block" />
                  <ArrowDown className="h-5 w-5 sm:hidden" />
                </span>
              ) : null}
            </li>
          ))}
        </ol>
        <p className="mx-auto mt-8 max-w-3xl text-center text-xs text-zinc-500" data-how-glossary="">
          Plain English: L1 is the Kaspa network itself{IS_TESTNET ? " · a vault is a small prepaid balance for tiny calls" : ""} · HTTP 402 is the web&apos;s built in &quot;payment
          required&quot; reply.
        </p>
      </div>
    </div>
  );
}
