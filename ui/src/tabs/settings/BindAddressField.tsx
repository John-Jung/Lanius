/** Bind-address picker shared by the proxy listener and remote MCP settings. */

import type { BindAddress } from '../../api/types';
import { useI18n } from '../../i18n';
import { UndoableInput } from '../../components/UndoableText';

export const LOOPBACK = '127.0.0.1';
export const ALL_INTERFACES = '0.0.0.0';
const OTHER_HOST = '\u0000other\u0000';

export function isLoopback(host: string): boolean {
  return host === 'localhost' || host === '::1' || host.startsWith('127.');
}

/** What the engine offers, or the two that always make sense. */
export function bindChoices(addresses: BindAddress[] | undefined): BindAddress[] {
  return addresses && addresses.length > 0
    ? addresses
    : [
        { host: LOOPBACK, label: LOOPBACK },
        { host: ALL_INTERFACES, label: ALL_INTERFACES },
      ];
}

interface Props {
  id: string;
  label: string;
  value: string;
  addresses: BindAddress[];
  disabled?: boolean;
  onChange: (host: string) => void;
}

export function BindAddressField({ id, label, value, addresses, disabled, onChange }: Props) {
  const { t } = useI18n();
  const known = addresses.some((entry) => entry.host === value);
  return (
    <>
      <div className="settings-row">
        <label htmlFor={id}>{label}</label>
        <select
          id={id}
          value={known ? value : OTHER_HOST}
          disabled={disabled}
          onChange={(event) => onChange(
            event.target.value === OTHER_HOST ? '' : event.target.value,
          )}
        >
          {addresses.map((entry) => (
            <option key={entry.host} value={entry.host}>
              {entry.host === LOOPBACK || entry.host === ALL_INTERFACES
                ? `${entry.label} (${entry.host})`
                : entry.host}
            </option>
          ))}
          <option value={OTHER_HOST}>{t('listener.hostOther')}</option>
        </select>
      </div>
      {!known && (
        <div className="settings-row">
          <label htmlFor={`${id}-custom`}>{t('listener.hostOther')}</label>
          <UndoableInput
            id={`${id}-custom`}
            className="mono"
            placeholder={t('listener.hostPlaceholder')}
            value={value}
            disabled={disabled}
            onValueChange={onChange}
          />
        </div>
      )}
    </>
  );
}
