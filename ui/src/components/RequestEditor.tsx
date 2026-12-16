/** A request editor with Pretty, Raw and Hex views.
 *
 * Raw edits the source text. Pretty and the default Hex dump are previews.
 * Replay supplies its own body editor for Hex. Reversible plugin views
 * can apply an edited rendering back to the request text.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import {
  canReformat,
  formatMessageBody,
  hexPreview,
  minify,
  splitMessage,
  type BodyView,
} from './bodyFormat';
import { useT } from '../i18n';
import { HighlightedEditor, HighlightedMessage } from './SyntaxCode';
import { Split } from './Split';
import { messageHeaders } from './syntaxLanguage';
import { CodeDisplayControls } from './CodeDisplayControls';
import { MarkedText } from './MarkedText';
import { findMatches } from './searchHighlight';
import { MessageSearchBar, MessageSearchToggles, type MessageSearchMode } from './MessageSearch';
import type { PluginMessageLocation } from '../api/types';
import { PluginMessageView, PluginViewTabs } from './PluginMessageView';
import {
  findPluginView,
  isPluginViewKey,
  usePluginMessageViews,
  viewsForSide,
  type PluginViewKey,
} from './pluginMessageViews';

const VIEWS: BodyView[] = ['pretty', 'raw', 'hex'];
type EditorView = BodyView | PluginViewKey;

export function RequestEditor({
  value,
  onChange,
  label,
  className,
  highlightClassName,
  editorRef,
  onContextMenu,
  extraControls,
  onSelectionChange,
  historyKey,
  highlightPattern,
  initialView = 'pretty',
  enableFindReplace = false,
  pluginLocation,
  hexEditor,
  bodyNotice,
  preserveLineEndings,
}: {
  /** The raw request text. */
  value: string;
  onChange: (raw: string) => void;
  label: string;
  className?: string;
  highlightClassName?: string;
  editorRef?: React.RefObject<HTMLTextAreaElement | null>;
  onContextMenu?: (event: React.MouseEvent) => void;
  /** Buttons that belong beside the view switch. */
  extraControls?: React.ReactNode;
  /** Fires as the caret moves, for callers that act on a selection. */
  onSelectionChange?: () => void;
  /** A different document must not inherit the previous document's undo stack. */
  historyKey?: string;
  /** A global pattern to emphasize in the Raw and Pretty views. */
  highlightPattern?: RegExp;
  /** Replay opens on Raw so the captured request is immediately editable. */
  initialView?: BodyView;
  /** Add local find and literal match/replace controls. */
  enableFindReplace?: boolean;
  /** Offer plugin message views, telling them where they are shown. */
  pluginLocation?: PluginMessageLocation;
  hexEditor?: React.ReactNode;
  bodyNotice?: string;
  preserveLineEndings?: boolean;
}) {
  const t = useT();
  const allPluginViews = usePluginMessageViews(Boolean(pluginLocation));
  const pluginViews = useMemo(
    () => (pluginLocation ? viewsForSide(allPluginViews, 'request') : []),
    [allPluginViews, pluginLocation],
  );
  const [selectedView, setView] = useState<EditorView>(initialView);
  const pluginView = findPluginView(pluginViews, selectedView);
  // A view whose plugin was unloaded falls back to the editable text.
  const view: EditorView = isPluginViewKey(selectedView) && !pluginView ? 'raw' : selectedView;
  const [editHex, setEditHex] = useState(false);
  const editingHex = view === 'hex' && editHex && hexEditor != null;
  const [pluginText, setPluginText] = useState('');
  const [showLineEndings, setShowLineEndings] = useState(false);
  const [wrap, setWrap] = useState(true);
  const [searchMode, setSearchMode] = useState<MessageSearchMode | null>(null);
  const [findQuery, setFindQuery] = useState('');
  const [replacement, setReplacement] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const localEditorRef = useRef<HTMLTextAreaElement | null>(null);
  const activeEditorRef = editorRef ?? localEditorRef;
  const findInputRef = useRef<HTMLInputElement | null>(null);

  const shown = useMemo(() => {
    if (editingHex) return '';
    if (view === 'raw') return value;
    if (view === 'pretty') return formatMessageBody(value, 'pretty');
    if (isPluginViewKey(view)) return pluginText;
    // Hex covers the whole message, headers included: when it is being
    // read at all, it is usually to find a byte the eye cannot see.
    return hexPreview(value).text;
  }, [editingHex, pluginText, value, view]);

  const truncated = view === 'hex' && !editingHex ? hexPreview(value).truncated : 0;
  const reformattable = canReformat(splitMessage(value).body);
  const headers = useMemo(() => messageHeaders(value), [value]);
  const query = searchMode ? findQuery : '';
  const matches = useMemo(() => findMatches(shown, query), [query, shown]);
  const currentIndex = matches.length ? activeIndex % matches.length : 0;

  const openSearch = useCallback((mode: MessageSearchMode) => {
    if (mode === 'replace') setView('raw');
    if (searchMode === mode) {
      findInputRef.current?.focus();
      findInputRef.current?.select();
    } else {
      setActiveIndex(0);
      setSearchMode(mode);
    }
  }, [searchMode]);

  useEffect(() => {
    if (!searchMode) return;
    findInputRef.current?.focus();
    findInputRef.current?.select();
  }, [searchMode]);

  useEffect(() => {
    if (!enableFindReplace || editingHex) return;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target;
      const inside = target instanceof Node && !!rootRef.current?.contains(target);
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f') {
        if (event.defaultPrevented || !inside) return;
        event.preventDefault();
        openSearch('find');
      } else if (event.key === 'Escape' && searchMode && inside) {
        event.preventDefault();
        setSearchMode(null);
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [editingHex, enableFindReplace, openSearch, searchMode]);

  useLayoutEffect(() => {
    if (!searchMode || !query || !matches.length) return;
    const mark = rootRef.current?.querySelector<HTMLElement>(`mark[data-find-index="${currentIndex}"]`);
    mark?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    if (view !== 'raw') return;
    const editor = activeEditorRef.current;
    const overlay = rootRef.current?.querySelector<HTMLElement>('.highlight-editor-overlay');
    if (editor && overlay) {
      editor.scrollTop = overlay.scrollTop;
      editor.scrollLeft = overlay.scrollLeft;
    }
  }, [activeEditorRef, currentIndex, matches, query, searchMode, value, view]);

  const move = (direction: number) => {
    if (matches.length) setActiveIndex((currentIndex + direction + matches.length) % matches.length);
  };

  const replaceCurrent = () => {
    const rawMatches = findMatches(value, findQuery);
    if (!rawMatches.length) return;
    const index = activeIndex % rawMatches.length;
    const match = rawMatches[index];
    const next = value.slice(0, match.start) + replacement + value.slice(match.end);
    onChange(next);
    const following = findMatches(next, findQuery);
    const nextStart = match.start + replacement.length;
    const nextIndex = following.findIndex((candidate) => candidate.start >= nextStart);
    setActiveIndex(nextIndex >= 0 ? nextIndex : 0);
  };

  const replaceAll = () => {
    const rawMatches = findMatches(value, findQuery);
    if (!rawMatches.length) return;
    let cursor = 0;
    let next = '';
    for (const match of rawMatches) {
      next += value.slice(cursor, match.start) + replacement;
      cursor = match.end;
    }
    onChange(next + value.slice(cursor));
    setActiveIndex(0);
  };

  const changeView = (next: EditorView) => {
    setView(next);
    setActiveIndex(0);
    if (next === 'hex' && editHex && hexEditor != null) setSearchMode(null);
    else if (searchMode === 'replace' && next !== 'raw') setSearchMode('find');
  };

  const rawEditor = (
    <HighlightedEditor
      text={value}
      headers={headers}
      onChange={onChange}
      className={className || 'mono'}
      containerClassName={`request-highlight-editor${highlightClassName ? ` ${highlightClassName}` : ''}`}
      label={label}
      editorRef={activeEditorRef}
      historyKey={historyKey}
      preserveLineEndings={preserveLineEndings}
      onContextMenu={onContextMenu}
      onSelect={onSelectionChange}
      onKeyUp={onSelectionChange}
      onMouseUp={onSelectionChange}
      showLineEndings={showLineEndings}
      wrap={wrap}
      highlightPattern={highlightPattern}
      query={query}
      activeIndex={searchMode && matches.length ? currentIndex : null}
    />
  );

  return (
    <div className="request-editor" ref={rootRef}>
      <div className="request-editor-bar">
        <CodeDisplayControls showLineEndings={showLineEndings} onShowLineEndings={setShowLineEndings}
          wrap={wrap} onWrap={setWrap} disabled={view === 'hex' && !editingHex} />
        <div className="view-switch" role="tablist" aria-label={t('editor.views')}>
          {VIEWS.map((option) => (
            <button
              key={option}
              role="tab"
              aria-selected={view === option}
              className={view === option ? 'active' : ''}
              onClick={() => changeView(option)}
            >
              {t(`detail.view.${option === 'pretty' ? 'parsed' : option}`)}
            </button>
          ))}
          <PluginViewTabs views={pluginViews} active={view} onSelect={changeView} />
        </div>

        {view === 'hex' && hexEditor != null ? (
          <button type="button" className="link-button" onClick={() => {
            setEditHex(!editHex);
            setSearchMode(null);
          }}>
            {t(editingHex ? 'editor.viewHex' : 'editor.editHexBody')}
          </button>
        ) : view !== 'raw' && !pluginView && (
          // Said plainly rather than left to be discovered by typing
          // into a box that ignores you.
          <span className="muted">{t('editor.viewOnly')}</span>
        )}

        {/* Rewriting the body is still useful, but it is an action you
            ask for, not something that happens on open. */}
        {view === 'raw' && reformattable && (
          <button
            type="button"
            className="link-button"
            onClick={() => onChange(formatMessageBody(value, 'pretty'))}
          >
            {t('body.format')}
          </button>
        )}
        {view === 'raw' && splitMessage(value).body.trim() && (
          <button
            type="button"
            className="link-button"
            onClick={() => {
              const { head, separator, body } = splitMessage(value);
              if (separator) onChange(`${head}${separator}${minify(body)}`);
            }}
          >
            {t('body.minify')}
          </button>
        )}

        <span className="spacer" />
        {extraControls}
        {enableFindReplace && !editingHex && <MessageSearchToggles
          pane={label}
          mode={searchMode}
          replace
          onFind={() => openSearch('find')}
          onReplace={() => openSearch('replace')}
        />}
      </div>

      {bodyNotice && view === 'hex' && !editingHex && <p className="request-editor-notice muted">{bodyNotice}</p>}

      {searchMode && <MessageSearchBar
        pane={label}
        mode={searchMode}
        query={findQuery}
        replacement={replacement}
        inputRef={findInputRef}
        current={currentIndex}
        count={matches.length}
        onQuery={(next) => { setFindQuery(next); setActiveIndex(0); }}
        onReplacement={setReplacement}
        onPrevious={() => move(-1)}
        onNext={() => move(1)}
        onReplace={replaceCurrent}
        onReplaceAll={replaceAll}
        onClose={() => setSearchMode(null)}
      />}

      {editingHex ? (
        <Split
          direction="vertical"
          storageKey="lanius.split.request-hex"
          initial={0.36}
          first={rawEditor}
          second={hexEditor}
        />
      ) : pluginView ? (
        <PluginMessageView
          // Each document gets its own view, so a late apply cannot land in another.
          key={`${pluginView.id}:${historyKey ?? ''}`}
          view={pluginView}
          message={{ side: 'request', location: pluginLocation ?? 'replay', raw: value }}
          onChange={onChange}
          query={query}
          activeIndex={searchMode && matches.length ? currentIndex : null}
          onText={setPluginText}
          className={className || 'mono'}
          wrap={wrap}
        />
      ) : view === 'raw' ? rawEditor : (
        <div className="request-editor-view" onContextMenu={onContextMenu}>
          {view === 'pretty'
            ? <HighlightedMessage className={className || ''} text={shown} headers={headers} showLineEndings={showLineEndings} wrap={wrap} highlightPattern={highlightPattern} query={query} activeIndex={searchMode && matches.length ? currentIndex : null} />
            : <pre className={className} data-view={view}><MarkedText text={shown} query={query} activeIndex={searchMode && matches.length ? currentIndex : null} /></pre>}
          {truncated > 0 && (
            <p className="muted">
              {t('detail.hexTruncated', { count: String(truncated) })}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
