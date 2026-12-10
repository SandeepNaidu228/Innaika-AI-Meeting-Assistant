import { useCallback, useRef, useState } from 'react';

/**
 * Reusable pending-state primitive for asynchronous actions.
 *
 * ``usePendingAction`` wraps a single async action:
 * - exposes a ``pending`` flag for the button/UI state
 * - ignores re-entrant calls while the action is in flight, so a rapid
 *   double-click (or Enter-spam) can never fire the request twice
 * - always resets the state on success AND on failure, so a button can
 *   never get stuck in its loading state
 *
 * The guard uses a ref (not state), so it is effective even between the
 * click and the next React render — unlike a ``disabled={loading}``
 * attribute alone.
 */
export function usePendingAction() {
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);

  const run = useCallback(
    async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
      if (inFlight.current) return undefined; // duplicate-click guard
      inFlight.current = true;
      setPending(true);
      try {
        return await fn();
      } finally {
        inFlight.current = false;
        setPending(false);
      }
    },
    [],
  );

  return { pending, run };
}

/**
 * Per-key variant for list/table actions (delete row X, save speaker Y…).
 * Each key has its own independent pending state, so one pending row never
 * blocks unrelated rows — but the same key can never run twice at once.
 */
export function usePendingMap() {
  const [pendingKeys, setPendingKeys] = useState<Record<string, boolean>>({});
  const inFlight = useRef<Set<string>>(new Set());

  const run = useCallback(
    async <T,>(key: string, fn: () => Promise<T>): Promise<T | undefined> => {
      if (inFlight.current.has(key)) return undefined; // duplicate guard
      inFlight.current.add(key);
      setPendingKeys((prev) => ({ ...prev, [key]: true }));
      try {
        return await fn();
      } finally {
        inFlight.current.delete(key);
        setPendingKeys((prev) => {
          if (!prev[key]) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    },
    [],
  );

  const isPending = useCallback(
    (key: string) => !!pendingKeys[key],
    [pendingKeys],
  );
  const anyPending = Object.keys(pendingKeys).length > 0;

  return { run, isPending, anyPending };
}