/** Keep the native window open until workspace saves and engine cleanup finish. */

import { useCallback, useEffect, useEffectEvent, useRef, useState } from 'react';

import { useT } from '../i18n';
import { flushAutosaves } from '../tabs/autosave';
import { CLOSE_REQUESTED, desktopCloseCommand, waitForWorkspaceSave } from '../shutdown';
import { Spinner } from './Spinner';
import { flushAnalytics } from '../analytics';
import type { TemporaryProjectDecision } from './TemporaryProjectDialog';

export function DesktopClose({ confirmTemporary }: {
  confirmTemporary?: () => Promise<TemporaryProjectDecision>;
} = {}) {
  const t = useT();
  const [phase, setPhase] = useState<'saving' | 'stopping' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const busy = useRef(false);
  const dialog = useRef<HTMLDialogElement | null>(null);
  const opener = useRef<Element | null>(null);

  const close = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    setError(null);
    setPhase('saving');
    try {
      // Give the progress circle a paint before even a very quick save.
      await new Promise<void>((resolve) => window.setTimeout(resolve, 50));
      await waitForWorkspaceSave(
        Promise.all([flushAutosaves(), flushAnalytics()]),
        t('shutdown.saveTimeout'),
      );
      setPhase('stopping');
      await desktopCloseCommand('finish_close');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      busy.current = false;
    }
  }, [t]);

  // The way out when the save cannot succeed, e.g. the engine has died and
  // every request fails. Unsaved tab drafts are lost; the engine still stops.
  const discard = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    setError(null);
    setPhase('stopping');
    try {
      await desktopCloseCommand('finish_close');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      busy.current = false;
    }
  }, []);

  const cancel = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    try {
      await desktopCloseCommand('cancel_close');
      setPhase(null);
      setError(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      busy.current = false;
    }
  }, []);

  const request = useEffectEvent(async () => {
    if (busy.current || phase) return;
    if (!confirmTemporary) {
      await close();
      return;
    }
    busy.current = true;
    let decision: TemporaryProjectDecision;
    try {
      await desktopCloseCommand('hold_close');
      decision = await confirmTemporary();
    } catch (cause) {
      console.error('Could not confirm the temporary project close', cause);
      decision = 'cancel';
    } finally {
      busy.current = false;
    }
    if (decision === 'saved') await close();
    else if (decision === 'discard') await discard();
    else await cancel();
  });

  useEffect(() => {
    const requested = () => { void request(); };
    window.addEventListener(CLOSE_REQUESTED, requested);
    // Native close requests made before React mounted are delivered here.
    void desktopCloseCommand('close_ready').catch((cause: unknown) => {
      console.error('Could not register the desktop close handler', cause);
    });
    return () => window.removeEventListener(CLOSE_REQUESTED, requested);
  }, []);

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (phase && !element.open) {
      opener.current = document.activeElement;
      element.showModal();
    } else if (!phase && element.open) {
      element.close();
      if (opener.current instanceof HTMLElement) opener.current.focus();
    }
    const onCancel = (event: Event) => {
      event.preventDefault();
      if (error) void cancel();
    };
    element.addEventListener('cancel', onCancel);
    return () => element.removeEventListener('cancel', onCancel);
  }, [phase, error, cancel]);

  return (
    <dialog
      ref={dialog}
      className="dialog closing-dialog"
      aria-label={t(error ? 'shutdown.failed' : 'shutdown.closing')}
      aria-describedby="shutdown-message"
    >
      <div className="dialog-body">
        {!error && <Spinner label={t('shutdown.closing')} />}
        <h3>{t(error ? 'shutdown.failed' : 'shutdown.closing')}</h3>
        <p id="shutdown-message" className="muted">
          {t(error ? 'shutdown.keptOpen' : phase === 'stopping' ? 'shutdown.stopping' : 'shutdown.saving')}
        </p>
        {error && <p className="banner error" role="alert">{error}</p>}
      </div>
      {error && (
        <footer className="dialog-foot">
          <button type="button" onClick={() => void cancel()}>{t('common.cancel')}</button>
          <button type="button" className="danger" onClick={() => void discard()}>{t('shutdown.discard')}</button>
          <button type="button" onClick={() => void close()}>{t('shutdown.retry')}</button>
        </footer>
      )}
    </dialog>
  );
}
