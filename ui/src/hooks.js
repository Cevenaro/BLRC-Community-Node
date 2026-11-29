import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errMsg } from './api';

/** GET a path, with reload() and optional polling. */
export function useApi(path, { interval, enabled = true } = {}) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);
  const alive = useRef(true);

  const reload = useCallback(async () => {
    if (!path || !enabled) return;
    try {
      const d = await api.get(path);
      if (alive.current) { setData(d); setError(null); }
    } catch (e) {
      if (alive.current) setError(errMsg(e));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [path, enabled]);

  useEffect(() => {
    alive.current = true;
    reload();
    let t;
    if (interval) t = setInterval(reload, interval);
    return () => { alive.current = false; clearInterval(t); };
  }, [reload, interval]);

  return { data, error, loading, reload, setData };
}
