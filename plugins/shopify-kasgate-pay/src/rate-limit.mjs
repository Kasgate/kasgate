/**
 * In-memory sliding-window rate limiter (log of hit timestamps per key, bounded key table).
 */

export class SlidingWindowLimiter {
  constructor({ limit, windowMs, maxKeys = 50000 }) {
    this.limit = limit;
    this.windowMs = windowMs;
    this.maxKeys = maxKeys;
    this.hits = new Map();
  }

  _recent(key, now) {
    const list = this.hits.get(key) || [];
    const cutoff = now - this.windowMs;
    let i = 0;
    while (i < list.length && list[i] <= cutoff) i += 1;
    return i ? list.slice(i) : list;
  }

  /** Check without recording. Returns { allowed, retryAfter } (retryAfter in seconds). */
  check(key, now = Date.now()) {
    const recent = this._recent(key, now);
    if (recent.length >= this.limit) {
      const retryAfter = Math.max(1, Math.ceil((recent[0] + this.windowMs - now) / 1000));
      return { allowed: false, retryAfter };
    }
    return { allowed: true, retryAfter: 0 };
  }

  hit(key, now = Date.now()) {
    const recent = this._recent(key, now);
    recent.push(now);
    this.hits.delete(key);
    this.hits.set(key, recent);
    if (this.hits.size > this.maxKeys) {
      // Drop the least recently used key.
      this.hits.delete(this.hits.keys().next().value);
    }
  }
}

/** Combined per-key + global limiter: a request is allowed only if both windows have room. */
export class StartRateLimiter {
  constructor({ perIp, global, windowSeconds }) {
    const windowMs = windowSeconds * 1000;
    this.perIp = new SlidingWindowLimiter({ limit: perIp, windowMs });
    this.global = new SlidingWindowLimiter({ limit: global, windowMs, maxKeys: 1 });
  }

  take(ip, now = Date.now()) {
    const a = this.perIp.check(ip, now);
    const b = this.global.check("global", now);
    if (!a.allowed || !b.allowed) return { allowed: false, retryAfter: Math.max(a.retryAfter, b.retryAfter) };
    this.perIp.hit(ip, now);
    this.global.hit("global", now);
    return { allowed: true, retryAfter: 0 };
  }
}
