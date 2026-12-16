import { EditorView } from '@codemirror/view';
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';

import { getReplayBodyHex } from '../api/client';
import { errorMessage, msg, renderMessage, useT, type Message } from '../i18n';
import { createReplayHexState, replayHexValue, type HexEditMode } from './replayHexEditor';
import { MAX_HEX_BODY_BYTES, normalizeBodyHex, toSendPayload } from './replayModel';

function ByteEditor({ hex, onChange }: { hex: string; onChange: (hex: string) => void }) {
  const t = useT();
  const descriptionId = useId();
  const label = t('replay.hexBody');
  const mount = useRef<HTMLDivElement>(null);
  const editor = useRef<EditorView | null>(null);
  const changeRef = useRef(onChange);
  const modeRef = useRef<HexEditMode>('overwrite');
  const [mode, setMode] = useState<HexEditMode>('overwrite');
  const [caret, setCaret] = useState({ hex, offset: 0 });
  const [issue, setIssue] = useState<{ hex: string; error: Message } | null>(null);
  const offset = caret.hex === hex ? caret.offset : 0;
  const error = issue?.hex === hex ? issue.error : null;

  useLayoutEffect(() => { changeRef.current = onChange; }, [onChange]);
  useLayoutEffect(() => () => {
    editor.current?.destroy();
    editor.current = null;
  }, []);

  const chooseMode = useCallback((next: HexEditMode) => {
    modeRef.current = next;
    setMode(next);
  }, []);

  useLayoutEffect(() => {
    const current = editor.current;
    if (!mount.current) return;
    if (current?.state.field(replayHexValue) !== hex) {
      const state = createReplayHexState(hex, {
        descriptionId,
        mode: () => modeRef.current,
        toggleMode: () => chooseMode(modeRef.current === 'overwrite' ? 'insert' : 'overwrite'),
        onChange: (next) => {
          setIssue(null);
          changeRef.current(next);
        },
        onCaret: (value, offset) => setCaret({ hex: value, offset }),
        onError: (value, error) => setIssue(error ? { hex: value, error } : null),
      });
      // External changes can select a different saved exchange. Start its
      // undo history afresh while preserving the view during local edits.
      if (current) current.setState(state);
      else editor.current = new EditorView({ parent: mount.current, state });
    }
    editor.current?.contentDOM.setAttribute('aria-label', label);
  }, [chooseMode, descriptionId, hex, label]);

  return (
    <div className="replay-hex-body">
      <div className="replay-hex-toolbar">
        <div className="view-switch" role="group" aria-label={t('replay.hexMode')}>
          {(['overwrite', 'insert'] as const).map((option) => (
            <button
              key={option}
              type="button"
              className={mode === option ? 'active' : ''}
              aria-pressed={mode === option}
              onClick={() => {
                chooseMode(option);
                editor.current?.focus();
              }}
            >
              {t(option === 'overwrite' ? 'replay.hexOverwrite' : 'replay.hexInsert')}
            </button>
          ))}
        </div>
        <span className="replay-hex-status mono muted">
          {t('replay.hexPosition', { offset: offset.toString(16).padStart(8, '0'), count: hex.length / 2 })}
        </span>
      </div>
      <p className="request-editor-notice muted" id={descriptionId}>
        {t(hex ? 'replay.hexBodyHelp' : 'replay.hexBodyEmpty')}
      </p>
      <div className="replay-hex-editor" ref={mount} />
      {error && <p className="banner error" role="alert">{renderMessage(error, t)}</p>}
    </div>
  );
}

export default function ReplayHexBodyEditor({ text, bodyHex, onChange }: {
  text: string;
  bodyHex?: string | null;
  onChange: (hex: string) => void;
}) {
  const t = useT();
  const hasHexBody = bodyHex != null;
  const [seed, setSeed] = useState<
    { text: string; hex: string; error?: never } | { text: string; error: Message; hex?: never } | null
  >(null);

  useEffect(() => {
    if (hasHexBody) return;
    const controller = new AbortController();
    const load = async () => {
      try {
        const { body, headers } = toSendPayload('', text);
        if (body.length > MAX_HEX_BODY_BYTES) {
          setSeed({ text, error: msg('parse.replayHexTooLarge') });
          return;
        }
        const { hex } = await getReplayBodyHex({ body, headers }, controller.signal);
        if (!controller.signal.aborted) setSeed({ text, hex: normalizeBodyHex(hex) });
      } catch (err) {
        if (!controller.signal.aborted) setSeed({ text, error: errorMessage(err) });
      }
    };
    void load();
    return () => controller.abort();
  }, [hasHexBody, text]);

  const stored = useMemo(() => {
    if (bodyHex == null) return null;
    try {
      return { hex: normalizeBodyHex(bodyHex) };
    } catch (error) {
      return { error: errorMessage(error) };
    }
  }, [bodyHex]);

  // Older Replay drafts could persist incomplete pairs while being typed.
  // Let those drafts be repaired before opening them as byte rows.
  if (stored?.error && bodyHex != null) {
    return (
      <div className="replay-hex-body">
        <textarea
          className="replay-editor mono"
          aria-label={t('replay.hexBody')}
          aria-invalid
          spellCheck={false}
          autoCapitalize="off"
          value={bodyHex}
          onChange={(event) => onChange(event.target.value)}
        />
        <p className="banner error" role="alert">{renderMessage(stored.error, t)}</p>
      </div>
    );
  }

  const ready = stored ?? (seed?.text === text ? seed : null);
  if (ready?.hex !== undefined) return <ByteEditor hex={ready.hex} onChange={onChange} />;
  if (ready?.error) return <p className="banner error" role="alert">{renderMessage(ready.error, t)}</p>;
  return <p className="request-editor-notice muted">{t('common.loading')}</p>;
}
