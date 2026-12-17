import { useState, type ReactNode } from 'react';
import type { ConnectionState } from '../api/stream';
import { useT } from '../i18n';
import { countActive } from './FilterDialog';
import type { EngineStatus, FlowFilters } from '../api/types';
import { UndoableInput } from './UndoableText';

export type HistoryLayout = 'side-by-side' | 'stacked';

interface Props {
  filters: FlowFilters;
  onChange: (filters: FlowFilters) => void;
  paused: boolean;
  onTogglePause: () => void;
  onClear: () => void;
  clearBusy: boolean;
  onReload: () => void;
  connection: ConnectionState;
  status: EngineStatus | null;
  onOpenFilter: () => void;
  count: number;
  historyPageSize: number;
  onHistoryPageSizeChange: (size: number) => void;
  historyLayout: HistoryLayout;
  onToggleHistoryLayout: () => void;
  /** Page navigation, kept beside the page size it depends on. */
  pager?: ReactNode;
}

function HistoryLayoutIcon({ target }: { target: HistoryLayout }) {
  return (
    <svg
      className="history-layout-icon"
      viewBox="0 0 18 18"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.4"
      aria-hidden="true"
      focusable="false"
    >
      <rect x="2.25" y="2.25" width="13.5" height="13.5" rx="1.5" />
      {target === 'stacked'
        ? <path d="M2.5 8.25h13" />
        : <path d="M8.25 2.5v13" />}
    </svg>
  );
}

export function FilterBar({
  filters,
  onChange,
  paused,
  onTogglePause,
  onClear,
  clearBusy,
  onReload,
  connection,
  status,
  onOpenFilter,
  count,
  historyPageSize,
  onHistoryPageSizeChange,
  historyLayout,
  onToggleHistoryLayout,
  pager,
}: Props) {
  const t = useT();
  const [pageSizeInput, setPageSizeInput] = useState(String(historyPageSize));
  const applyPageSize = () => {
    const size = Number(pageSizeInput);
    if (Number.isSafeInteger(size) && size >= 1 && size <= 1000) {
      setPageSizeInput(String(size));
      onHistoryPageSizeChange(size);
    } else {
      setPageSizeInput(String(historyPageSize));
    }
  };
  const active = countActive(filters);
  const targetLayout = historyLayout === 'side-by-side' ? 'stacked' : 'side-by-side';
  const layoutLabel = targetLayout === 'stacked'
    ? t('proxy.switchToStackedLayout')
    : t('proxy.switchToSideBySideLayout');
  const metadataSearch = status?.search_index_bodies === false;
  return (
    <div className="filter-bar">
      <UndoableInput
        className="search"
        placeholder={t(metadataSearch ? 'proxy.searchMetadataPlaceholder' : 'proxy.searchPlaceholder')}
        value={filters.search ?? ''}
        onValueChange={(value) =>
          onChange({ ...filters, search: value || undefined, searchBodies: undefined })
        }
      />
      {metadataSearch && <button type="button"
        aria-pressed={Boolean(filters.searchBodies)}
        disabled={!filters.search?.trim()}
        title={t('proxy.searchBodiesHelp')}
        onClick={() => onChange({ ...filters, searchBodies: !filters.searchBodies })}
      >{t('proxy.searchBodies')}</button>}
      {/* Everything except the search moved into the dialog: host,
          method and status were three controls that answered one
          question each, and a capture needs several answers at once. */}
      <button className={active > 0 ? 'active' : undefined} onClick={onOpenFilter}>
        {active > 0
          ? t('filter.buttonActive', { count: String(active) })
          : t('filter.button')}
      </button>
      <button
        className={filters.bookmarkedOnly ? 'active' : undefined}
        aria-pressed={Boolean(filters.bookmarkedOnly)}
        onClick={() => onChange({ ...filters, bookmarkedOnly: !filters.bookmarkedOnly })}
      >★ {t('history.bookmarkedOnly')}</button>
      <button type="button" aria-pressed={paused} onClick={onTogglePause}>
        {paused ? t('proxy.resumeUpdates') : t('proxy.pauseUpdates')}
      </button>
      <button onClick={onReload}>{t('common.refresh')}</button>
      <button className="danger" onClick={onClear} disabled={clearBusy} aria-busy={clearBusy}>
        {clearBusy ? t('proxy.clearing') : t('common.clear')}
      </button>
      <span className="spacer" />
      <button
        type="button"
        className="history-layout-toggle"
        aria-label={layoutLabel}
        aria-pressed={historyLayout === 'stacked'}
        title={layoutLabel}
        onClick={onToggleHistoryLayout}
      >
        <HistoryLayoutIcon target={targetLayout} />
      </button>
      <span className="count">{t('proxy.flowCount', { count })}</span>
      <label className="history-page-size">
        {t('proxy.historyPageSize')}
        <UndoableInput
          type="number"
          min="1"
          max="1000"
          step="1"
          value={pageSizeInput}
          onValueChange={setPageSizeInput}
          onBlur={applyPageSize}
          onKeyDown={(event) => { if (event.key === 'Enter') applyPageSize(); }}
        />
      </label>
      {pager}
      <span className={`conn conn-${connection}`}>
        {connection === 'open'
          ? t(paused || filters.searchBodies ? 'proxy.connected' : 'proxy.live')
          : t('proxy.connState', { state: connection })}
      </span>
      {status?.proxy && (
        <span className="engine-info mono">
          proxy {status.proxy.host}:{status.proxy.port}
        </span>
      )}
    </div>
  );
}
