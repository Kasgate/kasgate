import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import {
  circuitBrokenDetail,
  disputeLabel,
  formatUtc,
  positiveSompi,
  priceSpikeDetail,
  readDirectoryTrust,
  reputationLabel,
} from "./directory-trust.ts";
import { llmsTxt } from "./seo.ts";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));

test("older responses without the seven fields get quiet defaults", () => {
  for (const item of [undefined, null, {}, { slug: "a", price_sompi: "50000000" }]) {
    const t = readDirectoryTrust(item);
    assert.equal(t.priceSpikeWarning, false);
    assert.equal(t.circuitBroken, false);
    assert.equal(t.reputationScore, 100);
    assert.equal(t.disputeCount30d, 0);
    assert.equal(t.previousPriceSompi, null);
    assert.equal(t.priceUpdatedAt, null);
    assert.equal(t.circuitBrokenUntil, null);
    assert.equal(t.showReputation, false);
  }
  const nulled = readDirectoryTrust({
    price_updated_at: null,
    previous_price_sompi: null,
    price_spike_warning: null,
    circuit_broken: null,
    circuit_broken_until: null,
    reputation_score: null,
    dispute_count_30d: null,
  });
  assert.equal(nulled.priceSpikeWarning, false);
  assert.equal(nulled.circuitBroken, false);
  assert.equal(nulled.reputationScore, 100);
  assert.equal(nulled.disputeCount30d, 0);
  assert.equal(nulled.showReputation, false);
});

test("truthy non boolean flags never raise a warning", () => {
  const t = readDirectoryTrust({ price_spike_warning: "true", circuit_broken: 1 });
  assert.equal(t.priceSpikeWarning, false);
  assert.equal(t.circuitBroken, false);
});

test("price spike shows previous to current price in KAS and the updated time", () => {
  const item = { price_sompi: "150000000", previous_price_sompi: 50000000, price_spike_warning: true, price_updated_at: "2026-12-24T07:05:30Z" };
  const t = readDirectoryTrust(item);
  assert.equal(t.priceSpikeWarning, true);
  assert.equal(t.previousPriceSompi, "50000000");
  assert.equal(priceSpikeDetail(item), "Price changed from 0.50 KAS to 1.50 KAS. Updated 2026-12-24 07:05 UTC.");
});

test("price spike without previous price or timestamp stays readable", () => {
  assert.equal(priceSpikeDetail({ price_sompi: "150000000", price_spike_warning: true }), "The listed price rose sharply.");
  assert.equal(priceSpikeDetail({ previous_price_sompi: "50000000", price_spike_warning: true, price_updated_at: "nope" }), "Previous price 0.50 KAS.");
  assert.equal(priceSpikeDetail({ price_sompi: null, previous_price_sompi: 50000000, price_spike_warning: true, price_updated_at: "2026-12-24T14:05:00+07:00" }), "Previous price 0.50 KAS. Updated 2026-12-24 07:05 UTC.");
});

test("previous price normalization", () => {
  assert.equal(positiveSompi(1), "1");
  assert.equal(positiveSompi("250"), "250");
  for (const bad of [0, -5, 1.5, NaN, Infinity, true, "", "abc", "-1", "0", null, undefined, {}]) assert.equal(positiveSompi(bad), null, String(bad));
});

test("timestamps must be valid ISO 8601", () => {
  assert.equal(formatUtc("2026-12-24T07:05:30Z"), "2026-12-24 07:05 UTC");
  assert.equal(formatUtc("2026-12-24T07:05:30.123Z"), "2026-12-24 07:05 UTC");
  assert.equal(formatUtc("2026-12-24 07:05:30"), "2026-12-24 07:05 UTC");
  for (const bad of ["", "yesterday", "2026-13-45T00:00:00Z", 1234, null, undefined, "2026-12-24"]) assert.equal(formatUtc(bad), null, String(bad));
});

test("circuit broken with and without an end time", () => {
  const withUntil = { circuit_broken: true, circuit_broken_until: "2026-12-25T00:00:00Z" };
  assert.equal(readDirectoryTrust(withUntil).circuitBroken, true);
  assert.equal(circuitBrokenDetail(withUntil), "Circuit broken. New paid calls are paused until 2026-12-25 00:00 UTC.");
  assert.equal(circuitBrokenDetail({ circuit_broken: true }), "Circuit broken. New paid calls are paused while disputes are reviewed.");
  assert.equal(circuitBrokenDetail({ circuit_broken: true, circuit_broken_until: "bad" }), "Circuit broken. New paid calls are paused while disputes are reviewed.");
});

test("reputation score is clamped and rounded, defaulting to 100", () => {
  assert.equal(readDirectoryTrust({ reputation_score: -5 }).reputationScore, 0);
  assert.equal(readDirectoryTrust({ reputation_score: 140 }).reputationScore, 100);
  assert.equal(readDirectoryTrust({ reputation_score: NaN }).reputationScore, 100);
  assert.equal(readDirectoryTrust({ reputation_score: Infinity }).reputationScore, 100);
  assert.equal(readDirectoryTrust({ reputation_score: "74" }).reputationScore, 100);
  assert.equal(readDirectoryTrust({ reputation_score: 81.6 }).reputationScore, 82);
  assert.equal(readDirectoryTrust({ reputation_score: 74 }).reputationScore, 74);
});

test("dispute count normalization", () => {
  for (const bad of [-1, 1.5, NaN, Infinity, "3", true, null, undefined]) assert.equal(readDirectoryTrust({ dispute_count_30d: bad }).disputeCount30d, 0, String(bad));
  assert.equal(readDirectoryTrust({ dispute_count_30d: 3 }).disputeCount30d, 3);
});

test("reputation line only when score below 100 or disputes above 0", () => {
  assert.equal(readDirectoryTrust({ reputation_score: 100, dispute_count_30d: 0 }).showReputation, false);
  const low = readDirectoryTrust({ reputation_score: 82 });
  assert.equal(low.showReputation, true);
  assert.equal(reputationLabel(low), "Reputation 82/100");
  assert.equal(disputeLabel(low), null);
  const disputed = readDirectoryTrust({ reputation_score: 100, dispute_count_30d: 1 });
  assert.equal(disputed.showReputation, true);
  assert.equal(disputeLabel(disputed), "1 dispute in 30d");
  const both = readDirectoryTrust({ reputation_score: 74, dispute_count_30d: 3 });
  assert.equal(both.showReputation, true);
  assert.equal(reputationLabel(both), "Reputation 74/100");
  assert.equal(disputeLabel(both), "3 disputes in 30d");
});

test("directory card renders the badges and reputation indicator with stable data attributes", () => {
  const src = readFileSync(here("../components/directory-trust-badges.tsx"), "utf8");
  assert.match(src, /data-directory-badge="price-spike"/);
  assert.match(src, /data-directory-badge="circuit-broken"/);
  assert.match(src, /data-directory-reputation=""/);
  assert.match(src, /if \(!t\.priceSpikeWarning && !t\.circuitBroken && !t\.showReputation\) return null;/);
  const explorer = readFileSync(here("../components/directory-explorer.tsx"), "utf8");
  assert.match(explorer, /<DirectoryTrustBadges entry=\{e\} \/>/);
});

const KEYS = [
  "price_updated_at",
  "previous_price_sompi",
  "price_spike_warning",
  "circuit_broken",
  "circuit_broken_until",
  "reputation_score",
  "dispute_count_30d",
  "X-KasGate-Expected-Price-Sompi",
  "X-KasGate-Max-Drift-Bps",
  "X-KasGate-Max-Price-Sompi",
  "price_drift_exceeded",
  "POST /v1/disputes",
  "response_sha256",
  "kasgate-receipt-v2",
];

test("docs, llms.txt and README document pricing abuse resistance", () => {
  const docs = readFileSync(here("../app/docs/kasrelay/page.tsx"), "utf8");
  const index = readFileSync(here("../app/docs/page.tsx"), "utf8");
  const readme = readFileSync(here("../../../README.md"), "utf8");
  assert.match(index, /\/docs\/kasrelay#pricing-abuse-resistance/);
  assert.match(docs, /id="pricing-abuse-resistance"/);
  for (const text of [docs, readme, llmsTxt(true), llmsTxt(false)]) {
    for (const k of KEYS) assert.ok(text.includes(k), "missing " + k);
    assert.match(text, /[Pp]ricing abuse resistance/);
  }
});

test("new pricing abuse resistance copy has no em or en dashes and no prose hyphens", () => {
  const B = String.fromCharCode(96);
  const codeSpan = new RegExp(B + "[^" + B + "]*" + B, "g");
  const strip = (s) =>
    s
      .replace(/<code[\s\S]*?<\/code>/g, " ")
      .replace(codeSpan, " ")
      .replace(/className="[^"]*"/g, " ")
      .replace(/X-KasGate[\w-]*/g, " ")
      .replace(/kasgate-receipt-v2/g, " ")
      .replace(/\/?[\w.]*\/[\w./{}#-]*/g, " ")
      .replace(/(?:href|id|data-[\w-]+)="[^"]*"/g, " ");
  const kasrelay = readFileSync(here("../app/docs/kasrelay/page.tsx"), "utf8");
  const start = kasrelay.indexOf('id="pricing-abuse-resistance"');
  const section = kasrelay.slice(start, kasrelay.indexOf("All docs", start));
  const readme = readFileSync(here("../../../README.md"), "utf8");
  const rStart = readme.indexOf("### Pricing abuse resistance");
  const readmeSection = readme.slice(rStart, readme.indexOf("## Architecture", rStart));
  const llmsSection = (txt) => {
    const i = txt.indexOf("## Pricing abuse resistance");
    return txt.slice(i, txt.indexOf("\n## ", i + 5));
  };
  const index = readFileSync(here("../app/docs/page.tsx"), "utf8");
  const cStart = index.indexOf('href: "/docs/kasrelay#pricing-abuse-resistance"');
  const card = index.slice(cStart, index.indexOf("},", cStart));
  const badge = readFileSync(here("../components/directory-trust-badges.tsx"), "utf8");
  const helper = readFileSync(here("./directory-trust.ts"), "utf8");
  const helperStrings = [...helper.matchAll(new RegExp(B + "([^" + B + "]*)" + B + '|"([^"]*)"', "g"))].map((m) => m[1] ?? m[2]).filter((s) => /\s/.test(s) && !s.includes("toLocaleString")).join("\n");
  for (const chunk of [section, readmeSection, llmsSection(llmsTxt(true)), llmsSection(llmsTxt(false)), card, badge, helperStrings]) {
    const prose = strip(chunk);
    assert.ok(!/[\u2014\u2013]/.test(chunk), "dash found: " + chunk.slice(0, 80));
    assert.ok(!/[A-Za-z]-[A-Za-z]/.test(prose), "prose hyphen found: " + (prose.match(/\S*[A-Za-z]-[A-Za-z]\S*/) ?? [""])[0]);
    assert.ok(!/\b[vV]2\b/.test(prose), "V2 in prose");
  }
});
