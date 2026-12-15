/** Autosave for the tab stores.
 *
 * Replay and Decoder tabs lived only in the browser, so closing Lanius
 * threw away whatever you had open. They are written to the engine as you
 * work, debounced so typing does not mean a request per keystroke.
 */

import { getWorkspace, putWorkspace } from '../api/client';

const SAVE_DELAY_MS = 800;
const LOAD_RETRY_MAX_MS = 10_000;
/** Fired when a workspace write fails, so the app can say tabs are unsaved. */
export const AUTOSAVE_FAILED = 'lanius:autosave-failed';
interface AutosaveControl {
  flush: () => Promise<void>;
  suspend: () => void;
  settle: () => Promise<void>;
  reload: () => Promise<void>;
  resume: () => void;
}
const controls = new Set<AutosaveControl>();
let workspaceReplacement: Promise<unknown> | null = null;

/** Finish pending writes before switching projects or closing the app. */
export async function flushAutosaves(): Promise<void> {
  // Closing during an import must save the imported tabs, never the old ones.
  await workspaceReplacement?.catch(() => undefined);
  await Promise.all([...controls].map((control) => control.flush()));
}

/** Prevent queued edits from reaching the next project when this one is discarded. */
export async function discardWorkspaceEdits(close: () => Promise<void>): Promise<void> {
  await workspaceReplacement?.catch(() => undefined);
  const active = [...controls];
  active.forEach((control) => control.suspend());
  try {
    await Promise.all(active.map((control) => control.settle()));
    await close();
  } catch (err) {
    active.forEach((control) => control.resume());
    throw err;
  }
}

/** Drain old writes before replacing the DB, then restore the new tab state. */
export async function replaceWorkspace<T>(replace: () => Promise<T>): Promise<T> {
  if (workspaceReplacement) throw new Error('A workspace import is already in progress');
  const active = [...controls];
  active.forEach((control) => control.suspend());
  const operation = (async () => {
    try {
      await Promise.all(active.map((control) => control.settle()));
      const result = await replace();
      await Promise.all(active.map((control) => control.reload()));
      return result;
    } finally {
      active.forEach((control) => control.resume());
    }
  })();
  workspaceReplacement = operation;
  try {
    return await operation;
  } finally {
    workspaceReplacement = null;
  }
}

/** Wire a store up to the workspace.
 *
 * Returns a disposer. Loading happens once; saving is debounced and skips
 * the load itself, so opening the app does not immediately write back
 * what it just read.
 */
export function autosave<T>(
  key: string,
  subscribe: (listener: (value: T) => void) => () => void,
  restore: (value: T) => void,
  legacyKey?: string,
  reset?: () => void,
  mergeDuringInitialLoad?: (saved: T, changed: T) => T,
): () => void {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let loaded = false;
  let disposed = false;
  let suspended = false;
  let latest: T | undefined;
  let changedBeforeLoad: T | undefined;
  let sawInitialEmission = false;
  let inFlight: Promise<void> = Promise.resolve();
  // Whether the saved state was ever read. Until it has been, nothing may be
  // written: the store holds defaults, and saving them would replace the tabs
  // the engine still has.
  let everLoaded = false;
  let initialLoad: Promise<void> | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let retryAttempt = 0;

  const load = async (resetMissing: boolean) => {
    loaded = false;
    let saved = await getWorkspace<T>(key);
    if (saved.value == null && legacyKey) saved = await getWorkspace<T>(legacyKey);
    if (disposed) return;
    const value = saved.value != null
      ? !resetMissing && changedBeforeLoad !== undefined && mergeDuringInitialLoad
        ? mergeDuringInitialLoad(saved.value, changedBeforeLoad)
        : saved.value
      : null;
    if (value != null) restore(value);
    else if (resetMissing) reset?.();
    loaded = true;
    everLoaded = true;
    // An action made while the initial GET was pending still needs saving.
    if (!resetMissing && changedBeforeLoad !== undefined && (value == null || mergeDuringInitialLoad)) {
      latest = value ?? changedBeforeLoad;
      if (!suspended) schedule(latest);
      changedBeforeLoad = undefined;
    }
  };
  // One initial read at a time, shared by the retry timer and a flush.
  const loadInitial = (): Promise<void> => {
    initialLoad ??= load(false).finally(() => { initialLoad = null; });
    return initialLoad;
  };
  // The engine may not answer yet when the UI starts. Keep trying in the
  // background; edits made meanwhile are merged once the read succeeds.
  const retryInitialLoad = () => {
    if (disposed || everLoaded) return;
    const delay = Math.min(1000 * 2 ** retryAttempt, LOAD_RETRY_MAX_MS);
    retryAttempt += 1;
    retryTimer = setTimeout(() => {
      retryTimer = undefined;
      if (disposed || everLoaded) return;
      // An import replaces the workspace and reloads it itself.
      if (suspended) { retryInitialLoad(); return; }
      loadInitial().catch(retryInitialLoad);
    }, delay);
  };
  const loadPromise = loadInitial().catch(retryInitialLoad);

  // What was last written. Stores emit on every change, including ones
  // that leave the saved shape identical, and the payload can be hundreds
  // of kilobytes when a response body is large.
  let lastSent: string | undefined;

  const save = (value: T): Promise<void> => {
    const encoded = JSON.stringify(value);
    if (encoded === lastSent) return inFlight;
    lastSent = encoded;
    // Keep writes ordered; an earlier slow request must not overwrite the
    // final tab state when the user switches projects.
    inFlight = inFlight
      .catch(() => undefined)
      .then(() => putWorkspace(key, value).then(() => undefined))
      .catch((err: unknown) => {
        if (lastSent === encoded) lastSent = undefined;
        throw err;
      });
    return inFlight;
  };

  const flush = async () => {
    await loadPromise;
    // A failed refresh after a successful import must not write stale tabs.
    // Retry restoration before allowing a later close or project switch.
    if (!loaded) {
      if (everLoaded) await reload();
      // Never read: merge rather than reset, and give up (throw) instead of
      // writing defaults over the saved tabs.
      else await loadInitial();
    }
    if (timer) clearTimeout(timer);
    timer = undefined;
    if (latest !== undefined) await save(latest);
    else await inFlight;
  };

  const schedule = (value: T) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = undefined;
      void save(value).catch(() => {
        if (!disposed) window.dispatchEvent(new Event(AUTOSAVE_FAILED));
      });
    }, SAVE_DELAY_MS);
  };
  const reload = async () => {
    latest = undefined;
    lastSent = undefined;
    await load(true);
  };
  const control: AutosaveControl = {
    flush,
    suspend: () => {
      suspended = true;
      if (timer) clearTimeout(timer);
      timer = undefined;
    },
    settle: async () => {
      await loadPromise;
      await inFlight.catch(() => undefined);
    },
    reload,
    resume: () => {
      suspended = false;
      if (loaded && latest !== undefined) schedule(latest);
    },
  };
  controls.add(control);

  const unsubscribe = subscribe((value) => {
    // Ignore the notification the subscription itself fires, and anything
    // before the saved state has been read, which would overwrite it.
    if (!loaded) {
      // A store's first synchronous subscription emission is its baseline.
      // Later changes are user actions and must survive a slow initial GET.
      if (sawInitialEmission) changedBeforeLoad = value;
      sawInitialEmission = true;
      return;
    }
    latest = value;
    if (!suspended) schedule(value);
  });

  return () => {
    disposed = true;
    if (timer) clearTimeout(timer);
    if (retryTimer) clearTimeout(retryTimer);
    controls.delete(control);
    unsubscribe();
  };
}
