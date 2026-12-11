// JSON store over Telnyx KV, with a per-container read cache and an in-memory
// fallback for `telnyx-edge dev`, where [storage.kv] bindings are not emulated.
//
// KV holds: devices/<id> (registry), config/alerts and config/flags (changed without a
// redeploy), cache/sim/<sim_card_id> (Wireless API cache, TTL), dev/sim/<id> (mock SIMs).

import type { KvNamespace } from "@telnyx/edge-runtime";

export interface JsonStore {
  readonly kind: "telnyx-kv" | "memory";
  get<T>(key: string): Promise<T | null>;
  put(key: string, value: unknown, ttlSeconds?: number): Promise<void>;
  delete(key: string): Promise<void>;
  list(prefix: string, limit?: number): Promise<string[]>;
}

/** KV key rules: a-z A-Z 0-9 - _ / = . and at most 256 characters. */
export function assertKey(key: string): string {
  if (key.length > 256 || !/^[A-Za-z0-9\-_/=.]+$/.test(key)) throw new Error(`invalid KV key: ${key}`);
  return key;
}

export class TelnyxKvStore implements JsonStore {
  readonly kind = "telnyx-kv" as const;
  constructor(private readonly kv: KvNamespace) {}

  async get<T>(key: string): Promise<T | null> {
    return this.kv.get<T>(assertKey(key), { type: "json" });
  }
  async put(key: string, value: unknown, ttlSeconds?: number): Promise<void> {
    await this.kv.put(assertKey(key), JSON.stringify(value), ttlSeconds ? { expirationTtl: ttlSeconds } : undefined);
  }
  async delete(key: string): Promise<void> {
    await this.kv.delete(assertKey(key));
  }
  async list(prefix: string, limit = 1000): Promise<string[]> {
    const out: string[] = [];
    let cursor: string | undefined;
    do {
      const page = await this.kv.list({ prefix, cursor, limit: Math.min(1000, limit - out.length) });
      out.push(...page.keys.map((k) => k.name));
      cursor = page.list_complete ? undefined : page.cursor;
    } while (cursor && out.length < limit);
    return out;
  }
}

export class MemoryStore implements JsonStore {
  readonly kind = "memory" as const;
  private data = new Map<string, { v: string; exp?: number }>();

  async get<T>(key: string): Promise<T | null> {
    const e = this.data.get(assertKey(key));
    if (!e) return null;
    if (e.exp && e.exp < Date.now()) {
      this.data.delete(key);
      return null;
    }
    return JSON.parse(e.v) as T;
  }
  async put(key: string, value: unknown, ttlSeconds?: number): Promise<void> {
    this.data.set(assertKey(key), { v: JSON.stringify(value), exp: ttlSeconds ? Date.now() + ttlSeconds * 1000 : undefined });
  }
  async delete(key: string): Promise<void> {
    this.data.delete(assertKey(key));
  }
  async list(prefix: string, limit = 1000): Promise<string[]> {
    return [...this.data.keys()].filter((k) => k.startsWith(prefix)).sort().slice(0, limit);
  }
}

/**
 * Read-through cache in front of a store, per function container. Registry and config
 * are read on every ingest; caching them for a few seconds removes a KV round trip from
 * the hot path. Cost: a revoked key or a new threshold takes up to ttlMs to apply.
 */
export class CachedStore implements JsonStore {
  private cache = new Map<string, { v: unknown; exp: number }>();
  constructor(
    private readonly inner: JsonStore,
    private readonly ttlMs: number,
    private readonly maxEntries = 5000,
  ) {}
  get kind() {
    return this.inner.kind;
  }
  async get<T>(key: string): Promise<T | null> {
    const hit = this.cache.get(key);
    if (hit && hit.exp > Date.now()) return hit.v as T | null;
    const v = await this.inner.get<T>(key);
    if (this.cache.size >= this.maxEntries) this.cache.clear();
    this.cache.set(key, { v, exp: Date.now() + this.ttlMs });
    return v;
  }
  async put(key: string, value: unknown, ttlSeconds?: number): Promise<void> {
    await this.inner.put(key, value, ttlSeconds);
    this.cache.set(key, { v: value, exp: Date.now() + Math.min(this.ttlMs, (ttlSeconds ?? Infinity) * 1000) });
  }
  async delete(key: string): Promise<void> {
    await this.inner.delete(key);
    this.cache.delete(key);
  }
  async list(prefix: string, limit?: number): Promise<string[]> {
    return this.inner.list(prefix, limit);
  }
  /** Bypass the cache (admin reads, writes that must see the latest value). */
  async fresh<T>(key: string): Promise<T | null> {
    const v = await this.inner.get<T>(key);
    this.cache.set(key, { v, exp: Date.now() + this.ttlMs });
    return v;
  }
}
