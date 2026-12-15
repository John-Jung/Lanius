import { useEffect, useId, useRef, useState } from 'react';
import { useT } from '../i18n';
import { Dialog } from './Dialog';
import { Spinner } from './Spinner';
import { UndoableInput } from './UndoableText';

export type TemporaryProjectAction = 'save' | 'switch' | 'close';
export type TemporaryProjectDecision = 'saved' | 'discard' | 'cancel';

const labels = {
  save: { title: 'project.saveNamed', confirm: 'project.saveNamed' },
  switch: { title: 'project.saveBeforeSwitch', confirm: 'project.saveAndSwitch' },
  close: { title: 'project.saveBeforeClose', confirm: 'project.saveAndClose' },
} as const;

export function TemporaryProjectDialog({ action, onSave, onDecision }: {
  action: TemporaryProjectAction | null;
  onSave: (name: string) => Promise<void>;
  onDecision: (decision: TemporaryProjectDecision) => void;
}) {
  const t = useT();
  const formId = useId();
  const nameId = useId();
  const nameInput = useRef<HTMLInputElement | null>(null);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const saving = useRef(false);
  const current = labels[action ?? 'save'];
  const leaving = action === 'switch' || action === 'close';

  useEffect(() => {
    if (!action) return;
    const frame = window.requestAnimationFrame(() => nameInput.current?.focus());
    return () => window.cancelAnimationFrame(frame);
  }, [action]);

  const finish = (decision: TemporaryProjectDecision) => {
    if (saving.current) return;
    setName('');
    setError(null);
    onDecision(decision);
  };

  const save = async () => {
    if (saving.current || !name.trim()) return;
    saving.current = true;
    setBusy(true);
    setError(null);
    try {
      await onSave(name.trim());
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
      return;
    } finally {
      saving.current = false;
      setBusy(false);
    }
    finish('saved');
  };

  return (
    <Dialog
      open={action !== null}
      title={t(current.title)}
      onClose={() => finish('cancel')}
      className="temporary-project-dialog"
      footer={<>
        <button type="button" disabled={busy} onClick={() => finish('cancel')}>{t('common.cancel')}</button>
        <span className="spacer" />
        {leaving && <button type="button" className="danger" disabled={busy} onClick={() => finish('discard')}>
          {t(action === 'switch' ? 'project.switchWithoutSaving' : 'shutdown.discard')}
        </button>}
        <button type="submit" className="primary" form={formId} disabled={busy || !name.trim()} aria-busy={busy}>
          {busy && <Spinner label={t('project.savingTemporary')} />}
          {t(current.confirm)}
        </button>
      </>}
    >
      <p>{t(leaving ? 'project.discardTemporaryHelp' : 'project.saveTemporaryHelp')}</p>
      <form id={formId} className="text-prompt-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
        <label htmlFor={nameId}>{t('startup.name')}</label>
        <UndoableInput id={nameId} inputRef={nameInput} maxLength={80} value={name} onValueChange={setName} disabled={busy} />
      </form>
      {error && <p className="banner error" role="alert">{t('project.saveTemporaryFailed', { message: error })}</p>}
    </Dialog>
  );
}
