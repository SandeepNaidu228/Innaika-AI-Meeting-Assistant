/**
 * Tiny client-side cache + in-flight request dedupe for safe (read) GETs.
 *
 * Purpose (perf audit findings):
 * - The same resource was being re-fetched on every page visit (e.g. the
 *   meetings list is loaded by Dashboard AND Chat, integration status is
 *   loaded by Dashboard AND Settings, speakers/participants/summary/actions
 *   are re-fetched every time a meeting page mounts).
 * - Identical requests fired in parallel (e.g. Dashboard's 5s poll racing a
 *   user-initiated refresh) were not deduplicated.
 *
 * Design:
 * - `cachedGet(key, ttlMs, fetcher, force)` returns cached data when fresh,
 *   joins an identical in-flight request otherwise, and degrades to a plain
 *   fetch when `force` is set (used by polling/refresh paths that must not
 *   read stale data).
 * - Mutations call `invalidate(prefix)` so the next read revalidates.
 * No new dependency; data stays in memory only.
 */

interface Entry {
  t: number;
  data: unknown;
}

const store = new Map<string, Entry>();
const inflight = new Map<string, Promise<unknown>>();

export function cachedGet<T>(
  key: string,
  ttlMs: number,
  fetcher: () => Promise<T>,
  force = false,
): Promise<T> {
  if (!force) {
    const hit = store.get(key);
    if (hit && Date.now() - hit.t < ttlMs) {
      return Promise.resolve(hit.data as T);
    }
    const running = inflight.get(key);
    if (running) return running as Promise<T>;
  }
  const p = fetcher()
    .then((data) => {
      store.set(key, { t: Date.now(), data });
      inflight.delete(key);
      return data;
    })
    .catch((e) => {
      inflight.delete(key);
      throw e;
    });
  inflight.set(key, p);
  return p;
}

/** Drop cached entries whose key starts with any of the given prefixes. */
export function invalidate(...prefixes: string[]) {
  if (prefixes.length === 0) {
    store.clear();
    return;
  }
  for (const k of [...store.keys()]) {
    if (prefixes.some((p) => k.startsWith(p))) store.delete(k);
  }
}