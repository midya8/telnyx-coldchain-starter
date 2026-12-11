// A small in-process stand-in for the Telnyx actor runtime and KV, so the whole
// function + actor path runs under vitest without Docker. It keeps the two properties
// the code relies on: calls to one actor name are serialized, and every value crossing
// the stub boundary or going into storage is copied (structuredClone), like a real RPC.

import type { KvNamespace } from "@telnyx/edge-runtime";

/**
 * The real actor codec refuses any object reachable twice in one value, even when the
 * graph has no cycle ("cannot encode circular reference at .window[2]"). structuredClone
 * accepts that, so this check makes the fake as strict as production.
 */
export function assertCodecSafe(value: unknown, path = ""): void {
  const seen = new Set<object>();
  const walk = (v: unknown, p: string) => {
    if (v === null || typeof v !== "object") {
      if (typeof v === "function") throw new Error(`CodecError: cannot encode function at ${p}`);
      return;
    }
    if (seen.has(v)) throw new Error(`CodecError: cannot encode circular reference at ${p}`);
    seen.add(v);
    if (Array.isArray(v)) v.forEach((x, i) => walk(x, `${p}[${i}]`));
    else if (v instanceof Map) for (const [k, x] of v) walk(x, `${p}.${String(k)}`);
    else for (const [k, x] of Object.entries(v)) walk(x, `${p}.${k}`);
  };
  walk(value, path);
}

const codecCopy = <T>(v: T): T => {
  assertCodecSafe(v);
  return structuredClone(v);
};

class FakeStorage {
  data = new Map<string, unknown>();
  alarm: number | null = null;
  async get<T>(key: string): Promise<T | undefined> {
    return this.data.has(key) ? (structuredClone(this.data.get(key)) as T) : undefined;
  }
  async put<T>(key: string, value: T): Promise<void> {
    this.data.set(key, codecCopy(value));
  }
  async delete(key: string): Promise<boolean> {
    return this.data.delete(key);
  }
  async deleteAll(): Promise<void> {
    this.data.clear();
  }
  async list<T>(): Promise<Map<string, T>> {
    return new Map([...this.data.entries()].map(([k, v]) => [k, structuredClone(v) as T]));
  }
  async setAlarm(when: number): Promise<void> {
    this.alarm = when;
  }
  async getAlarm(): Promise<number | null> {
    return this.alarm;
  }
  async deleteAlarm(): Promise<void> {
    this.alarm = null;
  }
}

type ActorClass = new (ctx: any, env: any) => any;

export class FakeActorNamespace {
  instances = new Map<string, { actor: any; storage: FakeStorage; queue: Promise<unknown> }>();
  calls: { name: string; method: string }[] = [];
  constructor(
    private readonly cls: ActorClass,
    private readonly env: Record<string, unknown> = {},
  ) {}

  private entry(name: string) {
    let e = this.instances.get(name);
    if (!e) {
      const storage = new FakeStorage();
      const ctx = {
        id: name,
        storage,
        setAlarm: (w: number) => storage.setAlarm(w),
        blockConcurrencyWhile: <T>(fn: () => Promise<T>) => fn(),
        count: () => 0,
        broadcast: () => 0,
        sockets: () => [],
      };
      e = { actor: new this.cls(ctx, this.env), storage, queue: Promise.resolve() };
      this.instances.set(name, e);
    }
    return e;
  }

  /** Simulate eviction: drop the in-memory instance, keep its storage. */
  evict(name: string): void {
    const e = this.instances.get(name);
    if (!e) return;
    const storage = e.storage;
    this.instances.delete(name);
    const fresh = this.entry(name);
    fresh.storage.data = storage.data;
    fresh.storage.alarm = storage.alarm;
  }

  async fireAlarm(name: string): Promise<void> {
    const e = this.entry(name);
    await e.actor.alarm({ retryCount: 0, isRetry: false });
  }

  idFromName(name: string): any {
    return new Proxy(
      { id: name },
      {
        get: (target, prop) => {
          if (prop === "id") return target.id;
          if (typeof prop !== "string" || prop === "then") return undefined;
          return (...args: unknown[]) => {
            this.calls.push({ name, method: prop });
            const e = this.entry(name);
            const run = e.queue.then(async () => {
              const fn = e.actor[prop];
              if (typeof fn !== "function" || prop.startsWith("_")) throw new Error(`ActorUnknownMethodError: ${prop}`);
              const result = await fn.apply(e.actor, codecCopy(args));
              return result === undefined ? undefined : codecCopy(result);
            });
            e.queue = run.catch(() => undefined);
            return run;
          };
        },
      },
    );
  }
}

export class FakeKv implements KvNamespace {
  data = new Map<string, string>();
  async get(key: string, options?: { type?: "text" | "json" }): Promise<any> {
    const v = this.data.get(key);
    if (v === undefined) return null;
    return options?.type === "json" ? (v === "" ? null : JSON.parse(v)) : v;
  }
  async put(key: string, value: string): Promise<void> {
    this.data.set(key, value);
  }
  async delete(key: string): Promise<void> {
    this.data.delete(key);
  }
  async list(options?: { prefix?: string; limit?: number; cursor?: string }) {
    const keys = [...this.data.keys()]
      .filter((k) => !options?.prefix || k.startsWith(options.prefix))
      .sort()
      .map((name) => ({ name }));
    return { keys, list_complete: true };
  }
}
