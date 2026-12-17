import { useEffect, useState } from 'react';

export const RESPONSES_REMOVED = 'lanius:responses-removed';

export function useResponseCleanupRevision(): number {
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const refresh = () => setRevision((previous) => previous + 1);
    window.addEventListener(RESPONSES_REMOVED, refresh);
    return () => window.removeEventListener(RESPONSES_REMOVED, refresh);
  }, []);
  return revision;
}
