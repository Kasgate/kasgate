/** Entry point: load config, open the store and start the HTTP server. */

import { loadConfig } from "./config.mjs";
import { createStore } from "./store.mjs";
import { KasgateClient } from "./kasgate-client.mjs";
import { ShopifyClient } from "./shopify-client.mjs";
import { createBridgeServer } from "./server.mjs";

const log = (msg) => console.log(`${new Date().toISOString()} ${msg}`);

const config = loadConfig(process.env);
if (config.missing.length) log(`warning: missing configuration: ${config.missing.join(", ")} (affected routes answer 503)`);

const store = await createStore(config.storeFile, {
  maxSessions: config.maxSessions,
  ttlMs: config.sessionTtlHours * 3600 * 1000,
});
const pruneTimer = setInterval(() => {
  store.prune().catch(() => {});
}, 3600 * 1000);
pruneTimer.unref();
const kasgate = new KasgateClient({
  gatewayUrl: config.gatewayUrl,
  apiKey: config.kasgateApiKey,
  timeoutMs: config.httpTimeoutMs,
  allowLoopback: config.allowLoopbackUpstreams,
});
const shopify = new ShopifyClient({
  tokens: config.shopifyTokens,
  apiVersion: config.shopifyApiVersion,
  timeoutMs: config.httpTimeoutMs,
  allowLoopback: config.allowLoopbackUpstreams,
});

const server = createBridgeServer({ config, store, kasgate, shopify, log });
server.requestTimeout = 30000;
server.headersTimeout = 15000;
server.listen(config.port, config.host, () => log(`shopify-kasgate-pay listening on ${config.host}:${config.port} (${config.network})`));

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
