import { useEffect, useState } from 'react';
import { UndoableInput } from './components/UndoableText';
import { useT } from './i18n';
import { getStartupNetwork, setStartupNetwork, type StartupNetworkSettings, type StartupNetworkState } from './projects';

export function StartupNetworkControls({ busy, setBusy }: {
  busy: boolean;
  setBusy: (busy: boolean) => void;
}) {
  const t = useT();
  const [network, setNetwork] = useState<StartupNetworkState | null>(null);
  const [draft, setDraft] = useState<{ host: string; port: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void getStartupNetwork().then(
      (next) => { if (!cancelled) setNetwork(next); },
      (reason: unknown) => { if (!cancelled) setError(reason instanceof Error ? reason.message : String(reason)); },
    );
    return () => { cancelled = true; };
  }, []);

  if (!network) {
    return error ? <p className="banner error">{error}</p> : null;
  }

  const proxy = network.proxy ?? network.default_proxy;
  const host = draft?.host ?? proxy.host;
  const port = draft?.port ?? String(proxy.port);
  const alreadyApplied = network.proxy !== null && host.trim() === proxy.host && port === String(proxy.port);

  const save = async (change: Partial<StartupNetworkSettings>) => {
    setBusy(true);
    setError(null);
    try {
      setNetwork(await setStartupNetwork({ proxy: network.proxy, disable_mcp: network.disable_mcp, ...change }));
      if ('proxy' in change) setDraft(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  };

  const applyProxy = () => {
    const number = Number(port);
    if (!Number.isInteger(number) || number < 1 || number > 65535) {
      setError(t('mcp.portInvalid'));
      return;
    }
    void save({ proxy: { host: host.trim(), port: number } });
  };

  return (
    <div className="project-picker-startup-network">
      <p className="muted">{t('startup.proxyHelp')}</p>
      <div className="project-picker-port">
        <label htmlFor="startup-proxy-host">{t('startup.proxyHost')}</label>
        <UndoableInput
          className="project-picker-proxy-host"
          id="startup-proxy-host"
          value={host}
          spellCheck={false}
          autoCapitalize="none"
          disabled={busy}
          onValueChange={(host) => setDraft({ host, port })}
        />
        <label htmlFor="startup-proxy-port">{t('startup.proxyPort')}</label>
        <UndoableInput
          id="startup-proxy-port"
          type="number"
          min="1"
          max="65535"
          value={port}
          disabled={busy}
          onValueChange={(port) => setDraft({ host, port })}
        />
        <button type="button" disabled={busy || alreadyApplied || !host.trim()} onClick={applyProxy}>
          {t('startup.proxyApply')}
        </button>
        {network.proxy && (
          <button type="button" disabled={busy} onClick={() => void save({ proxy: null })}>
            {t('startup.proxyReset')}
          </button>
        )}
      </div>
      <label className="project-picker-lockdown">
        <input
          type="checkbox"
          checked={network.disable_mcp || network.mcp_forced_off}
          disabled={busy || network.mcp_forced_off}
          onChange={(event) => void save({ disable_mcp: event.target.checked })}
        />{' '}
        {t('startup.disableMcp')}
      </label>
      {network.mcp_forced_off && <p className="muted">{t('startup.mcpForcedOff')}</p>}
      {error && <p className="banner error" role="alert">{error}</p>}
    </div>
  );
}
