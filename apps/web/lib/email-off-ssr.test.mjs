import assert from "node:assert/strict";
import test from "node:test";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { containsEmailAddress, emailOffHtml, escapeHtml, guardedCodeHtml } from "../components/email-off.tsx";
import { curlRegisterMerchant } from "./snippets.ts";

const root = fileURLToPath(new URL("..", import.meta.url));

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.(tsx|ts)$/.test(name) && !/\.test\./.test(name)) out.push(full);
  }
  return out;
}

const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;

/**
 * Lines that hold an email address but never render it as an HTML text node or mailto href:
 * input placeholders (edge email obfuscation leaves attributes other than mailto href alone),
 * page metadata (meta tags), and exported constants consumed by guarded components.
 */
function isNonRendered(line) {
  const t = line.trim();
  if (/^\/\//.test(t) || /^\*/.test(t)) return true;
  if (/placeholder=/.test(t)) return true;
  if (/^export const metadata\b/.test(t) || /\bdescription: "[^"]*@[^"]*", path:/.test(t)) return true;
  if (/^export const [A-Z_]*EMAIL = "/.test(t)) return true;
  return false;
}

function isGuarded(line) {
  return /email_off|EmailOffLink|EmailOffText|<EmailOff[\s>]/.test(line);
}

test("SSR sources: every rendered email address or mailto link is guarded with email_off", () => {
  const files = [...walk(join(root, "app")), ...walk(join(root, "components")), ...walk(join(root, "lib"))];
  const unguarded = [];
  let seen = 0;
  for (const file of files) {
    const rel = relative(root, file);
    if (rel === join("components", "email-off.tsx")) continue;
    const lines = readFileSync(file, "utf8").split("\n");
    lines.forEach((line, i) => {
      const emails = line.match(EMAIL) ?? [];
      const mailto = /mailto:/.test(line);
      if (emails.length === 0 && !mailto) return;
      if (isNonRendered(line)) return;
      seen += 1;
      if (isGuarded(line)) return;
      // Data passed into a guarded component: a mailto href on its own line inside an EmailOffLink,
      // a mailto entry rendered through EmailOff, or snippet text rendered by CodeBlock.
      const windowText = lines.slice(Math.max(0, i - 3), i + 3).join("\n");
      if (mailto && /EmailOffLink|EmailOff\b/.test(windowText)) return;
      if (rel === join("lib", "snippets.ts")) return;
      if (rel === join("app", "about", "page.tsx") && mailto && /EmailOff/.test(readFileSync(file, "utf8"))) return;
      if (rel === join("app", "contact", "page.tsx") && mailto && /<EmailOffLink/.test(readFileSync(file, "utf8"))) return;
      unguarded.push(rel + ":" + (i + 1) + ": " + line.trim());
    });
  }
  assert.ok(seen >= 8, "audit found the known email locations, saw " + seen);
  assert.deepEqual(unguarded, [], "unguarded SSR email locations:\n" + unguarded.join("\n"));
});

test("registration sample email is rendered through the guarded CodeBlock", () => {
  assert.ok(containsEmailAddress(curlRegisterMerchant("https://gw.kasgate.app")));
  for (const consumer of ["app/developers/page.tsx", "components/onboarding-wizard.tsx"]) {
    const src = readFileSync(join(root, consumer), "utf8");
    assert.match(src, /<CodeBlock[^>]*code=\{curlRegisterMerchant\(/, consumer + " renders the registration sample in CodeBlock");
  }
  const block = readFileSync(join(root, "components", "code-block.tsx"), "utf8");
  assert.match(block, /containsEmailAddress\(code\)/);
  assert.match(block, /dangerouslySetInnerHTML=\{\{ __html: guardedCodeHtml\(code\) \}\}/);
  // Copy still uses the raw code string, so the clipboard never receives comment text.
  assert.match(block, /<CopyButton value=\{code\}/);
});

test("email_off helpers escape HTML and wrap content in email_off comments", () => {
  assert.equal(escapeHtml(`<a href="x">&'</a>`), "&lt;a href=&quot;x&quot;&gt;&amp;&#x27;&lt;/a&gt;");
  assert.equal(emailOffHtml("x"), "<!--email_off-->x<!--/email_off-->");
  const sample = curlRegisterMerchant("https://gw.kasgate.app");
  const html = guardedCodeHtml(sample);
  assert.ok(html.startsWith("<!--email_off-->") && html.endsWith("<!--/email_off-->"));
  assert.ok(!html.includes("<challenge"), "angle brackets in the sample are escaped");
  assert.equal(guardedCodeHtml("echo hi"), "echo hi");
  assert.equal(containsEmailAddress("owner@yourstore.com"), true);
  assert.equal(containsEmailAddress("@kasgate/mcp-server"), false);
});

test("footer support email keeps its email_off guard", () => {
  const chrome = readFileSync(join(root, "components", "site-chrome.tsx"), "utf8");
  assert.match(chrome, /<!--email_off--><a href="mailto:/);
  assert.match(chrome, /<\/a><!--\/email_off-->/);
});

// Register the public copy and edge caching regression tests.
import "./beta-edge-cache.test.mjs";
