/** Decoder + Diff tabs rendered against a mocked engine. */
import { Activity } from 'react';
import {act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithI18n as render, t } from '../test-utils';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { DecoderTab } from './DecoderTab';
import { resetDecoderTabs } from './decoderStore';
import { DiffTab } from './DiffTab';

let decodeCalls: { value: string; steps: { codec: string; direction: string }[] }[] =
  [];
let failNext = false;

function jsonResponse(body: unknown, ok = true) {
  return {
    ok,
    status: ok ? 200 : 400,
    statusText: ok ? 'OK' : 'Bad Request',
    json: async () => body,
  } as Response;
}

beforeEach(() => {
  decodeCalls = [];
  failNext = false;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;

      if (url.endsWith('/api/codecs')) {
        return jsonResponse({
          codecs: ['base64', 'hex', 'url'],
          hashes: ['sha256'],
        });
      }
      if (url.endsWith('/api/decode')) {
        decodeCalls.push(body);
        if (failNext) return jsonResponse({ detail: 'invalid base64' }, false);
        // Simulate the engine: each step uppercases, so output is observable.
        let current = body.value;
        const steps = body.steps.map(
          (s: { codec: string; direction: string }) => {
            current = `${s.codec}:${s.direction}(${current})`;
            return { ...s, value: current };
          },
        );
        return jsonResponse({ input: body.value, steps, output: current });
      }
      return jsonResponse({});
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('DecoderTab', () => {
  // Decoder tabs are held in a store that outlives the component.
  beforeEach(() => resetDecoderTabs());

  it('starts with no chain steps', async () => {
    render(<DecoderTab />);
    expect(await screen.findByText(t('decoder.chainSteps', { count: 0 }))).toBeTruthy();
  });

  it('adds a step and shows its output', async () => {
    const user = userEvent.setup();
    render(<DecoderTab />);
    await user.type(screen.getByLabelText(t('decoder.inputLabel')), 'aGk=');
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));

    await waitFor(() =>
      // The value also appears in the result pane, so look at the step.
      expect(document.querySelector('.chain-output')?.textContent).toMatch(
        /base64:decode\(aGk=\)/,
      ),
    );
    expect(decodeCalls.at(-1)?.steps).toEqual([
      { codec: 'base64', direction: 'decode' },
    ]);
  });

  it('chains multiple steps in order', async () => {
    const user = userEvent.setup();
    render(<DecoderTab />);
    await user.type(screen.getByLabelText(t('decoder.inputLabel')), 'x');
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));
    await user.selectOptions(screen.getByLabelText(t('decoder.codec', { index: 2 })), 'url');

    await waitFor(() =>
      expect(
        document.querySelectorAll('.chain-output')[1]?.textContent,
      ).toMatch(/url:decode\(base64:decode\(x\)\)/),
    );
  });

  it('switches a step to encode', async () => {
    const user = userEvent.setup();
    render(<DecoderTab />);
    await user.type(screen.getByLabelText(t('decoder.inputLabel')), 'x');
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));
    await user.selectOptions(screen.getByLabelText(t('decoder.direction', { index: 1 })), 'encode');
    await waitFor(() =>
      expect(document.querySelector('.chain-output')?.textContent).toMatch(
        /base64:encode\(x\)/,
      ),
    );
  });

  it('removes a step', async () => {
    const user = userEvent.setup();
    render(<DecoderTab />);
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));
    await screen.findByText(t('decoder.chainSteps', { count: 1 }));
    await user.click(screen.getByLabelText(t('decoder.removeStep', { index: 1 })));
    expect(await screen.findByText(t('decoder.chainSteps', { count: 0 }))).toBeTruthy();
  });

  it('surfaces engine errors', async () => {
    const user = userEvent.setup();
    render(<DecoderTab />);
    failNext = true;
    await user.click(screen.getByRole('button', { name: t('decoder.addStep') }));
    // The engine's reason, not a bare status code: 'invalid base64' tells
    // the user what to fix, '400' does not.
    expect(await screen.findByText(/invalid base64/)).toBeTruthy();
  });
});

describe('DiffTab', () => {
  it('renders a diff with change counts', async () => {
    const user = userEvent.setup();
    render(<DiffTab />);
    await user.type(screen.getByLabelText(t('diff.left')), 'the quick');
    await user.type(screen.getByLabelText(t('diff.right')), 'the slow extra');
    await user.click(screen.getByRole('button', { name: t('diff.compare') }));

    const diff = await screen.findByTestId('diff');
    expect(diff.textContent).toContain('quick\u2192slow extra');
    expect(screen.getByText(t('diff.summary', { added: 2, removed: 1, percent: '40.0' }))).toBeTruthy();
  });

  it('marks insertions and replacements with classes', async () => {
    const user = userEvent.setup();
    render(<DiffTab />);
    await user.type(screen.getByLabelText(t('diff.left')), 'a b');
    await user.type(screen.getByLabelText(t('diff.right')), 'x b c');
    await user.click(screen.getByRole('button', { name: t('diff.compare') }));
    await screen.findByTestId('diff');
    expect(document.querySelectorAll('.diff-replace')).toHaveLength(1);
    expect(document.querySelectorAll('.diff-insert')).toHaveLength(1);
  });

  it('shows a long unchanged stretch shortened, with its length', async () => {
    const user = userEvent.setup();
    render(<DiffTab />);
    const middle = 'x'.repeat(10_000);
    fireEvent.change(screen.getByLabelText(t('diff.left')), { target: { value: `a${middle}b` } });
    fireEvent.change(screen.getByLabelText(t('diff.right')), { target: { value: `c${middle}d` } });
    await user.selectOptions(screen.getByLabelText(t('diff.mode')), 'byte');
    await user.click(screen.getByRole('button', { name: t('diff.compare') }));
    const diff = await screen.findByTestId('diff');
    expect(diff.textContent).toContain(t('diff.omitted', { count: (8_000).toLocaleString() }));
    expect(diff.textContent!.length).toBeLessThan(3_000);
  });

  it('ends the busy state when the tab is left mid-comparison', async () => {
    const tab = (visible: boolean) => <Activity mode={visible ? 'visible' : 'hidden'}><DiffTab /></Activity>;
    const { rerender } = render(tab(true));
    fireEvent.change(screen.getByLabelText(t('diff.left')), { target: { value: 'a b' } });
    fireEvent.change(screen.getByLabelText(t('diff.right')), { target: { value: 'a c' } });
    // Leave the tab before the comparison reports; leaving stops it.
    act(() => {
      fireEvent.click(screen.getByRole('button', { name: t('diff.compare') }));
      rerender(tab(false));
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    act(() => rerender(tab(true)));
    expect(screen.queryByText(t('diff.comparing'))).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: t('diff.compare') }));
    expect(await screen.findByTestId('diff')).toBeTruthy();
  });

  it('refuses texts too large to compare before starting', async () => {
    const user = userEvent.setup();
    render(<DiffTab />);
    fireEvent.change(screen.getByLabelText(t('diff.left')), { target: { value: 'x'.repeat(20_000_001) } });
    await user.click(screen.getByRole('button', { name: t('diff.compare') }));
    expect(await screen.findByText(t('diff.tooLarge', { limit: (20_000_000).toLocaleString() }))).toBeTruthy();
    expect(screen.queryByTestId('diff')).toBeNull();
  });

  it('compares bytes locally and shows them without added spaces', async () => {
    const user = userEvent.setup();
    render(<DiffTab />);
    await user.selectOptions(screen.getByLabelText(t('diff.mode')), 'byte');
    await user.type(screen.getByLabelText(t('diff.left')), 'abc');
    await user.type(screen.getByLabelText(t('diff.right')), 'abd');
    await user.click(screen.getByRole('button', { name: t('diff.compare') }));
    const diff = await screen.findByTestId('diff');
    expect(diff.textContent).toBe('abc\u2192d');
    // The engine is not involved: a large comparison cannot stall the proxy.
    const calls = (globalThis.fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls;
    expect(calls.some(([input]) => String(input).includes('/api/compare'))).toBe(false);
  });
});
