
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile, stat } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const EM_EN_DASH = /[\u2013\u2014]/;
const HYPHEN_BETWEEN_WORDS = /[A-Za-z]-[A-Za-z]/;

test("bundled KasGate logo mark exists and is a non-empty PNG", async () => {
  const icon = join(root, "assets", "kasgate-icon.png");
  const info = await stat(icon);
  assert.ok(info.isFile());
  assert.ok(info.size > 0);
  const bytes = await readFile(icon);
  assert.deepEqual([...bytes.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(bytes.readUInt32BE(16), 192);
  assert.equal(bytes.readUInt32BE(20), 192);
});

test("bundled official Kaspa coin mark exists and is a 192 x 192 PNG", async () => {
  const icon = join(root, "assets", "kaspa-icon.png");
  const info = await stat(icon);
  assert.ok(info.isFile());
  assert.ok(info.size > 0);
  const bytes = await readFile(icon);
  assert.deepEqual([...bytes.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(bytes.readUInt32BE(16), 192);
  assert.equal(bytes.readUInt32BE(20), 192);
});

test("README points to the bundled icon for app branding and lists KAS, USDC, and USDT", async () => {
  const readme = await readFile(join(root, "README.md"), "utf8");
  assert.match(readme, /## App branding/);
  assert.match(readme, /assets\/kasgate-icon\.png/);
  assert.match(readme, /Shopify Partners/);
  assert.match(readme, /assets\/kaspa-icon\.png/);
  const intro = readme.split("\n").slice(0, 3).join("\n");
  for (const asset of ["KAS", "USDC", "USDT"]) {
    assert.match(intro, new RegExp("\\b" + asset + "\\b"), "intro mentions " + asset);
  }
  assert.doesNotMatch(readme, EM_EN_DASH);
  assert.doesNotMatch(readme, /\bv2\b/i);
  assert.doesNotMatch(intro, HYPHEN_BETWEEN_WORDS);
});

test("package description has clean punctuation", async () => {
  const pkg = JSON.parse(await readFile(join(root, "package.json"), "utf8"));
  assert.doesNotMatch(pkg.description, EM_EN_DASH);
  assert.doesNotMatch(pkg.description, HYPHEN_BETWEEN_WORDS);
  assert.doesNotMatch(pkg.description, /\bv2\b/i);
});
