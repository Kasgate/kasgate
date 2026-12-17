"use client";

import { useId, useState } from "react";

type TabId = "direct" | "vault";

const TABS: readonly { id: TabId; label: string; summary: string; steps: readonly (readonly [string, string])[] }[] = [
  {
    id: "direct",
    label: "Direct L1",
    summary: "For calls of 20 KAS or more (GateKeeper / 402): one Kaspa transaction settles straight to the merchant.",
    steps: [
      ["Call", "The buyer or agent requests your proxy URL and gets HTTP 402 with the exact KAS amount and your address."],
      ["Pay on L1", "The buyer signs one Kaspa transaction: your share to your address, the platform fee to the KasGate treasury."],
      ["Get the response", "KasGate verifies the payment on-chain, forwards the request upstream and returns the response with a signed receipt."],
    ],
  },
  {
    id: "vault",
    label: "Micro-Call Vault",
    summary: "For calls under 20 KAS (GateKeeper / 402): tiny payments are batched so each call stays cheap.",
    steps: [
      ["Open a vault", "The buyer funds a small non-custodial vault once with one Kaspa transaction."],
      ["Pay per call", "Each micro-call is signed off against the vault balance, with no separate L1 transaction per call."],
      ["Settle the batch", "Vault balances settle to the merchant in batches; unused funds stay refundable to the buyer."],
    ],
  },
];

/** Homepage: two-tab "How it works" switcher (Direct L1 vs Micro-Call Vault), three steps each. */
export function HowItWorksSwitcher() {
  const [tab, setTab] = useState<TabId>("direct");
  const uid = useId();
  const current = TABS.find((t) => t.id === tab) ?? TABS[0]!;
  return (
    <div className="mx-auto max-w-4xl" data-how-it-works="">
      <div className="mx-auto grid max-w-md grid-cols-2 gap-1 rounded-xl border border-zinc-800 bg-zinc-950 p-1" role="tablist" aria-label="How it works">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={uid + "-tab-" + t.id}
            aria-selected={tab === t.id}
            aria-controls={uid + "-panel-" + t.id}
            data-how-tab={t.id}
            onClick={() => setTab(t.id)}
            className={
              "min-h-[44px] rounded-lg px-3 text-sm font-medium transition " +
              (tab === t.id ? "bg-kas-400 text-zinc-950" : "text-zinc-300 hover:bg-zinc-800/70 hover:text-zinc-100")
            }
          >
            {t.label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={uid + "-panel-" + current.id} aria-labelledby={uid + "-tab-" + current.id} className="mt-8" data-how-panel={current.id}>
        <p className="text-center text-sm text-zinc-400">{current.summary}</p>
        <ol className="mt-6 grid gap-4 sm:grid-cols-3">
          {current.steps.map(([title, body], i) => (
            <li key={title} className="card min-w-0 p-5">
              <span className="font-mono text-xs text-kas-400">0{i + 1}</span>
              <h3 className="mt-1 font-medium text-zinc-100">{title}</h3>
              <p className="mt-1.5 text-sm text-zinc-400">{body}</p>
            </li>
          ))}
        </ol>
      </div>
    </div>
  );
}
