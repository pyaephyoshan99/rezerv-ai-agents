import { useCallback, useEffect, useState } from "react";

export interface Polled<T> {
  data: T | null;
  /** The last refresh's error. Older ``data`` is kept and still shown, marked as stale. */
  error: string | null;
  /** When ``data`` was last loaded successfully. */
  updatedAt: Date | null;
  reload: () => Promise<void>;
}

/** Load data now and again every ``intervalMs``; ``reload`` refreshes on demand (after an action). */
export function usePolling<T>(load: () => Promise<T>, intervalMs = 10_000): Polled<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);

  const reload = useCallback(async () => {
    try {
      setData(await load());
      setError(null);
      setUpdatedAt(new Date());
    } catch (e) {
      setError((e as Error).message);
    }
  }, [load]);

  useEffect(() => {
    void reload();
    const timer = setInterval(() => void reload(), intervalMs);
    return () => clearInterval(timer);
  }, [reload, intervalMs]);

  return { data, error, updatedAt, reload };
}

/** The current time, updated every ``intervalMs`` (for "updated 12s ago"). */
export function useNow(intervalMs = 5_000): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}
