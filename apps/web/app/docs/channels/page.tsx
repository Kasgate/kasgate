import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { buildCloseCommand } from "@/lib/channels";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";

export const metadata: Metadata = {
  title: "Channels (Testnet)",
  description: "Non-custodial covenant payment channels on Kaspa testnet-10: see your channels and close them before the buyer can refund.",
};

const CLOSE_COMMAND = buildCloseCommand("<channel-id>", GATEWAY_PUBLIC_URL) ?? "";

export default function ChannelsDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet only · testnet-10</span>
      <h1 className="mt-4 text-3xl font-bold tracking-tight text-zinc-50">Payment channels</h1>
      <p className="mt-4 text-zinc-400">
        A channel lets a buyer pay your endpoint many times with off-chain vouchers and settle once on-chain. Channels are non-custodial covenant payment channels:
        the buyer&apos;s funds sit in a covenant output that only a valid close by you, or a refund to the buyer after the timeout, can spend. KasGate never holds them.
        Channels run on Kaspa testnet-10 only, with test coins that have no value.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Merchant flow</h2>
      <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Open the <Link href="/dashboard" className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">dashboard</Link> and find the Channels panel. Each channel shows its status, capacity, the amount settled so far, the close fee and whether it is closable.
        </li>
        <li>
          A channel is closable once the settled amount minus the close fee is at least 0.2 KAS. The gateway never submits the close for you.
        </li>
        <li>
          Close an open channel before its <span className="font-mono text-zinc-200">close_by</span> DAA score. After <span className="font-mono text-zinc-200">refund_after_daa</span> the buyer can refund the full capacity and you lose the settled amount. The approximate time is an estimate, and shows as unknown when the node cannot be reached.
        </li>
        <li>Run the close command below on the machine that holds your merchant key, then broadcast the transaction it produces.</li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Close command</h2>
      <div className="mt-3">
        <CodeBlock code={CLOSE_COMMAND} title="shell" />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        The merchant key stays on your machine and is read from a file. It is never sent to KasGate or entered in the browser. Signing and broadcasting the close are your actions.
      </p>
      <p className="mt-3 text-sm text-zinc-500">
        Channel amounts are shown in KAS and sompi. The gateway records no USD value at settlement for channels yet.
      </p>
    </div>
  );
}
