import assert from "node:assert/strict";
import test from "node:test";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const PARTNER = /change[\s_-]?now|changelly/i;

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) walk(p, out);
    else if (/\.(tsx?|mjs|jsx?|md|json)$/.test(name)) out.push(p);
  }
  return out;
}

test("no swap partner names in user-facing web pages, components, checkout script or fee preview", () => {
  const files = [
    ...walk(join(root, "app")),
    ...walk(join(root, "components")),
    join(root, "lib/kasgate-pay-auto-js.ts"),
    join(root, "lib/fee-preview.ts"),
    join(root, "lib/kasgate-pay-stablecoin.ts"),
  ];
  assert.ok(files.length > 20, "expected to scan the web sources");
  const hits = files.filter((f) => PARTNER.test(readFileSync(f, "utf8"))).map((f) => f.slice(root.length));
  assert.deepEqual(hits, []);
});

const PARTNER_SPLIT = /0\.4\s?%|\b40\s?bps\b|partner commission|partner fee|partner's [0-9.]+% fee|affiliate/i;

test("no swap partner commission or split percentage in user-facing web sources", () => {
  const files = [...walk(join(root, "app")), ...walk(join(root, "components")), ...walk(join(root, "lib"))]
    .filter((f) => !/\.test\.(mjs|ts)$/.test(f));
  const hits = files.filter((f) => PARTNER_SPLIT.test(readFileSync(f, "utf8"))).map((f) => f.slice(root.length));
  assert.deepEqual(hits, []);
});

test("internal swap provider ids are mapped to a generic public label", async () => {
  const { swapProviderLabel } = await import("./kasgate-pay-stablecoin.ts");
  assert.equal(swapProviderLabel("mock"), "Simulated swap partner (TN10)");
  for (const id of ["changenow", "changelly", "CHANGENOW", "other", "", null, undefined]) {
    assert.equal(swapProviderLabel(id), "Swap liquidity partner");
  }
  const auto = readFileSync(join(root, "lib/kasgate-pay-auto-js.ts"), "utf8");
  assert.match(auto, /Fixed-rate quote from " \+ swapPartnerLabel\(q\.provider\)/);
  const panel = readFileSync(join(root, "components/stablecoin-settlement-panel.tsx"), "utf8");
  assert.doesNotMatch(panel, /\{settlement\.provider\}/);
});
