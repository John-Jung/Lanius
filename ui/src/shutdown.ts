/** Native shutdown handshake; the engine stays alive until the UI has saved. */
export const CLOSE_REQUESTED = 'lanius-close-requested';

const SAVE_TIMEOUT_MS = 15_000;

/** Give the user a retry if the engine becomes unresponsive while saving tabs. */
export async function waitForWorkspaceSave(save: Promise<unknown>, timeoutMessage: string): Promise<void> {
  let timeout: number | undefined;
  try {
    await Promise.race([
      save,
      new Promise<never>((_resolve, reject) => {
        timeout = window.setTimeout(() => reject(new Error(timeoutMessage)), SAVE_TIMEOUT_MS);
      }),
    ]);
  } finally {
    window.clearTimeout(timeout);
  }
}

export function desktopCloseCommand(command: 'close_ready' | 'finish_close' | 'cancel_close' | 'hold_close'): Promise<void> {
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string): Promise<void> };
  }).__TAURI_INTERNALS__;
  return internals.invoke(command);
}
