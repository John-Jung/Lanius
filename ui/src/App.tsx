import { Activity, useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState, type DragEvent } from "react";
import { answerUiRequest, captureWindowPng, captureWindowToClipboard, getInterceptState, getLockdown, getRun, getScannerState, isDesktop, putWorkspace } from "./api/client";
import { LOCKDOWN_BLOCKED, LOCKDOWN_CHANGED, notifyLockdownChanged } from "./lockdownEvents";
import { RESPONSES_REMOVED } from './api/responseCleanupEvents';
import { connectStream } from "./api/stream";
import type { EngineEvent, UiTab } from "./api/types";
import { ProjectPicker } from "./ProjectPicker";
import { closeProject, currentProject, saveTemporaryProject, type Project } from "./projects";
import {
  DEFAULT_TAB_ORDER,
  loadTabOrder,
  moveTab,
  saveTabOrder,
  type DropSide,
  type Tab,
} from "./tabOrder";

import { DashboardTab } from "./tabs/DashboardTab";
import { ProxyTab, type ProxyNavigationRequest } from "./tabs/ProxyTab";
import { ReplayTabView } from "./tabs/ReplayTab";
import { TargetTab, type TargetSiteRequest } from "./tabs/TargetTab";
import { IssuesTab } from "./tabs/IssuesTab";
import { FuzzerTab } from "./tabs/FuzzerTab";
import { DecoderTab } from "./tabs/DecoderTab";
import { DiffTab } from "./tabs/DiffTab";
import { PluginWorkspaceProvider } from './components/PluginWorkspace';
import { usePluginWorkspace } from './components/pluginViewBridge';
import { PluginsTab } from "./tabs/PluginsTab";
import { LoggerTab } from "./tabs/LoggerTab";
import { SettingsTab } from "./tabs/SettingsTab";
import { DocsTab } from "./tabs/DocsTab";
import { OPEN_DOCS_PAGE } from "./docs/navigation";
import { useT } from "./i18n";
import { AUTOSAVE_FAILED, discardWorkspaceEdits, flushAutosaves } from "./tabs/autosave";
import { startWorkspaceAutosaves } from "./tabs/workspace";
import { clearSelection } from "./tabs/selectionStore";
import {
  getTabs,
  resetTabs,
} from "./tabs/replayStore";
import {
  getDecoderTabs,
  resetDecoderTabs,
} from "./tabs/decoderStore";
import { getFuzzerWorkspace, openFuzzerRun, resetTarget } from "./tabs/fuzzerStore";
import { BusyProvider } from "./components/busy";
import { Spinner, useDelayedBusy } from "./components/Spinner";
import { useToast } from "./components/Toast";
import { useFuzzerCompletionToast } from "./components/useFuzzerCompletionToast";
import { useRequestTransferIndicators } from "./components/useRequestTransferIndicators";
import { DesktopClose } from "./components/DesktopClose";
import { CurrentProjectButton } from "./components/CurrentProjectButton";
import { TemporaryProjectDialog, type TemporaryProjectAction, type TemporaryProjectDecision } from './components/TemporaryProjectDialog';
import { EngineConnectionBanner } from "./components/EngineConnectionBanner";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { AnalyticsConsentPrompt } from './components/AnalyticsConsentPrompt';
import { SettingsFileDropOverlay } from "./components/SettingsFileDrop";
import { useSettingsFileDrop } from "./components/useSettingsFileDrop";
import { useEngineConnection } from "./engineConnection";
import { useShortcut, useShortcuts } from "./useShortcut";
import { waitForWorkspaceSave } from './shutdown';
import { autoCheck, useUpdates } from "./updates";
import {
  analyticsProjectClosed,
  analyticsProjectReady,
  flushAnalytics,
  recordFeatureUsed,
  recordProxyActivity,
} from './analytics';
import {
  applySettingsImport,
  inspectSettingsFile,
  settingsImportConfirmation,
  settingsImportError,
  settingsImportSuccess,
  type SettingsImportCandidate,
} from "./settingsImport";
import "@fontsource-variable/pretendard/dynamic-subset.css";
import "./App.css";
import "./themePresets.css";

export type { Tab } from "./tabOrder";

type UiRequest = Extract<EngineEvent, { type: 'ui.request' }>['data'];

const UI_TAB_VIEWS: Record<UiTab, Tab> = {
  dashboard: 'Dashboard',
  history: 'Proxy',
  intercept: 'Proxy',
  target: 'Target',
  replay: 'Replay',
  fuzzer: 'Fuzzer',
  decoder: 'Decoder',
  diff: 'Diff',
  issues: 'Issues',
  logger: 'Logger',
};

export default function App() {
  const t = useT();
  const desktop = isDesktop();
  const [project, setProject] = useState<Project | null>(null);
  const [checking, setChecking] = useState(desktop);
  const [temporaryAction, setTemporaryAction] = useState<TemporaryProjectAction | null>(null);
  const resolveTemporaryAction = useRef<((decision: TemporaryProjectDecision) => void) | null>(null);
  const { showToast, dismissToast } = useToast();
  const capturingScreenshot = useRef(false);

  const captureScreenshot = useCallback(() => {
    if (capturingScreenshot.current) return;
    capturingScreenshot.current = true;
    dismissToast();

    void (async () => {
      // Let React remove an earlier toast before the snapshot. Timers also run
      // when WebKit pauses animation frames for a window in the background.
      await new Promise<void>((resolve) => window.setTimeout(resolve, 50));
      try {
        await captureWindowToClipboard();
        showToast({ message: t('screenshot.copied'), tone: 'success', category: 'screenshot' });
      } catch (error) {
        console.error('Window capture failed', error);
        showToast({ message: t('screenshot.failed'), tone: 'error' });
      } finally {
        capturingScreenshot.current = false;
      }
    })();
  }, [dismissToast, showToast, t]);
  useShortcut('app.screenshot', captureScreenshot, desktop);

  useEffect(() => {
    const blocked = () => showToast({ message: t('lockdown.blocked'), tone: 'error' });
    window.addEventListener(LOCKDOWN_BLOCKED, blocked);
    return () => window.removeEventListener(LOCKDOWN_BLOCKED, blocked);
  }, [showToast, t]);

  useEffect(() => {
    // One notice per burst: every store retries on its next change.
    const failed = () => showToast({ id: 'autosave-failed', message: t('autosave.failed'), tone: 'error' });
    window.addEventListener(AUTOSAVE_FAILED, failed);
    return () => window.removeEventListener(AUTOSAVE_FAILED, failed);
  }, [showToast, t]);

  useEffect(() => {
    if (!desktop) return;
    void currentProject()
      .then(setProject)
      .catch(() => setProject(null))
      .finally(() => setChecking(false));
  }, [desktop]);

  const askAboutTemporaryProject = (action: TemporaryProjectAction): Promise<TemporaryProjectDecision> => {
    if (resolveTemporaryAction.current) return Promise.resolve('cancel');
    return new Promise((resolve) => {
      resolveTemporaryAction.current = resolve;
      setTemporaryAction(action);
    });
  };

  const finishTemporaryAction = (decision: TemporaryProjectDecision) => {
    const resolve = resolveTemporaryAction.current;
    resolveTemporaryAction.current = null;
    setTemporaryAction(null);
    resolve?.(decision);
  };

  const saveProject = async (name: string) => {
    if (!project?.temporary) throw new Error(t('project.temporaryNotOpen'));
    await waitForWorkspaceSave(flushAutosaves(), t('shutdown.saveTimeout'));
    const saved = await saveTemporaryProject(project.id, name);
    setProject(saved);
    showToast({ message: t('project.temporarySaved', { name: saved.name }), tone: 'success', category: 'project' });
  };

  const leaveProject = async () => {
    const decision = project?.temporary ? await askAboutTemporaryProject('switch') : 'saved';
    if (decision === 'cancel') return;
    if (decision === 'saved') {
      // Persist the editor tabs before stopping the engine. The regular
      // autosave is debounced and may still have a pending write.
      await Promise.all([flushAutosaves(), flushAnalytics()]);
      await Promise.all([
        putWorkspace('replay', getTabs()),
        putWorkspace('decoder', getDecoderTabs()),
        putWorkspace('fuzzer', getFuzzerWorkspace()),
      ]);
      await closeProject();
    } else {
      await discardWorkspaceEdits(closeProject);
    }
    analyticsProjectClosed();
    setProject(null);
    resetTabs();
    resetDecoderTabs();
    resetTarget();
  };

  const content = checking
    ? <div className="project-picker" />
    : desktop && !project
      ? <ProjectPicker onOpen={setProject} />
      : <PluginWorkspaceProvider key={project?.id ?? 'web'}>
          <WorkspaceApp project={project} onLeave={leaveProject}
            onSaveProject={project?.temporary ? () => void askAboutTemporaryProject('save') : undefined} />
        </PluginWorkspaceProvider>;
  return <>
    {content}
    {desktop && <AnalyticsConsentPrompt />}
    {desktop && !checking && <DesktopClose
      confirmTemporary={project?.temporary ? () => askAboutTemporaryProject('close') : undefined}
    />}
    {desktop && <TemporaryProjectDialog action={temporaryAction} onSave={saveProject} onDecision={finishTemporaryAction} />}
  </>;
}

function WorkspaceApp({ project, onLeave, onSaveProject }: {
  project: Project | null;
  onLeave: () => Promise<void>;
  onSaveProject?: () => void;
}) {
  const t = useT();
  const engineConnection = useEngineConnection();
  // Mount a workspace tab on its first visit, then hide it with Activity.
  // React keeps its filters, drafts, selections and scroll position while
  // pausing subscriptions and polling for tabs that are out of view.
  const pluginWorkspace = usePluginWorkspace();
  const [{ tab: builtinTab, visited }, setBuiltinTab] = useReducer(
    (current: { tab: Tab; visited: Set<Tab> }, update: Tab | ((tab: Tab) => Tab)) => {
      const next = typeof update === 'function' ? update(current.tab) : update;
      if (next === current.tab) return current;
      return { tab: next, visited: new Set([...current.visited, next]) };
    },
    { tab: 'Dashboard' as Tab, visited: new Set<Tab>(['Dashboard', 'Proxy']) },
  );
  const tab = pluginWorkspace.active ?? builtinTab;
  const selectPlugin = pluginWorkspace.select;
  const { indicators: transferIndicators, clearIndicator: clearTransferIndicator } =
    useRequestTransferIndicators(tab);
  const setTab = useCallback((next: Tab) => {
    selectPlugin(null);
    if (next === 'Replay' || next === 'Fuzzer') clearTransferIndicator(next);
    setBuiltinTab(next);
    void recordFeatureUsed(next.toLowerCase());
  }, [clearTransferIndicator, selectPlugin]);
  useEffect(() => {
    analyticsProjectReady();
    return analyticsProjectClosed;
  }, [project?.id]);
  useEffect(() => {
    const openDocs = () => setTab('Docs');
    window.addEventListener(OPEN_DOCS_PAGE, openDocs);
    return () => window.removeEventListener(OPEN_DOCS_PAGE, openDocs);
  }, [setTab]);
  const [historyMethodRequest, setHistoryMethodRequest] = useState<ProxyNavigationRequest | null>(null);
  const [targetSiteRequest, setTargetSiteRequest] = useState<TargetSiteRequest | null>(null);
  const targetSiteRequestId = useRef(0);
  const [historyRevision, setHistoryRevision] = useState(0);
  const onProjectImported = useCallback(() => {
    // Hidden Activity tabs have no stream subscription during the import.
    clearSelection();
    setHistoryMethodRequest(null);
    setHistoryRevision((revision) => revision + 1);
  }, []);
  const [tabOrder, setTabOrder] = useState<Tab[]>(loadTabOrder);
  const tabStripRef = useRef<HTMLElement>(null);
  const tabOverflowRef = useRef<HTMLDetailsElement>(null);
  const [tabOverflow, setTabOverflow] = useState(false);
  const [scannerAvailable, setScannerAvailable] = useState(false);
  const [draggedTab, setDraggedTab] = useState<Tab | null>(null);
  const [dropTarget, setDropTarget] = useState<{ tab: Tab; side: DropSide } | null>(null);
  const [busy, setBusy] = useState(false);
  const [settingsImporting, setSettingsImporting] = useState(false);
  // Held back until the wait is long enough to notice, so a tab that
  // loads in a few frames does not flash a spinner.
  const showSpinner = useDelayedBusy(busy || settingsImporting);
  const onBusyChange = useCallback((value: boolean) => setBusy(value), []);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const [switching, setSwitching] = useState(false);
  // Which Settings screen to land on when something sends you there.
  const [settingsGroup, setSettingsGroup] = useState<string | null>(null);
  const consumeSettingsGroup = useCallback(() => setSettingsGroup(null), []);
  const { result: updates } = useUpdates();
  const updateAvailable = updates?.update_available ?? false;
  const [lockdownActive, setLockdownActive] = useState(false);
  const { showToast, dismissToast } = useToast();
  const notifyFuzzerFinished = useFuzzerCompletionToast();
  const [settingsImport, setSettingsImport] = useState<SettingsImportCandidate | null>(null);
  const queueSettingsImport = useCallback((file: File) => {
    void inspectSettingsFile(file)
      .then(setSettingsImport)
      .catch((reason: unknown) => showToast({
        message: settingsImportError(reason, t),
        tone: 'error',
        category: 'project',
      }));
  }, [showToast, t]);
  const settingsDropActive = useSettingsFileDrop(
    queueSettingsImport,
    switching || settingsImporting,
  );

  const importDroppedSettings = async (candidate: SettingsImportCandidate) => {
    setSettingsImporting(true);
    try {
      const { result, warning } = await applySettingsImport(candidate.file);
      onProjectImported();
      const message = settingsImportSuccess(result, t);
      showToast({
        message: warning ? `${message} ${warning}` : message,
        tone: warning ? 'info' : 'success',
        category: 'project',
      });
    } catch (reason) {
      showToast({
        message: settingsImportError(reason, t),
        tone: 'error',
        category: 'project',
      });
    } finally {
      setSettingsImporting(false);
    }
  };

  const refreshScannerAvailability = useCallback(() => {
    void getScannerState()
      .then((state) => {
        const available = state.passive_checks.length > 0 || state.active_checks.length > 0;
        setScannerAvailable(available);
        if (!available) setBuiltinTab((current) => current === 'Issues' ? 'Dashboard' : current);
      })
      .catch(() => {
        setScannerAvailable(false);
        setBuiltinTab((current) => current === 'Issues' ? 'Dashboard' : current);
      });
  }, []);

  useEffect(() => {
    refreshScannerAvailability();
  }, [project?.id, refreshScannerAvailability]);

  // Held requests stall the browser wherever you are working, so the count
  // is kept here rather than in the Proxy tab, whose stream pauses while it
  // is hidden.
  const [heldIds, setHeldIds] = useState<ReadonlySet<string>>(() => new Set());
  const refreshHeld = useCallback(() => {
    void getInterceptState()
      .then((state) => setHeldIds(new Set((state?.paused ?? []).map((item) => item.id))))
      .catch(() => undefined);
  }, []);

  // Plugins with ui.navigate / ui.capture drive the window through the engine.
  // A ref keeps the stream subscription from reconnecting on every render.
  const pluginCapturing = useRef(false);
  const answerPluginUiRequest = useRef<(request: UiRequest) => Promise<void>>(async () => undefined);
  const handlePluginUiRequest = useCallback(async (request: UiRequest) => {
    if (request.action === 'navigate') {
      const view = UI_TAB_VIEWS[request.tab];
      if (!view || (view === 'Issues' && !scannerAvailable)) throw new Error(`tab is not available: ${request.tab}`);
      if (request.tab === 'history' && request.flow) {
        const id = request.flow;
        // Answer only once the exchange is on screen, so a capture that
        // follows does not catch the detail pane while it is loading.
        await new Promise<void>((resolve, reject) => {
          const timer = window.setTimeout(() => reject(new Error(`flow ${id} did not open`)), 10_000);
          setHistoryMethodRequest({
            view: 'history',
            flow: {
              id,
              shown: (error) => {
                window.clearTimeout(timer);
                if (error) reject(new Error(error));
                else resolve();
              },
            },
          });
          setTab(view);
        });
      } else if (request.tab === 'history' || request.tab === 'intercept') {
        setHistoryMethodRequest({ view: request.tab });
      }
      setTab(view);
      await answerUiRequest(request.id, { ok: true });
      return;
    }
    if (pluginCapturing.current) throw new Error(t('screenshot.pluginBusy'));
    pluginCapturing.current = true;
    try {
      dismissToast();
      // Let React commit a navigation or toast removal before the snapshot.
      await new Promise<void>((resolve) => window.setTimeout(resolve, 150));
      const png = await captureWindowPng();
      await answerUiRequest(request.id, png);
      showToast({ message: t('screenshot.pluginCaptured', { plugin: request.plugin }), tone: 'info' });
    } finally {
      pluginCapturing.current = false;
    }
  }, [dismissToast, scannerAvailable, setTab, showToast, t]);
  useLayoutEffect(() => {
    answerPluginUiRequest.current = handlePluginUiRequest;
  }, [handlePluginUiRequest]);

  useEffect(() => connectStream({
    // Events missed while disconnected are recovered from the engine.
    onState: (state) => { if (state === 'open') refreshHeld(); },
    onEvent: (event) => {
      if (event.type === 'flow.request') recordProxyActivity(event.data);
      if (event.type === 'flows.responses_removed') {
        window.dispatchEvent(new Event(RESPONSES_REMOVED));
        return;
      }
      if (event.type === 'lockdown.changed') {
        notifyLockdownChanged();
        return;
      }
      if (event.type === 'intercept.paused') {
        setHeldIds((previous) => previous.has(event.data.id) ? previous : new Set(previous).add(event.data.id));
        return;
      }
      if (event.type === 'intercept.resolved') {
        setHeldIds((previous) => {
          if (!previous.has(event.data.id)) return previous;
          const next = new Set(previous);
          next.delete(event.data.id);
          return next;
        });
        return;
      }
      if (event.type === 'fuzzer.finished') {
        notifyFuzzerFinished(event.data);
        return;
      }
      if (event.type === 'plugins.changed') {
        refreshScannerAvailability();
        return;
      }
      if (event.type === 'ui.request') {
        const request = event.data;
        void answerPluginUiRequest.current(request).catch((reason: unknown) => {
          const error = reason instanceof Error ? reason.message : String(reason);
          void answerUiRequest(request.id, { ok: false, error }).catch(() => undefined);
        });
        return;
      }
      if (event.type === 'engine.egress_pin_blocked') {
        const target = event.data.port === null
          ? event.data.host
          : `${event.data.host}:${event.data.port}`;
        const reason = {
          lockdown: 'egressIp.pinReasonLockdown',
          mismatch: 'egressIp.pinReasonMismatch',
          unverified: 'egressIp.pinReasonUnverified',
        } as const;
        showToast({
          message: t('egressIp.pinBlockedToast', {
            target,
            reason: t(reason[event.data.reason] ?? reason.unverified),
          }),
          tone: 'error',
        });
        return;
      }
      if (event.type !== 'engine.scope_egress_blocked') return;
      const target = event.data.port === null
        ? event.data.host
        : `${event.data.host}:${event.data.port}`;
      showToast({
        message: t('lockdown.scopeEgressBlocked', { target }),
        tone: 'error',
      });
    },
  }), [project?.id, refreshScannerAvailability, refreshHeld, showToast, t, notifyFuzzerFinished]);

  useEffect(() => {
    let live = true;
    const refresh = () => {
      void getLockdown()
        .then((status) => { if (live) setLockdownActive(status.effective); })
        .catch(() => { if (live) setLockdownActive(false); });
    };
    refresh();
    window.addEventListener(LOCKDOWN_CHANGED, refresh);
    return () => {
      live = false;
      window.removeEventListener(LOCKDOWN_CHANGED, refresh);
    };
  }, [project?.id]);

  // A build that is months old looks exactly like a current one, so ask
  // once on startup. Off by one checkbox in Settings, and at most once
  // every six hours.
  useEffect(() => {
    void autoCheck();
  }, []);

  const openUpdates = () => {
    setSettingsGroup("about");
    setTab("Settings");
  };
  const openLockdown = () => {
    setSettingsGroup("security");
    setTab("Settings");
  };
  const openProject = () => {
    setSettingsGroup("project");
    setTab("Settings");
  };
  const visibleTabs = useMemo(
    () => tabOrder.filter((name) => name !== 'Issues' || scannerAvailable),
    [scannerAvailable, tabOrder],
  );
  const tabNotification = heldIds.size > 0 || updateAvailable || transferIndicators.size > 0;
  const tabLabel = (name: Tab) => name === 'Dashboard'
    ? t('dash.title')
    : name === 'Issues'
      ? t('issues.title')
      : name === 'Docs'
        ? t('docs.title')
        : name;
  const measureTabOverflow = useCallback(() => {
    const strip = tabStripRef.current;
    if (strip) setTabOverflow(strip.scrollWidth > strip.clientWidth + 2);
  }, []);
  useLayoutEffect(() => {
    const strip = tabStripRef.current;
    const active = strip?.querySelector<HTMLElement>('.tab.active');
    if (strip && active) {
      const left = active.offsetLeft - strip.offsetLeft;
      const right = left + active.offsetWidth;
      if (left < strip.scrollLeft) strip.scrollLeft = left;
      else if (right > strip.scrollLeft + strip.clientWidth) {
        strip.scrollLeft = right - strip.clientWidth;
      }
    }
    measureTabOverflow();
  }, [tab, visibleTabs, pluginWorkspace.tabs, tabOverflow, measureTabOverflow]);
  useEffect(() => {
    const strip = tabStripRef.current;
    if (!strip) return;
    const observer = typeof ResizeObserver === 'undefined'
      ? null
      : new ResizeObserver(measureTabOverflow);
    observer?.observe(strip);
    window.addEventListener('resize', measureTabOverflow);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measureTabOverflow);
    };
  }, [measureTabOverflow]);
  useEffect(() => {
    const closeOnOutsideClick = (event: PointerEvent) => {
      const menu = tabOverflowRef.current;
      if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) menu.open = false;
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && tabOverflowRef.current?.open) {
        tabOverflowRef.current.open = false;
        tabOverflowRef.current.querySelector('summary')?.focus();
      }
    };
    document.addEventListener('pointerdown', closeOnOutsideClick);
    document.addEventListener('keydown', closeOnEscape);
    return () => {
      document.removeEventListener('pointerdown', closeOnOutsideClick);
      document.removeEventListener('keydown', closeOnEscape);
    };
  }, []);
  const activateBuiltinTab = (name: Tab) => {
    if (name === 'Settings') setSettingsGroup(null);
    setTab(name);
    if (tabOverflowRef.current) tabOverflowRef.current.open = false;
  };
  const activatePluginTab = (key: string) => {
    selectPlugin(key);
    if (tabOverflowRef.current) tabOverflowRef.current.open = false;
  };
  const navigationShortcuts = useMemo<Record<string, () => void>>(
    () => Object.fromEntries(
      DEFAULT_TAB_ORDER.map((name) => [`app.${name.toLowerCase()}`, () => setTab(name)]),
    ),
    [setTab],
  );
  useShortcuts(navigationShortcuts, !switching);

  const dragOverTab = (event: DragEvent<HTMLButtonElement>, target: Tab) => {
    if (!draggedTab || draggedTab === target) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    const bounds = event.currentTarget.getBoundingClientRect();
    const side: DropSide = event.clientX < bounds.left + bounds.width / 2
      ? 'before'
      : 'after';
    setDropTarget({ tab: target, side });
  };

  const dropTab = (event: DragEvent<HTMLButtonElement>, target: Tab) => {
    event.preventDefault();
    if (!draggedTab || draggedTab === target) return;
    const side = dropTarget?.tab === target ? dropTarget.side : 'before';
    setTabOrder((current) => {
      const next = moveTab(current, draggedTab, target, side);
      saveTabOrder(next);
      return next;
    });
    setDraggedTab(null);
    setDropTarget(null);
  };

  const finishDragging = () => {
    setDraggedTab(null);
    setDropTarget(null);
  };

  const switchProject = async () => {
    if (switching) return;
    setSwitching(true);
    setSwitchError(null);
    try {
      await onLeave();
    } catch (err) {
      setSwitchError(String(err));
    } finally {
      setSwitching(false);
    }
  };

  // Persist what you were working on, so closing Lanius does not throw
  // away your open requests.
  useEffect(startWorkspaceAutosaves, []);

  return (
    <div className={[
      'app',
      switching ? 'switching' : '',
      engineConnection.status === 'offline' ? 'engine-unavailable' : '',
    ].filter(Boolean).join(' ')}>
      <SettingsFileDropOverlay active={settingsDropActive} />
      <ConfirmDialog
        open={settingsImport !== null}
        title={t('project.importSettings')}
        message={settingsImport ? settingsImportConfirmation(settingsImport, t) : ''}
        confirmLabel={t('project.importSettings')}
        onCancel={() => setSettingsImport(null)}
        onConfirm={() => {
          const candidate = settingsImport;
          setSettingsImport(null);
          if (candidate) void importDroppedSettings(candidate);
        }}
      />
      <header className="titlebar">
        <button
          type="button"
          className={tab === "Dashboard" ? "brand active" : "brand"}
          onClick={() => setTab("Dashboard")}
          aria-label={t("dash.home")}
        >
          <span className="brand-mark" aria-hidden="true" />
        </button>
        {project && <CurrentProjectButton project={project} onOpen={openProject} onSave={onSaveProject} />}
        <div className="tab-navigation">
          <nav className="tabs" ref={tabStripRef} onScroll={measureTabOverflow} aria-label={t('tabs.all')}>
            {visibleTabs.map((name) => (
              <button
                key={name}
                className={[
                  'tab',
                  name === tab ? 'active' : '',
                  name === draggedTab ? 'dragging' : '',
                  dropTarget?.tab === name ? `drop-${dropTarget.side}` : '',
                ].filter(Boolean).join(' ')}
                draggable
                aria-grabbed={name === draggedTab}
                onDragStart={(event) => {
                  event.dataTransfer.effectAllowed = 'move';
                  event.dataTransfer.setData('text/plain', name);
                  setDraggedTab(name);
                }}
                onDragOver={(event) => dragOverTab(event, name)}
                onDrop={(event) => dropTab(event, name)}
                onDragEnd={finishDragging}
                onClick={() => activateBuiltinTab(name)}
              >
                {tabLabel(name)}
                {name === 'Proxy' && heldIds.size > 0 && (
                  <span className="badge" title={t('proxy.heldBadge', { count: String(heldIds.size) })}
                    aria-label={t('proxy.heldBadge', { count: String(heldIds.size) })}>{heldIds.size}</span>
                )}
                {/* A new build is worth one dot, wherever you are. */}
                {name === "Settings" && updateAvailable && (
                  <span className="tab-dot" aria-label={t("updates.badge")} />
                )}
                {(name === 'Replay' || name === 'Fuzzer') && transferIndicators.has(name) && (
                  <span className="tab-dot" aria-label={t('tabs.newRequest', { tool: name })} />
                )}
              </button>
            ))}
            {pluginWorkspace.tabs.map(({ key, plugin, view }) => <button key={key}
              className={`tab${tab === key ? ' active' : ''}`} title={plugin.package?.name ?? plugin.name}
              onClick={() => activatePluginTab(key)}>{view.title}</button>)}
          </nav>
          {tabOverflow && <details className="tab-overflow" ref={tabOverflowRef}>
            <summary>{t('tabs.all')}{tabNotification && <span className="tab-dot" aria-hidden="true" />}
              <span aria-hidden="true">▾</span></summary>
            <div className="tab-overflow-list">
              {visibleTabs.map((name) => <button key={name} type="button"
                className={tab === name ? 'active' : undefined}
                aria-current={tab === name ? 'page' : undefined}
                onClick={() => activateBuiltinTab(name)}>
                {tabLabel(name)}
                {name === 'Proxy' && heldIds.size > 0 && <span className="badge">{heldIds.size}</span>}
                {name === 'Settings' && updateAvailable && <span className="tab-dot" aria-hidden="true" />}
                {(name === 'Replay' || name === 'Fuzzer') && transferIndicators.has(name) &&
                  <span className="tab-dot" aria-hidden="true" />}
              </button>)}
              {pluginWorkspace.tabs.map(({ key, plugin, view }) => <button key={key} type="button"
                className={tab === key ? 'active' : undefined}
                title={plugin.package?.name ?? plugin.name}
                aria-current={tab === key ? 'page' : undefined}
                onClick={() => activatePluginTab(key)}>{view.title}</button>)}
            </div>
          </details>}
        </div>
        {lockdownActive && (
          <button type="button" className="lockdown-pill" onClick={openLockdown}>
            {t('lockdown.title')}
          </button>
        )}
        {updateAvailable && (
          <button type="button" className="update-pill" onClick={openUpdates}>
            {t("updates.pill")}
          </button>
        )}
        {showSpinner && <Spinner />}
      </header>
      <EngineConnectionBanner />
      <main className="content">
        <BusyProvider onChange={onBusyChange}>
          <Activity mode={tab === "Proxy" ? "visible" : "hidden"}>
            <ProxyTab key={historyRevision} methodFilterRequest={historyMethodRequest} />
          </Activity>
          <Activity mode={tab === "Dashboard" ? "visible" : "hidden"}>
            <DashboardTab
              onOpenTab={(next) => setTab(next as Tab)}
              onOpenHost={(host) => {
                targetSiteRequestId.current += 1;
                setTargetSiteRequest({
                  requestId: targetSiteRequestId.current,
                  host: host.host,
                  scheme: host.scheme,
                  port: host.port,
                });
                setTab('Target');
              }}
              onOpenHistory={() => {
                setHistoryMethodRequest({ view: 'history' });
                setTab('Proxy');
              }}
              onOpenIntercept={() => {
                setHistoryMethodRequest({ view: 'intercept' });
                setTab('Proxy');
              }}
              onOpenSiteMap={() => {
                targetSiteRequestId.current += 1;
                setTargetSiteRequest({ requestId: targetSiteRequestId.current });
                setTab('Target');
              }}
              onOpenFuzzerRun={(id) => {
                setTab('Fuzzer');
                void getRun(id).then(openFuzzerRun).catch(() => undefined);
              }}
              onOpenSettings={(group) => {
                setSettingsGroup(group);
                setTab('Settings');
              }}
              onOpenMethod={(method) => {
                setHistoryMethodRequest({ view: 'history', method });
                setTab('Proxy');
              }}
            />
          </Activity>
          {visited.has('Target') && <Activity mode={tab === 'Target' ? 'visible' : 'hidden'}><TargetTab siteRequest={targetSiteRequest} /></Activity>}
          {visited.has('Issues') && <Activity mode={tab === 'Issues' ? 'visible' : 'hidden'}><IssuesTab /></Activity>}
          {visited.has('Replay') && <Activity mode={tab === 'Replay' ? 'visible' : 'hidden'}><ReplayTabView /></Activity>}
          {visited.has('Fuzzer') && <Activity mode={tab === 'Fuzzer' ? 'visible' : 'hidden'}><FuzzerTab /></Activity>}
          {visited.has('Decoder') && <Activity mode={tab === 'Decoder' ? 'visible' : 'hidden'}><DecoderTab /></Activity>}
          {visited.has('Diff') && <Activity mode={tab === 'Diff' ? 'visible' : 'hidden'}><DiffTab /></Activity>}
          {visited.has('Plugins') && <Activity mode={tab === 'Plugins' ? 'visible' : 'hidden'}><PluginsTab /></Activity>}
          {visited.has('Logger') && <Activity mode={tab === 'Logger' ? 'visible' : 'hidden'}><LoggerTab /></Activity>}
          {visited.has('Settings') && (
            <Activity mode={tab === 'Settings' ? 'visible' : 'hidden'}>
              <SettingsTab
                openGroup={settingsGroup}
                onGroupOpened={consumeSettingsGroup}
                project={project}
                onSaveProject={onSaveProject}
                onSwitchProject={switchProject}
                switchingProject={switching}
                switchError={switchError}
                onProjectImported={onProjectImported}
              />
            </Activity>
          )}
          {visited.has('Docs') && <Activity mode={tab === 'Docs' ? 'visible' : 'hidden'}><DocsTab /></Activity>}
        </BusyProvider>
        {pluginWorkspace.content}
      </main>
    </div>
  );
}
