/** Explicit opt-in for the desktop shell's anonymous PostHog events. */

import { useEffect, useState } from 'react';

import {
  getAnalyticsStatus,
  setAnalyticsEnabled,
  type AnalyticsStatus,
} from '../../api/client';
import { analyticsPreferenceChanged, ANALYTICS_CHANGED } from '../../analytics';
import { useSettingsToast } from '../../components/useSettingsToast';
import { useT } from '../../i18n';
import { LOCKDOWN_CHANGED } from '../../lockdownEvents';

export function AnalyticsSection() {
  const t = useT();
  const saved = useSettingsToast('analytics.section');
  const [status, setStatus] = useState<AnalyticsStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = () => getAnalyticsStatus().then(setStatus);

  useEffect(() => {
    void refresh().catch((cause: unknown) => setError(String(cause)));
    const changed = () => { void refresh().catch(() => undefined); };
    window.addEventListener(LOCKDOWN_CHANGED, changed);
    window.addEventListener(ANALYTICS_CHANGED, changed);
    return () => {
      window.removeEventListener(LOCKDOWN_CHANGED, changed);
      window.removeEventListener(ANALYTICS_CHANGED, changed);
    };
  }, []);

  const change = async (enabled: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const next = await setAnalyticsEnabled(enabled);
      setStatus(next);
      analyticsPreferenceChanged(next);
      saved();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      await refresh().catch(() => undefined);
    } finally {
      setBusy(false);
    }
  };

  return <section aria-busy={busy}>
    <h3>{t('analytics.section')}</h3>
    <p className="muted">{t('analytics.help')}</p>
    {error && <div className="banner error" role="alert">{error}</div>}
    {!status?.available && status !== null && (
      <p className="muted" role="status">{t('analytics.unavailable')}</p>
    )}
    {status?.enabled && status.suspended && (
      <p className="lockdown-active" role="status">{t('analytics.suspended')}</p>
    )}
    <div className="settings-row">
      <label>
        <input type="checkbox"
          checked={status?.enabled ?? false}
          disabled={busy || status === null || (!status.available && !status.enabled)}
          onChange={(event) => void change(event.target.checked)} />{' '}
        {t('analytics.enable')}
      </label>
    </div>
    <p className="muted">{t('analytics.identity')}</p>
    <h4>{t('analytics.sentTitle')}</h4>
    <ul className="muted">
      <li>{t('analytics.sentUsage')}</li>
      <li>{t('analytics.sentBuild')}</li>
      <li>{t('analytics.sentFeatures')}</li>
    </ul>
    <p className="muted">{t('analytics.never')}</p>
  </section>;
}
