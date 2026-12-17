/** Cleanup previews and confirms the exact targets before removing requests. */

import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { renderWithI18n as render, t } from '../../test-utils';
import { ProjectCompactSection } from './ProjectCompactSection';

const targets = [
  { scheme: 'https', host: 'keep.test', port: 443, flows: 2, content_bytes: 1024, in_scope: true },
  { scheme: 'https', host: 'noise.test', port: 443, flows: 3, content_bytes: 2048, in_scope: false },
];

const calls: { method: string; body: unknown }[] = [];

beforeEach(() => {
  calls.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'POST') calls.push({ method, body: JSON.parse(String(init?.body)) });
    const body = method === 'POST'
      ? { deleted: 3, before_bytes: 4096, after_bytes: 2048, reclaimed_bytes: 2048, reclaim_error: null }
      : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets };
    return { ok: true, json: async () => body } as Response;
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('selects out-of-scope traffic and sends only that target after confirmation', async () => {
  const user = userEvent.setup();
  render(<ProjectCompactSection />);
  await screen.findByText('noise.test', { exact: false });

  await user.click(screen.getByRole('button', { name: t('compact.selectOut') }));
  expect(screen.getByRole('checkbox', { name: /noise\.test/ })).toHaveProperty('checked', true);
  expect(screen.getByRole('checkbox', { name: /keep\.test/ })).toHaveProperty('checked', false);
  await user.click(screen.getByRole('button', { name: t('compact.delete') }));
  expect(calls).toHaveLength(0);

  const dialog = screen.getByRole('dialog', { name: t('compact.confirmTitle') });
  await user.click(within(dialog).getByRole('button', { name: t('common.cancel') }));
  expect(calls).toHaveLength(0);

  await user.click(screen.getByRole('button', { name: t('compact.delete') }));
  await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: t('compact.delete') }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0].body).toEqual({
    operation_id: expect.any(String),
    sites: [{ scheme: 'https', host: 'noise.test', port: 443, flows: 3 }],
  });
});

it('binds response cleanup to the preview, includes the end date and offers page reuse on a full disk', async () => {
  const token = 'a'.repeat(64);
  const callsByPath: { path: string; body: unknown }[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === 'POST') callsByPath.push({ path, body: JSON.parse(String(init.body)) });
    const body = path.endsWith('/responses/preview')
      ? { token, flows: 2, body_bytes: 4096, reclaimable_body_bytes: 2048, vacuum_available_bytes: 1, vacuum_required_bytes: 4096 }
      : path.endsWith('/responses')
        ? { removed: 2, reclaimed_bytes: 0, reclaim_error: null }
        : path.includes('/progress')
          ? { active: false }
          : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets };
    return { ok: true, json: async () => body } as Response;
  }));
  const user = userEvent.setup();
  render(<ProjectCompactSection />);
  fireEvent.change(screen.getByLabelText(t('compact.bodies.from')), { target: { value: '2026-03-07' } });
  fireEvent.change(screen.getByLabelText(t('compact.bodies.through')), { target: { value: '2026-03-08' } });
  await user.selectOptions(screen.getByLabelText(t('compact.bodies.type')), 'png-jpg-webp');
  await user.click(screen.getByRole('button', { name: t('compact.bodies.preview') }));
  const estimate = t('compact.bodies.estimate', { flows: '2', bytes: '2.0 KB' });
  await screen.findByText(estimate);
  const filters = {
    start_at: new Date(2026, 2, 7).getTime() / 1000,
    end_before: new Date(2026, 2, 9).getTime() / 1000,
    content: 'png-jpg-webp',
    min_bytes: 1,
    keep_bookmarks: true,
  };
  expect(callsByPath[0].body).toEqual(filters);
  expect(screen.getByLabelText(t('compact.bodies.reclaim'))).toHaveProperty('disabled', true);
  await user.click(screen.getByRole('button', { name: t('compact.bodies.delete') }));
  const dialog = screen.getByRole('dialog', { name: t('compact.bodies.confirmTitle') });
  expect(callsByPath).toHaveLength(1);
  await user.click(within(dialog).getByRole('button', { name: t('compact.bodies.delete') }));
  await screen.findByText(t('compact.bodies.removed', { flows: '2' }), { selector: 'p[role="status"]' });
  expect(callsByPath[1].body).toEqual({
    filters, token, flows: 2, reclaim: false, operation_id: expect.any(String),
  });
});

it('changes project search indexing only after confirmation', async () => {
  let indexBodies = true;
  const updates: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path.endsWith('/search-index') && init?.method === 'PATCH') {
      const update = JSON.parse(String(init.body));
      updates.push(update);
      indexBodies = update.index_bodies;
      return { ok: true, json: async () => ({ index_bodies: indexBodies, changed: true }) } as Response;
    }
    const body = path.includes('/progress')
      ? { active: false }
      : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets, search_index_bodies: indexBodies };
    return { ok: true, json: async () => body } as Response;
  }));
  const user = userEvent.setup();
  render(<ProjectCompactSection />);
  const disable = await screen.findByRole('button', { name: t('compact.index.disable') });
  expect(disable.getAttribute('title')).toBe(t('compact.index.disableHelp'));
  expect(disable.getAttribute('aria-description')).toBe(t('compact.index.disableHelp'));
  await user.click(disable);
  const dialog = screen.getByRole('dialog', { name: t('compact.index.disable') });
  expect(updates).toHaveLength(0);
  await user.click(within(dialog).getByRole('button', { name: t('compact.index.rebuild') }));
  await screen.findByRole('button', { name: t('compact.index.enable') });
  await screen.findByText(t('compact.index.metadataSaved'), { selector: 'p[role="status"]' });
  expect(updates).toEqual([{ index_bodies: false, operation_id: expect.any(String) }]);
});

function progressSnapshot(path: string, overrides: Record<string, unknown> = {}) {
  return {
    operation_id: path.split('/').at(-1),
    phase: 'deleting',
    processed_flows: 2,
    total_flows: 3,
    active: true,
    elapsed_seconds: 75,
    percent: 41.6,
    eta_seconds: 40,
    estimated: false,
    ...overrides,
  };
}

it('covers the app with measured progress, elapsed and remaining time', async () => {
  let finishPost!: (value: Response) => void;
  const post = new Promise<Response>((resolve) => { finishPost = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === 'POST') return post;
    const body = path.endsWith('/progress')
      ? { active: false }
      : path.includes('/progress/')
        ? progressSnapshot(path)
        : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets };
    return { ok: true, json: async () => body } as Response;
  }));

  const user = userEvent.setup();
  render(<ProjectCompactSection />);
  await screen.findByText('noise.test', { exact: false });
  await user.click(screen.getByRole('button', { name: t('compact.selectOut') }));
  await user.click(screen.getByRole('button', { name: t('compact.delete') }));
  await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: t('compact.delete') }));

  const overlay = await screen.findByRole('dialog', { name: t('compact.progressTitle') });
  await waitFor(() => expect(overlay).toHaveProperty('open', true));
  expect(await within(overlay).findByText(t('compact.phase.deleting'))).toBeTruthy();
  expect(within(overlay).getByRole('progressbar').getAttribute('aria-valuenow')).toBe('41');
  expect(within(overlay).getByText(t('compact.deletionCount', { processed: '2', total: '3' }))).toBeTruthy();
  const times = `${t('compact.elapsedTime', { time: t('compact.duration.minutes', { minutes: 1, seconds: 15 }) })}`
    + ` · ${t('compact.remaining', { time: t('compact.duration.seconds', { seconds: 40 }) })}`;
  expect(within(overlay).getByText(times)).toBeTruthy();

  // Escape must not drop the shield while the database is held.
  overlay.dispatchEvent(new Event('cancel', { cancelable: true }));
  expect(overlay).toHaveProperty('open', true);
  // Chromium closes anyway on a repeated Escape; the shield comes straight back.
  (overlay as HTMLDialogElement).close();
  overlay.dispatchEvent(new Event('close'));
  expect(overlay).toHaveProperty('open', true);

  finishPost({
    ok: true,
    json: async () => ({ deleted: 3, before_bytes: 4096, after_bytes: 2048, reclaimed_bytes: 2048, reclaim_error: null }),
  } as Response);
  await screen.findByText(t('compact.deleted', { deleted: 3, bytes: '2.0 KB' }));
  await waitFor(() => expect(overlay).toHaveProperty('open', false));
});

it('marks inferred phases as estimates and admits when time left is unknown', async () => {
  let finishPost!: (value: Response) => void;
  const post = new Promise<Response>((resolve) => { finishPost = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === 'POST') return post;
    const body = path.endsWith('/progress')
      ? { active: false }
      : path.includes('/progress/')
        ? progressSnapshot(path, { phase: 'vacuuming', estimated: true, eta_seconds: null })
        : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets };
    return { ok: true, json: async () => body } as Response;
  }));

  const user = userEvent.setup();
  render(<ProjectCompactSection />);
  await screen.findByText(t('compact.onlyVacuum'));
  await user.click(screen.getByRole('button', { name: t('compact.onlyVacuum') }));

  const overlay = await screen.findByRole('dialog', { name: t('compact.progressTitle') });
  expect(await within(overlay).findByText(t('compact.phase.vacuuming'))).toBeTruthy();
  expect(within(overlay).queryByRole('progressbar')).toBeNull();
  expect(within(overlay).getByText(t('compact.estimate'))).toBeTruthy();
  expect(within(overlay).getByText(t('compact.remainingUnknown'), { exact: false })).toBeTruthy();
  expect(within(overlay).getByText(t('compact.longStep'))).toBeTruthy();

  finishPost({
    ok: true,
    json: async () => ({ deleted: 0, before_bytes: 4096, after_bytes: 2048, reclaimed_bytes: 2048, reclaim_error: null }),
  } as Response);
  await screen.findByText(t('compact.compacted', { deleted: 0, bytes: '2.0 KB' }));
});

it('reattaches to a cleanup that was already running and releases when it ends', async () => {
  let finished = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    const body = path.endsWith('/progress')
      ? progressSnapshot('/running-op')
      : path.includes('/progress/')
        ? progressSnapshot(path, finished ? { active: false, phase: 'done', percent: 100 } : {})
        : { db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets };
    return { ok: true, json: async () => body } as Response;
  }));

  render(<ProjectCompactSection />);
  const overlay = await screen.findByRole('dialog', { name: t('compact.progressTitle') });
  await waitFor(() => expect(overlay).toHaveProperty('open', true));
  expect(screen.getByRole('button', { name: t('compact.working') })).toHaveProperty('disabled', true);

  finished = true;
  await waitFor(() => expect(overlay).toHaveProperty('open', false), { timeout: 3000 });
  expect(screen.getByRole('button', { name: t('compact.delete') })).toBeTruthy();
});

it('lets go of a followed cleanup the engine no longer knows about', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path.endsWith('/progress')) {
      return { ok: true, json: async () => progressSnapshot('/lost-op') } as Response;
    }
    if (path.includes('/progress/')) {
      return { ok: false, status: 404, statusText: 'Not Found', json: async () => ({ detail: 'compaction not found' }) } as Response;
    }
    return { ok: true, json: async () => ({ db_bytes: 4096, reclaimable_bytes: 0, total_flows: 5, sites: targets }) } as Response;
  }));

  render(<ProjectCompactSection />);
  expect(await screen.findByRole('button', { name: t('compact.working') })).toBeTruthy();
  await waitFor(
    () => expect(screen.getByRole('button', { name: t('compact.delete') })).toBeTruthy(),
    { timeout: 4000 },
  );
  expect(screen.getByRole('alert').textContent).toBe(t('compact.phase.failed'));
});
