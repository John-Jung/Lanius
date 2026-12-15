import { useEffect, useRef, useState } from 'react';

import { useT } from '../i18n';
import { Split } from '../components/Split';
import { UndoableTextarea } from '../components/UndoableText';
import { compareTexts, MAX_COMPARE_CHARS, type CompareMode, type CompareResult } from './diffModel';

export function DiffTab() {
  const t = useT();
  const [left, setLeft] = useState('');
  const [right, setRight] = useState('');
  const [mode, setMode] = useState<CompareMode>('word');
  const [result, setResult] = useState<CompareResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The comparison runs in a worker, never in the engine: a big or very
  // different pair used to hold the engine's event loop, and with it the
  // proxy, for minutes. A new comparison replaces the one still running.
  const task = useRef<{ cancel: () => void } | null>(null);
  // Only the latest comparison may report; a stopped one never does.
  const generation = useRef(0);
  const stop = () => {
    generation.current += 1;
    task.current?.cancel();
    task.current = null;
  };
  // Leaving the tab hides it (Activity) and runs this cleanup while state
  // is kept, so the busy state has to end with the comparison.
  useEffect(() => () => {
    stop();
    setBusy(false);
  }, []);

  const run = () => {
    stop();
    if (Math.max(left.length, right.length) > MAX_COMPARE_CHARS) {
      // Copying tens of megabytes into a worker and back is itself the cost.
      setBusy(false);
      setResult(null);
      setError(t('diff.tooLarge', { limit: MAX_COMPARE_CHARS.toLocaleString() }));
      return;
    }
    setBusy(true);
    setError(null);
    const current = generation.current;
    const finish = (next: CompareResult | null, failure: string | null) => {
      if (generation.current !== current) return;
      task.current = null;
      setBusy(false);
      setResult(next);
      setError(failure);
    };
    if (typeof Worker === 'undefined') {
      // Worker-less test/embedded environments still yield first.
      const timer = setTimeout(() => {
        try { finish(compareTexts(left, right, mode), null); } catch (err) { finish(null, (err as Error).message); }
      }, 0);
      task.current = { cancel: () => clearTimeout(timer) };
      return;
    }
    let worker: Worker;
    try {
      worker = new Worker(new URL('./diff.worker.ts', import.meta.url), { type: 'module' });
    } catch (err) {
      finish(null, (err as Error).message || t('diff.failed'));
      return;
    }
    task.current = { cancel: () => worker.terminate() };
    worker.onmessage = (event: MessageEvent<CompareResult>) => {
      worker.terminate();
      finish(event.data, null);
    };
    worker.onerror = (event) => {
      event.preventDefault();
      worker.terminate();
      finish(null, event.message || t('diff.failed'));
    };
    worker.postMessage({ left, right, mode });
  };

  return (
    <div className="diff-tab">
      <div className="diff-controls">
        <select
          aria-label={t('diff.mode')}
          value={mode}
          onChange={(e) => setMode(e.target.value as CompareMode)}
        >
          <option value="word">{t('diff.word')}</option>
          <option value="byte">{t('diff.byte')}</option>
        </select>
        <button className="send" onClick={run}>
          {t('diff.compare')}
        </button>
        {busy && <span className="muted" role="status">{t('diff.comparing')}</span>}
        {!busy && result && (
          <span className="muted mono">
            {result.identical
              ? t('diff.identical')
              : t('diff.summary', {
                  added: result.added,
                  removed: result.removed,
                  percent: (result.similarity * 100).toFixed(1),
                })}
          </span>
        )}
      </div>
      {error && <div className="banner error">{error}</div>}
      {!busy && result?.simplified && <div className="banner">{t('diff.simplified')}</div>}

      <Split
        direction="horizontal"
        storageKey="lanius.split.diff"
        className="diff-inputs"
        first={<UndoableTextarea
          aria-label={t('diff.left')}
          className="mono"
          spellCheck={false}
          placeholder={t('diff.leftPlaceholder')}
          value={left}
          onValueChange={setLeft}
        />}
        second={<UndoableTextarea
          aria-label={t('diff.right')}
          className="mono"
          spellCheck={false}
          placeholder={t('diff.rightPlaceholder')}
          value={right}
          onValueChange={setRight}
        />}
      />

      {result && (
        <div className="diff mono" data-testid="diff">
          {result.blocks.map((block, index) => (
            <span key={index} className={`diff-${block.tag}`}>
              {block.omitted
                ? `${block.left.slice(0, block.left.length / 2)} ${t('diff.omitted', { count: block.omitted.toLocaleString() })} ${block.left.slice(block.left.length / 2)}`
                : block.tag === 'insert'
                ? block.right
                : block.tag === 'replace'
                  ? `${block.left}\u2192${block.right}`
                  : block.left}
              {/* Words were split on whitespace; characters keep their own. */}
              {result.mode === 'word' ? ' ' : ''}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
