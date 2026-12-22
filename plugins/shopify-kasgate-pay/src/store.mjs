/**
 * Correlation store: maps Shopify payment sessions to single-use KasGate payment links.
 *
 * Only order/session correlation is stored (no customer PII, no keys):
 *   { payment_session_id, gid, shop, slug, link_id, expected_amount_cents, expected_amount_usd, currency,
 *     network, test, status, kasgate_session_id, created_at, updated_at }
 *
 * Interface: getSession, getBySlug, putSession, listByShop, deleteShop, hasEvent, recordEvent.
 */

import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

const MAX_EVENTS = 20000;

class BaseStore {
  constructor() {
    this.sessions = new Map();
    this.slugIndex = new Map();
    this.events = new Map();
    this.locks = new Map();
  }

  async load() {}
  async persist() {}

  async getSession(id) {
    const s = this.sessions.get(id);
    return s ? structuredClone(s) : null;
  }

  async getBySlug(slug) {
    const id = this.slugIndex.get(slug);
    return id ? this.getSession(id) : null;
  }

  async putSession(session) {
    const copy = structuredClone(session);
    this.sessions.set(copy.payment_session_id, copy);
    this.slugIndex.set(copy.slug, copy.payment_session_id);
    await this.persist();
  }

  async listByShop(shop) {
    return [...this.sessions.values()].filter((s) => s.shop === shop).map((s) => structuredClone(s));
  }

  async deleteShop(shop) {
    let removed = 0;
    for (const [id, s] of [...this.sessions.entries()]) {
      if (s.shop === shop) {
        this.sessions.delete(id);
        this.slugIndex.delete(s.slug);
        removed += 1;
      }
    }
    if (removed) await this.persist();
    return removed;
  }

  async hasEvent(eventId) {
    return this.events.has(eventId);
  }

  async recordEvent(eventId) {
    this.events.set(eventId, Date.now());
    while (this.events.size > MAX_EVENTS) {
      this.events.delete(this.events.keys().next().value);
    }
    await this.persist();
  }

  /** Serialise work per key (payment session id) inside this process. */
  async withLock(key, fn) {
    const previous = this.locks.get(key) || Promise.resolve();
    let release;
    const current = new Promise((resolve) => {
      release = resolve;
    });
    const chained = previous.then(() => current);
    this.locks.set(key, chained);
    await previous;
    try {
      return await fn();
    } finally {
      release();
      if (this.locks.get(key) === chained) this.locks.delete(key);
    }
  }
}

export class MemoryStore extends BaseStore {}

export class FileStore extends BaseStore {
  constructor(path) {
    super();
    this.path = path;
    this.writeChain = Promise.resolve();
  }

  async load() {
    let text;
    try {
      text = await readFile(this.path, "utf8");
    } catch (err) {
      if (err && err.code === "ENOENT") return;
      throw err;
    }
    const data = JSON.parse(text);
    for (const s of Array.isArray(data.sessions) ? data.sessions : []) {
      this.sessions.set(s.payment_session_id, s);
      this.slugIndex.set(s.slug, s.payment_session_id);
    }
    for (const id of Array.isArray(data.events) ? data.events : []) this.events.set(id, 0);
  }

  persist() {
    const snapshot = JSON.stringify({ sessions: [...this.sessions.values()], events: [...this.events.keys()] });
    this.writeChain = this.writeChain.then(async () => {
      await mkdir(dirname(this.path), { recursive: true });
      const tmp = `${this.path}.${process.pid}.tmp`;
      await writeFile(tmp, snapshot, { mode: 0o600 });
      await rename(tmp, this.path);
    });
    return this.writeChain;
  }
}

export async function createStore(filePath) {
  const store = filePath ? new FileStore(filePath) : new MemoryStore();
  await store.load();
  return store;
}
