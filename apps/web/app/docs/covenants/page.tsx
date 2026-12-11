import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import { CodeBlock } from "@/components/code-block";
import { STATIC_TN10_COVENANT_PARAMS, loadCovenantParams } from "@/lib/server/covenants-params-proxy";

export const metadata: Metadata = {
  title: "Covenant upgrades (Testnet)",
  description:
    "Streaming micro-call vaults, KasRelay node staking vaults and covenant-bound KAS compute-credit vouchers on Kaspa testnet-10. KAS only, non-custodial.",
};

/** Re-render at most once a minute so the live parameters stay fresh without a request-time gateway call. */
export const revalidate = 60;

const GATEWAY = "https://gw-kasgate.dagvault.io";

function pick(doc: unknown, path: string[]): unknown {
  let cur: unknown = doc;
  for (const key of path) {
    if (!cur || typeof cur !== "object" || Array.isArray(cur)) return undefined;
    cur = (cur as Record<string, unknown>)[key];
  }
  return cur;
}

function asString(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 && value.length <= 120 ? value : undefined;
}

function asCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function formatCount(n: number): string {
  return n.toLocaleString("en-US");
}

function formatKas(sompi: number): string {
  const kas = sompi / 100_000_000;
  return `${Number.isInteger(kas) ? formatCount(kas) : String(kas)} KAS (${formatCount(sompi)} sompi)`;
}

interface ParamRow {
  label: string;
  value: string;
  live: boolean;
}

/** One row per displayed parameter: the live value when the gateway document has a valid one, else the testnet-10 default. */
function buildRows(live: unknown): ParamRow[] {
  const d = STATIC_TN10_COVENANT_PARAMS;
  const row = (label: string, liveValue: string | undefined, fallback: string): ParamRow => ({
    label,
    value: liveValue ?? fallback,
    live: liveValue !== undefined,
  });
  const minStake = asCount(pick(live, ["staking", "min_stake_sompi"]));
  const unbond = asCount(pick(live, ["staking", "unbond_age_daa"]));
  return [
    row("Network", pick(live, ["network"]) === "kaspa:testnet-10" ? "kaspa:testnet-10" : undefined, d.network),
    row("Asset", asString(pick(live, ["asset"])), d.asset),
    row("Streaming vault domain", asString(pick(live, ["streaming", "domain_separator"])), d.streaming.domain_separator),
    row("Minimum node stake", minStake === undefined ? undefined : formatKas(minStake), formatKas(d.staking.min_stake_sompi)),
    row(
      "Unbonding cooldown (unbond_age_daa)",
      unbond === undefined ? undefined : `${formatCount(unbond)} DAA score (about ${Math.max(1, Math.round(unbond / 600))} min)`,
      `${formatCount(d.staking.unbond_age_daa)} DAA score (about ${Math.round(d.staking.unbond_age_daa / 600)} min)`,
    ),
    row("Voucher transfer domain", asString(pick(live, ["vouchers", "transfer_domain_separator"])), d.vouchers.transfer_domain_separator),
  ];
}

const STREAMING_EXAMPLE = `# Open a vault: the buyer funds it once, the seller's key and a refund DAA score are bound into the covenant
curl -s -X POST ${GATEWAY}/v1/covenants/streaming/open \\
  -H "Content-Type: application/json" \\
  -d '{"seller_pubkey":"<32-byte x-only hex>","buyer_pubkey":"<32-byte x-only hex>","deposit_sompi":"500000000"}'

# Cooperative close: both keys sign one settlement, spendable immediately
curl -s -X POST ${GATEWAY}/v1/covenants/streaming/<vault_id>/coop-close \\
  -H "Content-Type: application/json" \\
  -d '{"seller_payout_sompi":"120000000","buyer_sig":"<hex>","seller_sig":"<hex>"}'

# Unilateral batch close: the seller alone, with a CSFS signature over the buyer's latest cumulative voucher
curl -s -X POST ${GATEWAY}/v1/covenants/streaming/<vault_id>/batch-close \\
  -H "Content-Type: application/json" \\
  -d '{"cumulative_sompi":"120000000","voucher_sig":"<buyer CSFS sig hex>","domain":"KasGate-Streaming-Vault-v1"}'

# Refund: after the refund DAA score the buyer reclaims the unspent balance
curl -s -X POST ${GATEWAY}/v1/covenants/streaming/<vault_id>/refund`;

const STAKING_EXAMPLE = `# Stake KAS against a node key (at least the minimum above)
curl -s -X POST ${GATEWAY}/v1/covenants/staking/stake \\
  -H "Content-Type: application/json" \\
  -d '{"node_pubkey":"<32-byte x-only hex>","stake_sompi":"1000000000"}'

# Start unbonding; the stake is spendable once unbond_age_daa DAA score has passed
curl -s -X POST ${GATEWAY}/v1/covenants/staking/<stake_id>/unbond

# Read a stake and its state
curl -s ${GATEWAY}/v1/covenants/staking/<stake_id>

# Slash on equivocation: anyone can submit two conflicting signed statements for the same slot
curl -s -X POST ${GATEWAY}/v1/covenants/staking/<stake_id>/slash \\
  -H "Content-Type: application/json" \\
  -d '{"statement_a":{"msg":"<hex>","sig":"<hex>"},"statement_b":{"msg":"<hex>","sig":"<hex>"}}'`;

const VOUCHER_EXAMPLE = `# Issue a KAS-priced compute-credit voucher bound to its first holder
curl -s -X POST ${GATEWAY}/v1/covenants/vouchers/issue \\
  -H "Content-Type: application/json" \\
  -d '{"holder_pubkey":"<32-byte x-only hex>","credit_sompi":"300000000","expiry_daa":"<DAA score>"}'

# Hand the voucher to a delegated sub-caller: the current holder signs the next hop
curl -s -X POST ${GATEWAY}/v1/covenants/vouchers/<voucher_id>/transfer \\
  -H "Content-Type: application/json" \\
  -d '{"to_pubkey":"<32-byte x-only hex>","hop":1,"domain":"KasGate-Compute-Voucher-Transfer-v1","holder_sig":"<hex>"}'

# The current holder redeems credit against a call
curl -s -X POST ${GATEWAY}/v1/covenants/vouchers/<voucher_id>/redeem \\
  -H "Content-Type: application/json" \\
  -d '{"amount_sompi":"40000000","holder_sig":"<hex>"}'

# After expiry the unspent KAS returns to the issuer
curl -s -X POST ${GATEWAY}/v1/covenants/vouchers/<voucher_id>/refund`;

const PARAMS_EXAMPLE = `curl -s https://kasgate.dagvault.io/api/covenants/params`;

function Code({ children }: { children: ReactNode }) {
  return <code className="break-words font-mono text-zinc-300">{children}</code>;
}

function Path({ name, children }: { name: string; children: ReactNode }) {
  return (
    <li className="rounded-lg border border-zinc-800 bg-zinc-900/40 p-3 text-sm text-zinc-400">
      <code className="break-all font-mono text-kas-300">{name}</code>
      <span className="mt-1 block">{children}</span>
    </li>
  );
}

export default async function CovenantsDocsPage() {
  const loaded = await loadCovenantParams();
  const rows = buildRows(loaded.source === "live" ? loaded.params : undefined);
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Covenant upgrades</h1>
        <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
      </div>
      <p className="mt-4 text-zinc-400">
        Three SilverScript covenants move more of a KasGate payment into Kaspa script itself: streaming micro-call vaults, KasRelay node staking vaults and
        covenant-bound compute-credit vouchers. Everything here runs on Kaspa testnet-10, is priced in free test KAS that has no value, and is non-custodial: the
        gateway can build and relay transactions, but it holds no key that can move a vault, stake or voucher.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Testnet-10 parameters</h2>
      <p className="mt-3 text-sm text-zinc-400">
        {loaded.source === "live" ? (
          <>
            Live from the gateway, refreshed at most once a minute. A value the gateway did not send is shown as the testnet-10 default.
          </>
        ) : (
          <>The gateway could not be reached just now, so these are the static testnet-10 defaults. They refresh on their own once it answers.</>
        )}{" "}
        The same document is at <Code>GET /api/covenants/params</Code>.{" "}
        <span
          className={
            "badge font-mono " + (loaded.source === "live" ? "border-emerald-800 bg-emerald-950/50 text-emerald-300" : "border-zinc-700 bg-zinc-900 text-zinc-300")
          }
          data-testid="params-source"
        >
          {loaded.source === "live" ? "live" : "testnet-10 defaults"}
        </span>
      </p>
      <div className="mt-4 overflow-x-auto rounded-lg border border-zinc-800">
        <table className="w-full text-left text-sm">
          <thead className="bg-zinc-900/70 text-xs text-zinc-500">
            <tr>
              <th className="px-3 py-2 font-medium">Parameter</th>
              <th className="px-3 py-2 font-medium">Value</th>
              <th className="px-3 py-2 font-medium">Source</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-800 text-zinc-300">
            {rows.map((r) => (
              <tr key={r.label}>
                <td className="px-3 py-2 align-top text-zinc-400">{r.label}</td>
                <td className="break-all px-3 py-2 align-top font-mono text-[13px]">{r.value}</td>
                <td className="whitespace-nowrap px-3 py-2 align-top text-xs text-zinc-500">{r.live ? "gateway" : "default"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="mt-4">
        <CodeBlock title="shell" code={PARAMS_EXAMPLE} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        These are testnet-10 test values. Mainnet parameters are reserved for launch and will be published here when they are final.
      </p>

      <h2 id="streaming" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">1. Streaming micro-call vaults</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A buyer funds one vault and pays for many small calls against it, extending the idea of a{" "}
        <Link href="/docs/channels" className="text-kas-400 hover:underline">
          payment channel
        </Link>{" "}
        with a spending rule enforced by the script. Each call raises a cumulative, buyer-signed total. The vault can end three ways:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="coop_close">Cooperative instant batch close. Buyer and seller sign one settlement and it is spendable immediately, with no waiting period.</Path>
        <Path name="batch_close">
          Unilateral batch close. The seller alone settles the latest cumulative total by presenting the buyer&apos;s signature, checked on chain with CSFS
          (CheckSigFromStack) over a message tagged with the domain <Code>KasGate-Streaming-Vault-v1</Code>. The buyer cannot be made to pay more than they signed.
        </Path>
        <Path name="refund">
          DAA-score buyer refund. Once the refund DAA score has passed, the buyer reclaims whatever the seller has not settled, even if the seller disappears.
        </Path>
      </ul>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/streaming/*" code={STREAMING_EXAMPLE} />
      </div>

      <h2 id="staking" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">2. KasRelay node staking vaults</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A{" "}
        <Link href="/docs/kasrelay" className="text-kas-400 hover:underline">
          KasRelay
        </Link>{" "}
        operator can lock KAS against a node key to show it has something to lose. The rules live in the script, not with an operator of ours:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="minimum stake">
          The vault only accepts at least the minimum KAS stake, bound to the operator&apos;s <Code>node_pubkey</Code>. The testnet-10 test default is 10 KAS.
        </Path>
        <Path name="unbonding cooldown">
          Withdrawing waits for a DAA-score cooldown, <Code>unbond_age_daa</Code> = 36,000 on testnet-10, about one hour. The cooldown stops a node from leaving the
          moment it misbehaves.
        </Path>
        <Path name="slash">
          Permissionless, deterministic equivocation slashing. Anyone who holds two conflicting statements signed by the same <Code>node_pubkey</Code> for the same
          slot can submit both; the script checks the two signatures with CSFS and pays out the slash. There is no admin key and no custody by KasGate.
        </Path>
      </ul>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/staking/*" code={STAKING_EXAMPLE} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        The minimum stake and cooldown above are testnet-10 test values. Mainnet parameters are reserved for launch.
      </p>

      <h2 id="vouchers" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">3. Covenant-bound KAS compute-credit vouchers</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A voucher is a block of KAS-priced compute credit locked in a covenant. Its holder can pass it to a delegated sub-caller, for example a service that makes
        calls on the holder&apos;s behalf, without going back to the issuer:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="transfer">
          Hop-tracked signed delegation. The current holder signs the next hop over a message tagged <Code>KasGate-Compute-Voucher-Transfer-v1</Code>, and the covenant
          counts the hops so a delegation chain cannot grow without bound.
        </Path>
        <Path name="redeem">Only the current holder can redeem credit against a call; the signature is checked on chain.</Path>
        <Path name="refund">After the expiry DAA score, any unspent KAS returns to the issuer.</Path>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        On testnet-10 these are covenant-bound KAS vouchers, not tokens: there is no KCC-20 token standard or indexer live on testnet-10, so the credit stays plain KAS
        held by the script.
      </p>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/vouchers/*" code={VOUCHER_EXAMPLE} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Using them from your code</h2>
      <p className="mt-3 text-sm text-zinc-400">
        The request bodies above are plain JSON over HTTP, so any language works: see{" "}
        <Link href="/docs/any-language" className="text-kas-400 hover:underline">
          any language via HTTP 402
        </Link>
        . The exact fields for every route are in the OpenAPI 3.1 document at{" "}
        <a href="/openapi.yaml" className="text-kas-400 hover:underline">
          /openapi.yaml
        </a>
        , which is the reference if an example here differs.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
        {" · "}
        <Link href="/docs/channels" className="text-kas-400 hover:underline">
          Payment channels
        </Link>
        {" · "}
        <Link href="/docs/kasrelay" className="text-kas-400 hover:underline">
          KasRelay
        </Link>
        {" · "}
        <Link href="/docs/any-language" className="text-kas-400 hover:underline">
          Any language
        </Link>
      </p>
    </div>
  );
}
