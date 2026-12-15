import { cleanup, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { renderWithI18n as render, t } from '../test-utils';
import { TemporaryProjectDialog } from './TemporaryProjectDialog';

afterEach(cleanup);

it('keeps the name and leaves the project open after a failed save', async () => {
  const onSave = vi.fn<(name: string) => Promise<void>>()
    .mockRejectedValueOnce(new Error('duplicate name')).mockResolvedValueOnce(undefined);
  const onDecision = vi.fn();
  render(<TemporaryProjectDialog action="switch" onSave={onSave} onDecision={onDecision} />);
  const user = userEvent.setup();
  const name = screen.getByRole<HTMLInputElement>('textbox', { name: t('startup.name') });
  const save = screen.getByRole<HTMLButtonElement>('button', { name: t('project.saveAndSwitch') });
  expect(save.disabled).toBe(true);

  await user.type(name, '  Sample project  ');
  await user.click(save);
  expect(onSave).toHaveBeenCalledWith('Sample project');
  expect((await screen.findByRole('alert')).textContent).toContain('duplicate name');
  expect(onDecision).not.toHaveBeenCalled();
  expect(name.value).toBe('  Sample project  ');

  await user.click(save);
  expect(onDecision).toHaveBeenCalledWith('saved');
});

it('discards only when the user chooses to close without saving', async () => {
  const onSave = vi.fn();
  const onDecision = vi.fn();
  render(<TemporaryProjectDialog action="close" onSave={onSave} onDecision={onDecision} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: t('shutdown.discard') }));
  expect(onDecision).toHaveBeenCalledWith('discard');
  expect(onSave).not.toHaveBeenCalled();
});
