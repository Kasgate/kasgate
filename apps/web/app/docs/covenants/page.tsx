import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import type { ReactNode } from "react";
import { CodeBlock } from "@/components/code-block";
import { STATIC_TN10_COVENANT_PARAMS, loadCovenantParams } from "@/lib/server/covenants-params-proxy";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Covenant upgrades (Testnet)" : "Covenant upgrades (Testnet 10 only)",
  description: IS_TESTNET
    ? "Streaming micro-call vaults, KasRelay node staking vaults and covenant-bound KAS compute-credit vouchers on Kaspa testnet-10. KAS only, non-custodial."
    : "Streaming micro-call vaults, KasRelay node staking vaults and covenant bound KAS compute credit vouchers. Available on Kaspa Testnet 10 only until Mainnet covenant activation. KAS only, non custodial.", path: "/docs/covenants" });

/** Rendered per request (the gateway fetch inside keeps a one minute data cache), so a build never bakes in fallback values. */
export const dynamic = "force-dynamic";

/** Covenant features are live on Testnet 10 only, so every covenant curl example targets the Testnet 10 gateway. */
const GATEWAY = "https://gw-testnet.kasgate.app";
const SOMPI_PER_KAS = 100_000_000n;
/** Testnet-10 produces about ten blocks (DAA score steps) per second. */
const DAA_PER_SECOND = 10;

function pick(doc: unknown, path: string[]): unknown {
  let cur: unknown = doc;
  for (const key of path) {
    if (!cur || typeof cur !== "object" || Array.isArray(cur)) return undefined;
    cur = (cur as Record<string, unknown>)[key];
  }
  return cur;
}

const TAG_RE = /^KasGate-[A-Za-z0-9-]{1,80}-v[0-9]{1,3}$/;

function asTag(value: unknown): string | undefined {
  return typeof value === "string" && TAG_RE.test(value) ? value : undefined;
}

/** The testnet-10 gateway is KAS only: any other asset is treated as not provided. */
function asKas(value: unknown): string | undefined {
  return value === "KAS" ? "KAS" : undefined;
}

function asCount(value: unknown, min = 0): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min ? value : undefined;
}

function formatCount(n: number): string {
  return n.toLocaleString("en-US");
}

/** Exact fixed-point KAS from integer sompi, never exponent notation: 1 sompi is 0.00000001 KAS. */
function formatKas(sompi: number): string {
  const total = BigInt(sompi);
  const whole = (total / SOMPI_PER_KAS).toLocaleString("en-US");
  const frac = (total % SOMPI_PER_KAS).toString().padStart(8, "0").replace(/0+$/, "");
  return (frac ? whole + "." + frac : whole) + " KAS";
}

function formatSompiKas(sompi: number): string {
  return formatKas(sompi) + " (" + formatCount(sompi) + " sompi)";
}

/** A DAA score span as wall-clock time at the testnet-10 block rate; zero is "no wait" rather than a rounded minute. */
function formatSpan(daa: number): string {
  if (daa === 0) return "no wait";
  const seconds = Math.round(daa / DAA_PER_SECOND);
  if (seconds < 60) return "about " + Math.max(1, seconds) + " s";
  if (seconds < 3600) return "about " + Math.round(seconds / 60) + " min";
  if (seconds < 172_800) return "about " + Math.round(seconds / 3600) + " h";
  return "about " + Math.round(seconds / 86_400) + " days";
}

function formatDaa(daa: number): string {
  return formatCount(daa) + " DAA score (" + formatSpan(daa) + ")";
}

function formatFee(perMille: number, minOut: number): string {
  return String(perMille / 10) + "% (minimum " + formatKas(minOut) + ")";
}

interface ParamRow {
  label: string;
  value: string;
  live: boolean;
}

/** The numbers the prose and the examples quote: from the live document when valid, else the testnet-10 default. */
interface Facts {
  minStake: number;
  minFunding: number;
  unbond: number;
  streamTimeout: number;
  streamCutoff: number;
  minCapacity: number;
  voucherExpiry: number;
  minVoucher: number;
  feePerMille: number;
  minOut: number;
}

function buildFacts(live: unknown): Facts {
  const d = STATIC_TN10_COVENANT_PARAMS;
  return {
    minStake: asCount(pick(live, ["staking", "min_stake_sompi"]), 1) ?? d.staking.min_stake_sompi,
    minFunding: asCount(pick(live, ["staking", "min_stake_funding_sompi"]), 1) ?? d.staking.min_stake_funding_sompi,
    unbond: asCount(pick(live, ["staking", "unbond_age_daa"])) ?? d.staking.unbond_age_daa,
    streamTimeout: asCount(pick(live, ["streaming", "timeout_age_daa"]), 1) ?? d.streaming.timeout_age_daa,
    streamCutoff: asCount(pick(live, ["close_cutoff_buffer_daa"])) ?? d.close_cutoff_buffer_daa,
    minCapacity: asCount(pick(live, ["streaming", "min_capacity_sompi"]), 1) ?? d.streaming.min_capacity_sompi,
    voucherExpiry: asCount(pick(live, ["vouchers", "expiry_age_daa"]), 1) ?? d.vouchers.expiry_age_daa,
    minVoucher: asCount(pick(live, ["vouchers", "min_amount_sompi"]), 1) ?? d.vouchers.min_amount_sompi,
    feePerMille: asCount(pick(live, ["fee_per_mille"]), 1) ?? d.fee_per_mille,
    minOut: asCount(pick(live, ["min_out_sompi"]), 1) ?? d.min_out_sompi,
  };
}

/** One row per displayed parameter: the live value when the gateway document has a valid one, else the testnet-10 default. */
function buildRows(live: unknown): ParamRow[] {
  const d = STATIC_TN10_COVENANT_PARAMS;
  const row = (label: string, liveValue: string | undefined, fallback: string): ParamRow => ({
    label,
    value: liveValue ?? fallback,
    live: liveValue !== undefined,
  });
  const counted = (label: string, path: string[], min: number, fmt: (n: number) => string, fallback: number): ParamRow => {
    const n = asCount(pick(live, path), min);
    return row(label, n === undefined ? undefined : fmt(n), fmt(fallback));
  };
  const fee = asCount(pick(live, ["fee_per_mille"]), 1);
  const floor = asCount(pick(live, ["min_out_sompi"]), 1);
  return [
    row("Network", pick(live, ["network"]) === (IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet") ? (pick(live, ["network"]) as string) : undefined, IS_TESTNET ? d.network : "kaspa:mainnet"),
    row("Asset", asKas(pick(live, ["asset"])), d.asset),
    row("Streaming vault domain", asTag(pick(live, ["streaming", "domain_separator"])), d.streaming.domain_separator),
    counted("Streaming refund age (timeout_age_daa)", ["streaming", "timeout_age_daa"], 1, formatDaa, d.streaming.timeout_age_daa),
    counted("Minimum streaming vault capacity", ["streaming", "min_capacity_sompi"], 1, formatSompiKas, d.streaming.min_capacity_sompi),
    counted("Minimum node stake", ["staking", "min_stake_sompi"], 1, formatSompiKas, d.staking.min_stake_sompi),
    counted("Minimum stake funding", ["staking", "min_stake_funding_sompi"], 1, formatSompiKas, d.staking.min_stake_funding_sompi),
    counted("Unbonding cooldown (unbond_age_daa)", ["staking", "unbond_age_daa"], 0, formatDaa, d.staking.unbond_age_daa),
    row("Equivocation domain", asTag(pick(live, ["staking", "domain_separator"])), d.staking.domain_separator),
    row("Voucher transfer domain", asTag(pick(live, ["vouchers", "transfer_domain_separator"])), d.vouchers.transfer_domain_separator),
    row("Voucher redemption domain", asTag(pick(live, ["vouchers", "redemption_domain_separator"])), d.vouchers.redemption_domain_separator),
    counted("Voucher expiry (expiry_age_daa)", ["vouchers", "expiry_age_daa"], 1, formatDaa, d.vouchers.expiry_age_daa),
    counted("Minimum voucher amount", ["vouchers", "min_amount_sompi"], 1, formatSompiKas, d.vouchers.min_amount_sompi),
    row(
      "Settlement fee",
      fee !== undefined && floor !== undefined ? formatFee(fee, floor) : undefined,
      formatFee(d.fee_per_mille, d.min_out_sompi),
    ),
  ];
}

const PUBKEY = "<64 hex chars>";
const SIG = "<128 hex chars>";
const JSON_HEADER = '  -H "Content-Type: application/json" \\';

/** Builds a multi-line shell snippet from its lines. */
function lines(...parts: string[]): string {
  return parts.join("\n");
}

function streamingExample(f: Facts): string {
  return lines(
    "# Register a vault the buyer funded. The buyer signs the registration; capacity_sompi is at least " + formatKas(f.minCapacity),
    "curl -s -X POST " + GATEWAY + "/v1/covenants/streaming/register \\",
    JSON_HEADER,
    '  -d \'{"buyer_pubkey":"' + PUBKEY + '","seller_pubkey":"' + PUBKEY + '","covenant_id":"' + PUBKEY + '","capacity_sompi":' + f.minCapacity + ',"buyer_sig":"' + SIG + "\"}'",
    "",
    "# Record the buyer's latest signed batch voucher. sequence only goes up; settled_sompi is cumulative and at least " + 2 * f.minOut + " (twice the " + formatKas(f.minOut) + " output floor)",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/streaming/<vault_id>/batch \\",
    JSON_HEADER,
    '  -d \'{"sequence":7,"batch_calls":120,"settled_sompi":120000000,"voucher_sig":"' + SIG + "\"}'",
    "",
    "# Read the vault, its latest accepted voucher and the exact settlement figures",
    "curl -s " + GATEWAY + "/v1/covenants/streaming/<vault_id>",
  );
}

function stakingExample(f: Facts): string {
  return lines(
    "# Register a stake. stake_sompi is at least " + formatKas(f.minFunding) + " (the minimum stake plus the miner fee for initiate_unbond)",
    "# funding_txid and funding_index are optional: only stakes whose funding output the gateway verified on chain are listed",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/staking/register \\",
    JSON_HEADER,
    '  -d \'{"node_pubkey":"' + PUBKEY + '","node_slug":"my-relay","covenant_id":"' + PUBKEY + '","stake_sompi":' + f.minFunding + ',"node_sig":"' + SIG + '","funding_txid":"' + PUBKEY + "\",\"funding_index\":0}'",
    "",
    "# List verified stakes (status: active or slashable; limit 1-200, default 50; offset default 0)",
    "curl -s '" + GATEWAY + "/v1/covenants/staking?status=active&limit=50&offset=0'",
    "",
    "# Read one stake and its state",
    "curl -s " + GATEWAY + "/v1/covenants/staking/<vault_id>",
    "",
    "# Submit an equivocation proof: two different payloads signed by the node for one epoch (32-byte hashes, 64-byte signatures)",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/staking/<vault_id>/slash-proof \\",
    JSON_HEADER,
    '  -d \'{"epoch_hash":"' + PUBKEY + '","payload_a":"' + PUBKEY + '","payload_b":"' + PUBKEY + '","sig_a":"' + SIG + '","sig_b":"' + SIG + "\"}'",
  );
}

function voucherExample(f: Facts): string {
  return lines(
    "# Issue a voucher: amount_sompi is at least " + f.minVoucher + " (" + formatKas(f.minVoucher) + "). The issuer signs it.",
    "# expiry_age_daa is optional and pinned to " + f.voucherExpiry + "; any other value is rejected",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/vouchers/issue \\",
    JSON_HEADER,
    '  -d \'{"issuer_pubkey":"' + PUBKEY + '","holder_pubkey":"' + PUBKEY + '","seller_pubkey":"' + PUBKEY + '","covenant_id":"' + PUBKEY + '","amount_sompi":300000000,"issuer_sig":"' + SIG + "\"}'",
    "",
    "# The holder delegates up to cap_sompi to exactly one sub-agent (a single delegation, no hop counter)",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/vouchers/<voucher_id>/transfer \\",
    JSON_HEADER,
    '  -d \'{"sub_agent_pubkey":"' + PUBKEY + '","cap_sompi":100000000,"holder_sig":"' + SIG + "\"}'",
    "",
    "# The active redeemer (the sub-agent once delegated, otherwise the holder) signs the redemption the seller will settle",
    "curl -s -X POST " + GATEWAY + "/v1/covenants/vouchers/<voucher_id>/redeem \\",
    JSON_HEADER,
    '  -d \'{"redeemer_pubkey":"' + PUBKEY + '","sequence":1,"amount_sompi":' + f.minVoucher + ',"redeemer_sig":"' + SIG + "\"}'",
    "",
    "# Read a voucher, its delegation and its redemption",
    "curl -s " + GATEWAY + "/v1/covenants/vouchers/<voucher_id>",
  );
}

const PARAMS_EXAMPLE = lines(
  "# Same-origin proxy, cached for a minute",
  "curl -s https://testnet.kasgate.app/api/covenants/params",
  "",
  "# The gateway route it reads",
  "curl -s " + GATEWAY + "/v1/covenants/params",
);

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

type Source = "live" | "partial" | "fallback";

const BADGE: Record<Source, { label: string; className: string }> = {
  live: { label: "live", className: "border-emerald-800 bg-emerald-950/50 text-emerald-300" },
  partial: { label: "partial", className: "border-amber-800 bg-amber-950/50 text-amber-300" },
  fallback: { label: IS_TESTNET ? "testnet-10 defaults" : "static defaults", className: "border-zinc-700 bg-zinc-900 text-zinc-300" },
};

export default async function CovenantsDocsPage() {
  const loaded = await loadCovenantParams();
  const live = loaded.source === "live" ? loaded.params : undefined;
  const rows = buildRows(live);
  const f = buildFacts(live);
  const source: Source = loaded.source === "fallback" ? "fallback" : rows.every((r) => r.live) ? "live" : "partial";
  const badge = BADGE[source];
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Covenant upgrades</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet 10 only</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        Three SilverScript covenants move more of a KasGate payment into Kaspa script itself: streaming micro-call vaults, KasRelay node staking vaults and
        covenant bound compute credit vouchers. {IS_TESTNET ? "Everything here runs on Kaspa testnet-10, is priced in free test KAS that has no value, and is non-custodial." : "Covenant features are available on Testnet 10 only until Mainnet covenant activation, so the examples below call the Testnet 10 gateway. Everything here is priced in KAS and is non custodial."}
        The gateway is a registry and verifier: it holds no key, and it never builds, signs or submits a transaction.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        Two kinds of operation appear below. <strong className="font-medium text-zinc-300">Spend paths</strong> (<Code>coop_close</Code>, <Code>batch_close</Code>,{" "}
        <Code>refund</Code>, <Code>initiate_unbond</Code>, <Code>complete_unbond</Code>, <Code>slash</Code>, <Code>redeem</Code>, <Code>redeem_delegated</Code>) are
        entry points of the Kaspa script. You build and sign those transactions yourself and submit them to a {IS_TESTNET ? "testnet-10" : "Kaspa"} node.{" "}
        <strong className="font-medium text-zinc-300">Gateway routes</strong> under <Code>/v1/covenants/*</Code> only register, verify and report state. Request
        bodies are strict JSON: amounts are integers in sompi (not quoted strings), and an unknown field is a 422.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">{IS_TESTNET ? "Testnet-10 parameters" : "Covenant parameters"}</h2>
      <p className="mt-3 text-sm text-zinc-400">
        {source === "live" && <>Live from the gateway, read fresh on each page load. </>}
        {source === "partial" && <>Live from the gateway, read fresh on each page load. Rows marked default were not in the gateway document and show the {IS_TESTNET ? "testnet-10" : "static"} default. </>}
        {source === "fallback" && <>The gateway could not be reached just now, so these are the static {IS_TESTNET ? "testnet-10" : ""} defaults. They refresh on their own once it answers. </>}
        The same document is at <Code>GET /api/covenants/params</Code>.{" "}
        <span className={"badge font-mono " + badge.className} data-testid="params-source" data-source={source}>
          {badge.label}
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
              <tr key={r.label} data-live={r.live ? "true" : "false"}>
                <td className="px-3 py-2 align-top text-zinc-400">{r.label}</td>
                <td className="break-all px-3 py-2 align-top font-mono text-[13px]">{r.value}</td>
                <td className="whitespace-nowrap px-3 py-2 align-top text-xs text-zinc-500">{r.live ? "gateway" : "default"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="mt-4">
        <CodeBlock title="shell" code={networkSample(PARAMS_EXAMPLE)} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        {IS_TESTNET ? "These are testnet-10 test values. Mainnet parameters are reserved for launch and will be published here when they are final." : "Values marked default are the published static defaults; the live values come from the gateway."}
      </p>

      <h2 id="streaming" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">1. Streaming micro-call vaults</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A buyer funds one vault and pays for many small calls against it, extending the idea of a{" "}
        <Link href="/docs/channels" className="text-kas-400 hover:underline">
          payment channel
        </Link>{" "}
        with a spending rule enforced by the script. Each call batch raises a cumulative total that the buyer signs. The vault pays the seller the settled amount
        minus the treasury fee ({String(f.feePerMille / 10)}%, minimum {formatKas(f.minOut)}). It can end three ways, all of them on-chain spends:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="coop_close">Cooperative instant batch close. Buyer and seller both sign one settlement transaction and it is spendable immediately, with no waiting period.</Path>
        <Path name="batch_close">
          Unilateral batch close. The seller alone settles the buyer&apos;s latest signed <Code>sequence</Code>, <Code>batch_calls</Code> and cumulative{" "}
          <Code>settled_sompi</Code>, presenting the buyer&apos;s signature, which the script checks with CSFS (CheckSigFromStack) over a message tagged with the
          domain <Code>KasGate-Streaming-Vault-v1</Code>. The buyer cannot be made to pay more than they signed.
        </Path>
        <Path name="refund">
          DAA-score buyer refund. Once the vault output is {formatDaa(f.streamTimeout)} old, the buyer reclaims whatever the seller has not settled, even if the
          seller disappears. Sellers should close and confirm at least {formatDaa(f.streamCutoff)} before refund opens; the gateway publishes{" "}
          <Code>close_cutoff_buffer_daa</Code> in <Code>/v1/covenants/params</Code> as the recommended buffer but does not track on-chain vault
          age.
        </Path>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        The gateway routes below register a funded vault and keep the latest valid voucher, so the seller always has the signature it needs for{" "}
        <Code>batch_close</Code>.
      </p>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/streaming/*" code={networkSample(streamingExample(f))} />
      </div>

      <h2 id="staking" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">2. KasRelay node staking vaults</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A{" "}
        <Link href="/docs/kasrelay" className="text-kas-400 hover:underline">
          KasRelay
        </Link>{" "}
        operator can lock KAS against a node key to show it has something to lose. The rules live in the script, with no admin key and no custody by KasGate:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="minimum stake">
          The vault only counts a stake of at least {formatKas(f.minStake)}, bound to the operator&apos;s <Code>node_pubkey</Code>. Fund at least{" "}
          {formatKas(f.minFunding)} so the vault output still holds the minimum after the miner fee when unbonding starts.
        </Path>
        <Path name="initiate_unbond → complete_unbond">
          Withdrawing takes two steps. <Code>initiate_unbond</Code> moves the stake from the <Code>ACTIVE</Code> to the <Code>UNBONDING</Code> state and restarts its
          age. <Code>complete_unbond</Code> only works once the cooldown, <Code>unbond_age_daa</Code> = {formatCount(f.unbond)}{IS_TESTNET ? " on testnet-10" : ""} ({formatSpan(f.unbond)}),
          has passed. The stake stays slashable the whole time, so a node cannot leave the moment it misbehaves.
        </Path>
        <Path name="slash">
          Permissionless, deterministic equivocation slashing, valid in both the <Code>ACTIVE</Code> and the <Code>UNBONDING</Code> state. Anyone who holds two
          different payloads signed by the same <Code>node_pubkey</Code> for the same epoch can spend with both signatures; the script checks them with dual CSFS
          signatures and pays out to the slash destination fixed in the vault. The gateway only marks a vault <Code>slashable</Code> after verifying a proof; the
          on-chain <Code>slash</Code> spend is what pays out.
        </Path>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        A node must sign at most one payload per epoch, because a second, different one is exactly the proof that slashes it. The staking routes below register a
        stake, list stakes whose funding output the gateway verified, and accept proofs. {IS_TESTNET ? "The minimum stake and cooldown are testnet-10 test values; mainnet parameters are reserved for launch." : "The minimum stake and cooldown are the values shown in the parameters above."}
      </p>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/staking/*" code={networkSample(stakingExample(f))} />
      </div>

      <h2 id="vouchers" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">3. Covenant-bound KAS compute-credit vouchers</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A voucher is a block of KAS-priced compute credit locked in a covenant. Its holder can delegate it once to a sub-agent, for example a service that makes
        calls on the holder&apos;s behalf, without going back to the issuer:
      </p>
      <ul className="mt-3 space-y-2">
        <Path name="transfer (delegation)">
          Single delegation with a cap. The holder signs a delegation to one <Code>sub_agent_pubkey</Code> up to <Code>cap_sompi</Code>, over a message tagged{" "}
          <Code>KasGate-Compute-Voucher-Transfer-v1</Code>. There is no multi-hop counter, and an on-chain delegation cannot be revoked: the cap and the expiry bound it.
        </Path>
        <Path name="redeem / redeem_delegated">
          Single-spend. The seller settles the voucher in one transaction, with the redeemer&apos;s CSFS signature: the holder&apos;s for <Code>redeem</Code>, or the
          holder&apos;s delegation plus the sub-agent&apos;s for <Code>redeem_delegated</Code>. That one spend pays the seller the amount minus the fee and returns any
          change to the holder. The smallest voucher that can settle is {formatSompiKas(f.minVoucher)}.
        </Path>
        <Path name="refund">
          After <Code>expiry_age_daa</Code> ({formatCount(f.voucherExpiry)} DAA score, {formatSpan(f.voucherExpiry)}) the <strong className="font-medium text-zinc-300">holder</strong>{" "}
          reclaims any unspent KAS with <Code>refund(sig holder_sig)</Code>.
        </Path>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        The gateway accepts redemptions from exactly one active redeemer per voucher, the sub-agent once delegated and otherwise the holder, so settling one
        redeemer&apos;s calls never forfeits another&apos;s. {IS_TESTNET ? "On testnet-10 these" : "These"} are covenant-bound KAS vouchers, not tokens: there is no KCC-20 token standard or
        indexer live {IS_TESTNET ? "on testnet-10" : "on Kaspa"}, so the credit stays plain KAS held by the script.
      </p>
      <div className="mt-4">
        <CodeBlock title="shell · /v1/covenants/vouchers/*" code={networkSample(voucherExample(f))} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Using them from your code</h2>
      <p className="mt-3 text-sm text-zinc-400">
        The request bodies above are plain JSON over HTTP, so any language works: see{" "}
        <Link href="/docs/any-language" className="text-kas-400 hover:underline">
          any language via HTTP 402
        </Link>
        . Errors come back as <Code>{'{"error","message"}'}</Code> with <Code>Cache-Control: no-store</Code>; a bad signature is a 401 and a conflict with already
        accepted state (a stale sequence, say) is a 409. The OpenAPI 3.1 document at{" "}
        <a href="/openapi.yaml" className="text-kas-400 hover:underline">
          /openapi.yaml
        </a>{" "}
        lists the exact fields for every route.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}
