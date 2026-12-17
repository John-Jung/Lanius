import { useState } from 'react';
import {
  previewResponseCleanup, type ResponseCleanupFilters, type ResponseCleanupPreview,
} from '../../api/client';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { useT } from '../../i18n';
import { formatBytes } from '../dashboardModel';

const MIB = 1024 ** 2;

function localStart(date: string, nextDay = false): number | null {
  if (!date) return null;
  const midnight = new Date(`${date}T00:00:00`);
  if (nextDay) midnight.setDate(midnight.getDate() + 1);
  return midnight.getTime() / 1000;
}

export function ResponseCleanupControls({ busy, onRun }: {
  busy: boolean;
  onRun: (filters: ResponseCleanupFilters, preview: ResponseCleanupPreview, reclaim: boolean) => void;
}) {
  const t = useT();
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [content, setContent] = useState<ResponseCleanupFilters['content']>('all');
  const [minMib, setMinMib] = useState('0');
  const [keepBookmarks, setKeepBookmarks] = useState(true);
  const [preview, setPreview] = useState<{ filters: ResponseCleanupFilters; data: ResponseCleanupPreview } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reclaim, setReclaim] = useState(false);
  const [confirm, setConfirm] = useState(false);

  const canReclaim = (data: ResponseCleanupPreview) => data.vacuum_available_bytes === null
    || data.vacuum_available_bytes >= data.vacuum_required_bytes;
  const check = async () => {
    setPreview(null);
    setError(null);
    setLoading(true);
    const filters: ResponseCleanupFilters = {
      start_at: localStart(start), end_before: localStart(end, true),
      content, min_bytes: Math.max(1, Number(minMib) * MIB), keep_bookmarks: keepBookmarks,
    };
    try {
      const data = await previewResponseCleanup(filters);
      setPreview({ filters, data });
      setReclaim(canReclaim(data));
    } catch (cause) {
      setError(t('compact.bodies.previewFailed', { message: String(cause) }));
    } finally {
      setLoading(false);
    }
  };

  return <>
    <h4>{t('compact.bodies.title')}</h4>
    <p className="muted">{t('compact.bodies.help')}</p>
    <form onSubmit={(event) => {
      event.preventDefault();
      if (!busy && !loading) void check();
    }} onChange={() => { setPreview(null); setError(null); }}>
      <div className="compact-body-filters">
        <label>{t('compact.bodies.from')}
          <input type="date" value={start} max={end || undefined} disabled={busy || loading}
            onChange={(event) => setStart(event.target.value)} />
        </label>
        <label>{t('compact.bodies.through')}
          <input type="date" value={end} min={start || undefined} disabled={busy || loading}
            onChange={(event) => setEnd(event.target.value)} />
        </label>
        <label>{t('compact.bodies.type')}
          <select value={content} disabled={busy || loading}
            onChange={(event) => setContent(event.target.value as ResponseCleanupFilters['content'])}>
            <option value="all">{t('compact.bodies.all')}</option>
            <option value="png-jpg-webp">PNG, JPG, WebP</option>
            <option value="images">{t('compact.bodies.images')}</option>
          </select>
        </label>
        <label>{t('compact.bodies.minSize')}
          <input type="number" min={0} max={2048} step={1} value={minMib} disabled={busy || loading}
            onChange={(event) => setMinMib(event.target.value)} />
        </label>
      </div>
      <div className="compact-actions">
        <label><input type="checkbox" className="compact-checkbox" checked={keepBookmarks} disabled={busy || loading}
          onChange={(event) => setKeepBookmarks(event.target.checked)} /> {t('compact.bodies.keepBookmarks')}</label>
        <button type="submit" disabled={busy || loading}>
          {t(loading ? 'compact.loading' : 'compact.bodies.preview')}
        </button>
      </div>
    </form>
    {error && <p className="banner error" role="alert">{error}</p>}
    {preview && (
      <>
        <p role="status">{preview.data.flows === 0 ? t('compact.bodies.empty')
          : t('compact.bodies.estimate', {
            flows: preview.data.flows.toLocaleString(),
            bytes: formatBytes(preview.data.reclaimable_body_bytes),
          })}</p>
        {preview.data.flows > 0 && <>
          <div className="compact-actions">
            <label><input type="checkbox" className="compact-checkbox" checked={reclaim}
              disabled={busy || !canReclaim(preview.data)}
              onChange={(event) => setReclaim(event.target.checked)} /> {t('compact.bodies.reclaim')}</label>
            <button type="button" className="danger" disabled={busy} onClick={() => setConfirm(true)}>
              {t('compact.bodies.delete')}
            </button>
          </div>
          {!canReclaim(preview.data) && <p className="muted">{t('compact.bodies.space', {
            available: formatBytes(preview.data.vacuum_available_bytes ?? 0),
            required: formatBytes(preview.data.vacuum_required_bytes),
          })}</p>}
        </>}
        <ConfirmDialog
          open={confirm}
          title={t('compact.bodies.confirmTitle')}
          message={t('compact.bodies.confirm', { flows: preview.data.flows.toLocaleString() })}
          confirmLabel={t('compact.bodies.delete')}
          onConfirm={() => {
            setConfirm(false);
            setPreview(null);
            onRun(preview.filters, preview.data, reclaim);
          }}
          onCancel={() => setConfirm(false)}
        />
      </>
    )}
  </>;
}
