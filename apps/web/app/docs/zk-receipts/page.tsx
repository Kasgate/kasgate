import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "ZK receipts trial (local dry run)",
  description: "A research trial that commits a batch of receipts to one Merkle root and checks a zero-knowledge proof of it in a local dry run (nothing broadcast).", path: "/docs/zk-receipts" });

export default function ZkReceiptsDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">ZK receipts</h1>
        <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Dry run</span>
      </div>
      <p className="mt-4 text-zinc-400">
        ZK receipts is a research trial. It takes a batch of up to 8 KasGate receipts, commits them to a single value called a Merkle root,
        and builds a zero-knowledge proof of that commitment. So far the proof and the transaction that would carry it have only been
        verified in a local dry run: nothing has been broadcast to {IS_TESTNET ? "Kaspa testnet-10 (or mainnet)" : "Kaspa"}, so there is no on-chain proof to check yet.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">What the proof shows</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>The Merkle root commits to exactly the receipts in the batch, in order, and to how many there are.</li>
        <li>A changed root, or a different number of receipts, fails the check.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">What it does not show</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>That the receipts are genuine. Receipt signatures are still checked off-chain with the existing receipt verifier before a receipt is included.</li>
        <li>Anything about the payments themselves, such as amounts, payers or timing.</li>
        <li>That a batch is complete, or that its receipts are all different.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">A research trial</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>This is an experiment. The proof and its transaction were verified in a local dry run and were not broadcast on {IS_TESTNET ? "testnet-10" : "Kaspa"}. No mainnet claim is made.</li>
        <li>The proof system&apos;s setup was run as a trial by a single party, so it should not be relied on outside this trial.</li>
        <li>Payments and receipts work exactly the same without it. A missing or failed proof never affects a payment or a receipt.</li>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        The trial code and a longer technical note are in{" "}
        <a href="https://github.com/kasgate/kasgate/tree/main/research/zk-receipts" target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:underline">
          research/zk-receipts
        </a>{" "}
        in the KasGate repository.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}
