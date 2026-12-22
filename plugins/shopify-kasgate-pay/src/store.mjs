/**
 * Correlation store: maps Shopify payment sessions to single-use KasGate payment links.
 *
 * Only order/session correlation is stored (no customer PII, no keys):
 *   { payment_session_id, gid, shop, slug, link_id, expected_amount_cents, expected_amount_usd, currency,
 *     network, settlement_asset, test, status, kasgate_session_id, created_at, updated_at }
 *
 * Interface: getSession, getBySlug, putSession, updateSession, insertSession, deleteSession, listByShop,
 * deleteShop, hasEvent, recordEvent, prune, reserveSlot, isStale, withLock.
 *
 * Bounds: at most maxSessions records; records not updated for ttlMs are pruned (started/pending first,
 * then the oldest closed records), so storage cannot grow without limit and stale ids are not squatted.
 */

import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

const MAX_EVENTS = 20000;
const OPEN_STATUSES = new Set(["started", "pending"]);
const CLOSED_STATUSES = new Set(["resolved", "rejected", "held", "resolve_failed"]);
const MAX_CLOSED_TOMBSTONES = 50000;

class BaseStore {
  constructor({ maxSessions = 10000, ttlMs = 24 * 3600 * 1000 } = {}) {
    this.sessions = new Map();
    this.slugIndex = new Map();
    this.events = new Map();
    this.locks = new Map();
    this.tombstones = new Map(); // shop -> redaction time (ms)
    this.closedSessions = new Map(); // payment_session_id -> { shop, closedAt } for evicted closed records
    this.maxClosedTombstones = MAX_CLOSED_TOMBSTONES;
    this.maxSessions = maxSessions;
    this.ttlMs = ttlMs;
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

  _set(session) {
    const copy = structuredClone(session);
    const previous = this.sessions.get(copy.payment_session_id);
    if (previous && previous.slug !== copy.slug) this.slugIndex.delete(previous.slug);
    this.sessions.set(copy.payment_session_id, copy);
    this.slugIndex.set(copy.slug, copy.payment_session_id);
  }

  /** Unconditional write (kept for the store interface; prefer insertSession / updateSession). */
  async putSession(session) {
    this._set(session);
    await this.persist();
  }

  /**
   * Insert a newly created correlation. Refused (returns false) when the shop was redacted after the
   * start request began, so a start racing shop/redact cannot store data for a redacted shop.
   */
  async insertSession(session, begunAt = Date.now()) {
    const redactedAt = this.tombstones.get(session.shop);
    if (redactedAt !== undefined && begunAt <= redactedAt) return false;
    this._set(session);
    await this.persist();
    return true;
  }

  /** Update an existing correlation only. Returns false (and writes nothing) if it was deleted meanwhile. */
  async updateSession(session) {
    if (!this.sessions.has(session.payment_session_id)) return false;
    this._set(session);
    await this.persist();
    return true;
  }

  _rememberClosed(session, now = Date.now()) {
    if (!CLOSED_STATUSES.has(session.status)) return;
    this.closedSessions.delete(session.payment_session_id);
    this.closedSessions.set(session.payment_session_id, { shop: session.shop, closedAt: now });
    while (this.closedSessions.size > this.maxClosedTombstones) {
      this.closedSessions.delete(this.closedSessions.keys().next().value);
    }
  }

  /** True when this payment session id belonged to a closed record that was pruned or evicted. */
  async isClosedSession(id) {
    return this.closedSessions.has(id);
  }

  /** Delete a record that is being pruned or evicted, leaving a tombstone if it was closed. */
  async _evict(id, now = Date.now()) {
    const s = this.sessions.get(id);
    if (!s) return false;
    this._rememberClosed(s, now);
    return this.deleteSession(id);
  }

  async deleteSession(id) {
    const s = this.sessions.get(id);
    if (!s) return false;
    this.sessions.delete(id);
    if (this.slugIndex.get(s.slug) === id) this.slugIndex.delete(s.slug);
    await this.persist();
    return true;
  }

  async listByShop(shop) {
    return [...this.sessions.values()].filter((s) => s.shop === shop).map((s) => structuredClone(s));
  }

  /**
   * shop/redact: delete every correlation of the shop and leave a tombstone. Each deletion runs under the
   * session's own lock, and webhook saves use updateSession, so an in-flight webhook cannot resurrect it.
   */
  async deleteShop(shop, now = Date.now()) {
    this.tombstones.set(shop, now);
    let removed = 0;
    for (const s of [...this.sessions.values()]) {
      if (s.shop !== shop) continue;
      await this.withLock(`session:${s.payment_session_id}`, async () => {
        const current = this.sessions.get(s.payment_session_id);
        if (current && current.shop === shop && (await this.deleteSession(s.payment_session_id))) removed += 1;
      });
    }
    for (const [id, t] of [...this.closedSessions.entries()]) {
      if (t.shop === shop) this.closedSessions.delete(id);
    }
    await this.persist();
    return removed;
  }

  _age(session, now) {
    const t = Date.parse(session.updated_at || session.created_at || "");
    return Number.isFinite(t) ? now - t : Infinity;
  }

  /**
   * Retention per status. "started" (buyer never paid) uses the TTL. "pending" stays for the longest Shopify pending
   * window (72 h) and "resolve_failed" (paid, needs operator action) is kept for 30 days; closed records use the TTL.
   */
  _retention(session) {
    if (session.status === "pending") return Math.max(this.ttlMs, 72 * 3600 * 1000);
    if (session.status === "resolve_failed" || session.status === "held") return Math.max(this.ttlMs, 30 * 24 * 3600 * 1000);
    return this.ttlMs;
  }

  async isStale(session, now = Date.now()) {
    return this._age(session, now) > this._retention(session);
  }

  /** Drop records older than their retention. Returns the number removed. */
  async prune(now = Date.now()) {
    let removed = 0;
    for (const s of [...this.sessions.values()]) {
      if (this._age(s, now) > this._retention(s)) {
        await this._evict(s.payment_session_id, now);
        removed += 1;
      }
    }
    for (const [shop, at] of [...this.tombstones.entries()]) {
      if (now - at > this.ttlMs) this.tombstones.delete(shop);
    }
    return removed;
  }

  /**
   * Make room for one new record: prune stale records, then evict the oldest closed records if still full.
   * Returns false when the store is full of open (started/pending) records.
   */
  async reserveSlot(now = Date.now()) {
    if (this.sessions.size < this.maxSessions) return true;
    await this.prune(now);
    if (this.sessions.size < this.maxSessions) return true;
    // Evict finished records (resolved/rejected) before records that still need merchant review
    // (held / resolve_failed); oldest first within each group.
    const rank = (s) => (s.status === "held" || s.status === "resolve_failed" ? 1 : 0);
    const closed = [...this.sessions.values()]
      .filter((s) => CLOSED_STATUSES.has(s.status))
      .sort((a, b) => rank(a) - rank(b) || this._age(b, now) - this._age(a, now));
    for (const s of closed) {
      if (this.sessions.size < this.maxSessions) break;
      await this._evict(s.payment_session_id, now);
    }
    return this.sessions.size < this.maxSessions;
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
  constructor(path, options = {}) {
    super(options);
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
    if (data.closedSessions && typeof data.closedSessions === "object") {
      for (const [id, t] of Object.entries(data.closedSessions)) {
        if (t && typeof t === "object") this.closedSessions.set(id, { shop: t.shop, closedAt: t.closedAt });
      }
    }
    if (data.tombstones && typeof data.tombstones === "object") {
      for (const [shop, at] of Object.entries(data.tombstones)) if (Number.isFinite(at)) this.tombstones.set(shop, at);
    }
  }

  persist() {
    const snapshot = JSON.stringify({
      sessions: [...this.sessions.values()],
      events: [...this.events.keys()],
      tombstones: Object.fromEntries(this.tombstones),
      closedSessions: Object.fromEntries(this.closedSessions),
    });
    this.writeChain = this.writeChain.then(async () => {
      await mkdir(dirname(this.path), { recursive: true });
      const tmp = `${this.path}.${process.pid}.tmp`;
      await writeFile(tmp, snapshot, { mode: 0o600 });
      await rename(tmp, this.path);
    });
    return this.writeChain;
  }
}

export async function createStore(filePath, options = {}) {
  const store = filePath ? new FileStore(filePath, options) : new MemoryStore(options);
  await store.load();
  return store;
}
