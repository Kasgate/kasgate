import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

test("dashboard order details stay pinned to the visible width of the scrolling orders table", () => {
  const source = fs.readFileSync(new URL("../components/pay-ops-panel.tsx", import.meta.url), "utf8");
  assert.ok(source.includes('className="card [container-type:inline-size] min-w-0 overflow-x-auto"'));
  assert.match(source, /data-testid="order-details"/);
  assert.match(source, /sticky left-3 w-\[calc\(100cqw-1\.5rem\)\] min-w-0 max-w-full/);
  const details = source.indexOf('data-testid="order-details"');
  const refunds = source.indexOf("<RefundList refunds=");
  const close = source.indexOf("</div>", refunds);
  assert.ok(details > 0 && refunds > details && close > refunds, "refund list sits inside the pinned details wrapper");
});
