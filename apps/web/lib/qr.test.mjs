import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import { encodeQr, qrSvgPath } from "./qr.ts";

const URI = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5?amount=12.5&message=KasGate%20refund%20rf_0001";
const digest = (m) => createHash("sha256").update(m.modules.map((r) => r.map((c) => (c ? 1 : 0)).join("")).join("\n")).digest("hex");

function finderOk(m, x0, y0) {
  for (let dy = 0; dy < 7; dy++) {
    for (let dx = 0; dx < 7; dx++) {
      const ring = Math.max(Math.abs(dx - 3), Math.abs(dy - 3));
      if (m.modules[y0 + dy][x0 + dx] !== (ring !== 2)) return false;
    }
  }
  return true;
}

test("QR encoder: level M byte mode, minimal version, finder patterns and a stable matrix", () => {
  const m = encodeQr(URI);
  assert.equal(m.version, 7);
  assert.equal(m.size, 45);
  assert.ok(finderOk(m, 0, 0) && finderOk(m, m.size - 7, 0) && finderOk(m, 0, m.size - 7));
  for (let i = 8; i < m.size - 8; i++) assert.equal(m.modules[6][i], i % 2 === 0, "timing " + i);
  assert.equal(m.modules[m.size - 8][8], true, "dark module");
  // Golden matrix (decoded back to URI with OpenCV's QRCodeDetector when this was written).
  assert.equal(digest(m), "934f4d7bbbe6771d94096920565f9d5eb1c370c8f2657659f69c091bc1feeb36");
  assert.equal(encodeQr("hello").version, 1);
  assert.equal(encodeQr("x".repeat(300)).version, 13);
  assert.throws(() => encodeQr("x".repeat(3000)));
  const path = qrSvgPath(encodeQr("hello"), 4);
  assert.match(path, /^(M\d+ \d+h1v1h-1z)+$/);
  assert.ok(path.startsWith("M4 4h1v1h-1z"));
});
