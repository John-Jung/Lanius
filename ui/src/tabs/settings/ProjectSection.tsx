/** Saving and restoring complete projects or capture-free project settings. */

import { useState } from 'react';
import {
  exportProject,
  getLockdown,
  importProjectFile,
  downloadProjectBackup,
  restartProjectEngine,
  isDesktop,
  saveDesktopProjectFile,
} from '../../api/client';
import { notifyLockdownChanged } from '../../lockdownEvents';
import { resetUpdates } from '../../updates';
import { flushAutosaves, replaceWorkspace } from '../autosave';
import type { Project } from '../../projects';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { Spinner } from '../../components/Spinner';
import { useToast } from '../../components/Toast';
import {
  applySettingsImport,
  inspectSettingsFile,
  settingsImportConfirmation,
  settingsImportError,
  settingsImportSuccess,
  type SettingsImportCandidate,
} from '../../settingsImport';
import {
  msg,
  rawMsg,
  renderMessage,
  useI18n,
  type Message,
} from '../../i18n';

interface ProjectSectionProps {
  project?: Project | null;
  onSaveProject?: () => void;
  onSwitchProject?: () => Promise<void>;
  switchingProject?: boolean;
  switchError?: string | null;
  onProjectImported?: () => void;
}

/** Export and import, plus a reminder that work is saved as you go. */
export function ProjectSection({ project, onSaveProject, onSwitchProject, switchingProject = false, switchError, onProjectImported }: ProjectSectionProps = {}) {
  const { t } = useI18n();
  const { showToast } = useToast();
  const [busy, setBusy] = useState(false);
  const [activeExport, setActiveExport] = useState<'database' | 'json' | 'settings' | null>(null);
  const [note, setNote] = useState<Message | null>(null);
  const [error, setError] = useState<Message | null>(null);
  const [switchOpen, setSwitchOpen] = useState(false);
  const [importFile, setImportFile] = useState<File | null>(null);
  const [settingsImport, setSettingsImport] = useState<SettingsImportCandidate | null>(null);

  const download = async (includeFlows: boolean, database = false) => {
    setActiveExport(database ? 'database' : includeFlows ? 'json' : 'settings');
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      await flushAutosaves();
      const stamp = new Date().toISOString().slice(0, 10);
      const filename = database
        ? 'lanius-project.sqlite'
        : includeFlows
          ? `lanius-${stamp}.lanius.json`
          : `lanius-settings-${stamp}.lanius.json`;
      if (isDesktop()) {
        const path = await saveDesktopProjectFile(
          database ? 'database' : 'json', includeFlows, filename,
          t(database ? 'project.backupDatabase' : includeFlows ? 'project.export' : 'project.exportSettings'),
        );
        if (path) {
          setNote(msg('project.savedFile', { path }));
          showToast({ message: `${t('project.section')}: ${t('project.savedFile', { path })}`, tone: 'success', category: 'project' });
        }
        return;
      }
      const blob = database ? await downloadProjectBackup()
        : new Blob([JSON.stringify(await exportProject(includeFlows), null, 2)], {
          type: 'application/json',
        });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      link.click();
      showToast({ message: t('toast.exportReady', { filename }), tone: 'success', category: 'project' });
      // Revoking immediately can cancel the download in some browsers.
      setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (err) {
      setError(rawMsg((err as Error).message));
    } finally {
      setActiveExport(null);
      setBusy(false);
    }
  };

  const upload = async (file: File, settingsOnly = false) => {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      const imported = settingsOnly
        ? await applySettingsImport(file)
        : { result: await replaceWorkspace(() => importProjectFile(file)), warning: '' };
      const result = imported.result;
      onProjectImported?.();
      const success = settingsOnly ? settingsImportSuccess(result, t) : '';
      setNote(settingsOnly
        ? rawMsg(success)
        : msg('project.imported', {
            flows: String(result.flows ?? 0),
            scope: String(result.scope ?? 0),
          }));
      if (result.warnings?.length) setError(rawMsg(result.warnings.join('; ')));
      let warning = imported.warning;
      if (!settingsOnly) {
        warning = result.warnings?.join('; ') ?? '';
        try {
          const lockdown = await getLockdown();
          if (lockdown.effective) resetUpdates();
          if (lockdown.project_enabled) await restartProjectEngine();
        } catch (err) {
          const detail = String(err instanceof Error ? err.message : err);
          warning = [warning, detail].filter(Boolean).join('; ');
          setError(rawMsg(warning));
        } finally {
          notifyLockdownChanged();
        }
      }
      const message = settingsOnly
        ? success
        : t('toast.importCompleted', { flows: result.flows ?? 0, scope: result.scope ?? 0 });
      showToast({ message: warning ? `${message} ${warning}` : message, tone: warning ? 'info' : 'success', category: 'project' });
    } catch (err) {
      setError(msg(settingsOnly ? 'project.settingsImportFailed' : 'project.importFailed', {
        message: (err as Error).message,
      }));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section>
      <h3>{t('project.section')}</h3>
      <p className="muted">{t(project?.temporary ? 'project.temporaryHelp' : 'project.help')}</p>

      {project && onSwitchProject && (
        <div className="project-current">
          <span>
            {t('project.current')}: <strong>{project.id === 'legacy'
              ? t('startup.legacyName')
              : project.temporary ? t('startup.tempName') : project.name}</strong>
          </span>
          {project.temporary && onSaveProject && <button type="button" className="primary"
            disabled={busy || switchingProject} onClick={onSaveProject}>
            {t('project.saveTemporary')}
          </button>}
          <button
            type="button"
            disabled={busy || switchingProject}
            onClick={() => {
              if (project.temporary) void onSwitchProject();
              else setSwitchOpen(true);
            }}
          >
            {t('startup.switch')}
          </button>
        </div>
      )}
      {switchError && <div className="banner error" role="alert">{switchError}</div>}

      <p className="muted">{t('project.fileHelp')}</p>
      <div className="project-actions">
        <button type="button" disabled={busy} aria-busy={activeExport === 'database'} aria-label={t('project.backupDatabase')} onClick={() => void download(true, true)}>
          {activeExport === 'database' && <Spinner label={t('project.working')} />}
          {t('project.backupDatabase')}
        </button>
        <button type="button" disabled={busy} aria-busy={activeExport === 'json'} aria-label={t('project.export')} onClick={() => void download(true)}>
          {activeExport === 'json' && <Spinner label={t('project.working')} />}
          {t('project.export')}
        </button>
        <button type="button" disabled={busy} aria-busy={activeExport === 'settings'} aria-label={t('project.exportSettings')} onClick={() => void download(false)}>
          {activeExport === 'settings' && <Spinner label={t('project.working')} />}
          {t('project.exportSettings')}
        </button>
        <label className="import-button">
          {t('project.import')}
          <input
            type="file"
            accept=".json,.sqlite,.sqlite3,.db,application/json,application/x-sqlite3"
            aria-label={t('project.import')}
            disabled={busy}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) setImportFile(file);
              event.target.value = '';
            }}
          />
        </label>
        <label className="import-button">
          {t('project.importSettings')}
          <input
            type="file"
            accept=".json,application/json"
            aria-label={t('project.importSettings')}
            disabled={busy}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) {
                void inspectSettingsFile(file)
                  .then(setSettingsImport)
                  .catch((err: unknown) => setError(rawMsg(settingsImportError(err, t))));
              }
              event.target.value = '';
            }}
          />
        </label>
      </div>

      {busy && activeExport === null && <p className="project-file-progress"><Spinner label={t('project.working')} />{t('project.working')}</p>}
      {note && <p className="muted">{renderMessage(note, t)}</p>}
      {error && <div className="banner error">{renderMessage(error, t)}</div>}
      <ConfirmDialog
        open={switchOpen}
        title={t('startup.switch')}
        message={t('project.confirmSwitch')}
        confirmLabel={t('startup.switch')}
        onCancel={() => setSwitchOpen(false)}
        onConfirm={() => {
          setSwitchOpen(false);
          void onSwitchProject?.();
        }}
      />
      <ConfirmDialog
        open={settingsImport !== null}
        title={t('project.importSettings')}
        message={settingsImport ? settingsImportConfirmation(settingsImport, t) : ''}
        confirmLabel={t('project.importSettings')}
        onCancel={() => setSettingsImport(null)}
        onConfirm={() => {
          if (settingsImport) void upload(settingsImport.file, true);
          setSettingsImport(null);
        }}
      />
      <ConfirmDialog
        open={importFile !== null}
        title={t('project.import')}
        message={t('project.confirmImport')}
        confirmLabel={t('project.import')}
        onCancel={() => setImportFile(null)}
        onConfirm={() => {
          if (importFile) void upload(importFile);
          setImportFile(null);
        }}
      />
    </section>
  );
}
