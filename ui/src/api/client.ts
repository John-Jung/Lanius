/** REST client for the Lanius engine. */

import type {
  BodyDisplaySettings,
  EngineStatus,
  FlowDetail,
  FlowBodyPreviewChunk,
  FlowEdits,
  FlowFilters,
  FlowSummary,
  HistorySortKey,
  ResponsePreview,
  InterceptRules,
  MatchReplaceRule,
  PausedFlow,
  WebSocketInterceptRules,
  WebSocketMessage,
  WebSocketState,
} from './types';
import { notifyLockdownBlocked } from '../lockdownEvents';
import { engineRequestFailed, engineResponded } from '../engineConnection';

/** Engine base URL. The desktop shell can change it while the UI is open. */
export let API_BASE =
  (typeof window !== 'undefined' &&
    (window as { __LANIUS_API__?: string }).__LANIUS_API__) ||
  import.meta.env.VITE_LANIUS_API ||
  'http://127.0.0.1:12954';

/** Per-shell-session capability. Empty only for standalone browser/CLI use. */
export let API_TOKEN =
  (typeof window !== 'undefined' &&
    (window as { __LANIUS_API_TOKEN__?: string }).__LANIUS_API_TOKEN__) ||
  import.meta.env.VITE_LANIUS_API_TOKEN ||
  '';

export function setApiBase(url: string): void {
  API_BASE = url;
}

export function setApiToken(token: string): void {
  API_TOKEN = token;
}

export async function syncApiBaseWithShell(): Promise<void> {
  if (!isDesktop()) return;
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string): Promise<{ api_url: string; api_token?: string }> };
  }).__TAURI_INTERNALS__;
  const info = await internals.invoke('engine_info');
  setApiBase(info.api_url);
  setApiToken(info.api_token ?? '');
}

export async function setDesktopApiPort(port: number): Promise<void> {
  if (!isDesktop()) throw new Error('Desktop shell is unavailable');
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string, args: { port: number }): Promise<{ api_url: string; api_token?: string }> };
  }).__TAURI_INTERNALS__;
  const info = await internals.invoke('set_api_port', { port });
  setApiBase(info.api_url);
  setApiToken(info.api_token ?? '');
}

/** True when running inside the desktop shell. */
export function isDesktop(): boolean {
  return (
    typeof window !== 'undefined' &&
    '__TAURI_INTERNALS__' in (window as unknown as Record<string, unknown>)
  );
}

function authenticatedInit(init?: RequestInit): RequestInit | undefined {
  // Preserve the exact object in browser-development mode. Besides avoiding
  // needless preflights, this keeps simple fetch mocks and CLI use unchanged.
  if (!API_TOKEN) return init;
  const headers = new Headers(init?.headers);
  headers.set('Authorization', `Bearer ${API_TOKEN}`);
  return { ...init, headers };
}

async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  try {
    const response = await fetch(`${API_BASE}${path}`, authenticatedInit(init));
    engineResponded();
    return response;
  } catch (cause) {
    // Cancelling a search is expected and says nothing about engine health.
    if (cause instanceof Error && cause.name === 'AbortError') throw cause;
    throw engineRequestFailed(cause);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, init);
  if (!res.ok) {
    // The engine explains refusals in `detail`: which port was busy, that
    // no browser is installed. Reporting only the status threw that away
    // and left the user with "409 Conflict", or worse "409 undefined"
    // where the runtime has no statusText.
    const detail = await errorDetail(res);
    if (res.status === 423 && detail.startsWith('LOCKDOWN_MODE_BLOCKED')) {
      notifyLockdownBlocked();
      throw new Error('Lockdown Mode blocked external communication');
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

/** The server's explanation, falling back to whatever the status says. */
async function errorDetail(res: Response): Promise<string> {
  try {
    // clone() where available, since the body can only be read once; some
    // environments hand back a plain object without it.
    const source = typeof res.clone === 'function' ? res.clone() : res;
    const body = (await source.json()) as { detail?: unknown };
    if (typeof body?.detail === 'string' && body.detail) return body.detail;
  } catch {
    // Not JSON, or already consumed: fall through to the status.
  }
  return res.statusText ? `${res.status} ${res.statusText}` : `HTTP ${res.status}`;
}

export function buildFlowQuery(filters: FlowFilters, limit = 200, offset = 0, anchor?: number, cursor?: string): string {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) params.set('cursor', cursor);
  else if (offset) params.set('offset', String(offset));
  if (anchor !== undefined) params.set('anchor', String(anchor));
  if (filters.host) params.set('host', filters.host);
  if (filters.method) params.set('method', filters.method);
  if (filters.statusCode !== undefined && !Number.isNaN(filters.statusCode)) {
    params.set('status_code', String(filters.statusCode));
  }
  if (filters.search) {
    params.set('search', filters.search);
    if (filters.searchBodies) params.set('search_bodies', 'true');
  }
  // Repeated rather than joined: the engine reads these as a list, so
  // ?methods=GET&methods=POST is two values and not one called "GET,POST".
  for (const method of filters.methods ?? []) params.append('methods', method);
  for (const cls of filters.statusClasses ?? []) {
    params.append('status_classes', String(cls));
  }
  for (const ext of filters.extensions ?? []) params.append('extensions', ext);
  for (const ext of filters.excludeExtensions ?? []) {
    params.append('exclude_extensions', ext);
  }
  for (const source of filters.excludeSources ?? []) {
    params.append('exclude_sources', source);
  }
  if (filters.inScopeOnly) params.set('in_scope_only', 'true');
  if (filters.bookmarkedOnly) params.set('bookmarked_only', 'true');
  if (filters.annotationColor) params.set('annotation_color', filters.annotationColor);
  return params.toString();
}

export function getStatus(): Promise<EngineStatus> {
  return request<EngineStatus>('/api/status');
}

export async function listFlows(
  filters: FlowFilters = {},
  limit = 200,
): Promise<FlowSummary[]> {
  const data = await request<{ items: FlowSummary[]; count: number }>(
    `/api/flows?${buildFlowQuery(filters, limit)}`,
  );
  // An unexpected shape (an older engine, or a proxy returning something
  // else) must not hand back undefined: callers treat this as a list and
  // would crash on the first .find().
  return data?.items ?? [];
}

export async function listFlowPage(
  filters: FlowFilters = {}, offset = 0, limit = 200, anchor?: number, cursor?: string,
  sortBy: HistorySortKey = 'started_at', sortDesc = true, signal?: AbortSignal,
): Promise<{ items: FlowSummary[]; has_more: boolean; anchor?: number; next_cursor?: string | null }> {
  const params = new URLSearchParams(buildFlowQuery(filters, limit, offset, anchor, cursor));
  if (sortBy !== 'started_at' || !sortDesc) {
    params.set('sort_by', sortBy);
    params.set('sort_desc', String(sortDesc));
  }
  const data = await request<{ items: FlowSummary[]; has_more?: boolean; anchor?: number; next_cursor?: string | null }>(
    `/api/flows?${params}`,
    signal ? { signal } : undefined,
  );
  return { items: data?.items ?? [], has_more: data?.has_more ?? false,
    anchor: data?.anchor, next_cursor: data?.next_cursor };
}

export function getFlow(
  id: string,
  reveal = false,
  charsets: {
    request?: string | null;
    response?: string | null;
    repairResponseMojibake?: boolean;
  } = {},
  signal?: AbortSignal,
): Promise<FlowDetail> {
  const params = new URLSearchParams();
  if (reveal) params.set('reveal', 'true');
  if (charsets.request) params.set('request_charset', charsets.request);
  if (charsets.response) params.set('response_charset', charsets.response);
  if (charsets.repairResponseMojibake) params.set('repair_response_mojibake', 'true');
  const query = params.size ? `?${params}` : '';
  return request<FlowDetail>(`/api/flows/${encodeURIComponent(id)}${query}`, signal ? { signal } : undefined);
}

/** Fetch only the captured request used to seed an editor.  The engine does
 * not select the response BLOB for this endpoint. */
export function getReplayRequest(
  id: string,
  reveal = true,
  requestCharset?: string | null,
): Promise<FlowDetail> {
  const params = new URLSearchParams();
  if (reveal) params.set('reveal', 'true');
  if (requestCharset) params.set('request_charset', requestCharset);
  const query = params.size ? `?${params}` : '';
  return request<FlowDetail>(
    `/api/flows/${encodeURIComponent(id)}/replay-request${query}`,
  );
}

export function getFlowBodyPreview(
  id: string,
  side: 'request' | 'response',
  offset: number,
  charset?: string | null,
  repairMojibake = false,
): Promise<FlowBodyPreviewChunk> {
  const params = new URLSearchParams({ offset: String(offset) });
  if (charset) params.set('charset', charset);
  if (repairMojibake) params.set('repair_mojibake', 'true');
  return request<FlowBodyPreviewChunk>(
    `/api/flows/${encodeURIComponent(id)}/body/${side}/preview?${params}`,
  );
}

/** Read a bounded slice of the BLOB exactly as it is stored. Hex views use
 * this instead of encoding already-decoded UI text back into UTF-8. */
export async function getFlowBodyBytes(
  id: string,
  side: 'request' | 'response',
  offset: number,
  limit: number,
  signal?: AbortSignal,
): Promise<Uint8Array> {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
  const res = await apiFetch(
    `/api/flows/${encodeURIComponent(id)}/body/${side}?${params}`,
    signal ? { signal } : undefined,
  );
  if (!res.ok) throw new Error(await errorDetail(res));
  return new Uint8Array(await res.arrayBuffer());
}

export function patchFlowAnnotation(
  id: string, changes: { bookmarked?: boolean; annotation_color?: import('./types').HistoryColor | null },
): Promise<{ id: string; bookmarked: boolean; annotation_color: import('./types').HistoryColor | null }> {
  return request(`/api/flows/${encodeURIComponent(id)}/annotation`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  });
}

export function getResponsePreview(
  id: string,
  charset?: string | null,
  repairMojibake = false,
  signal?: AbortSignal,
): Promise<ResponsePreview> {
  const params = new URLSearchParams();
  if (charset) params.set('charset', charset);
  if (repairMojibake) params.set('repair_mojibake', 'true');
  const query = params.size ? `?${params}` : '';
  return request<ResponsePreview>(`/api/flows/${encodeURIComponent(id)}/response-preview${query}`, signal ? { signal } : undefined);
}

export function getCapturedStylesheets(id: string, urls: string[], signal: AbortSignal): Promise<Record<string, string>> {
  return request(`/api/flows/${encodeURIComponent(id)}/response-preview/stylesheets`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ urls }),
    signal,
  });
}

export function clearFlows(): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/api/flows', { method: 'DELETE' });
}

/** Remove part of the history: either a set of rows, or the subtree a
 *  site map folder stands for. The engine vacuums afterwards, so the
 *  database file actually gets smaller. */
export function deleteFlows(target: {
  ids?: string[];
  subtrees?: { host: string; port?: number | null; scheme?: string; pathPrefix?: string }[];
  host?: string;
  port?: number | null;
  scheme?: string;
  pathPrefix?: string;
}): Promise<{ deleted: number }> {
  return request<{ deleted: number }>('/api/flows/delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ids: target.ids,
      subtrees: target.subtrees?.map((subtree) => ({
        host: subtree.host,
        port: subtree.port ?? undefined,
        port_is_null: subtree.port === null,
        scheme: subtree.scheme,
        path_prefix: subtree.pathPrefix,
      })),
      host: target.host,
      port: target.port ?? undefined,
      port_is_null: target.port === null,
      scheme: target.scheme,
      path_prefix: target.pathPrefix,
    }),
  });
}

// --- intercept (M2) -------------------------------------------------------

const JSON_HEADERS = { 'Content-Type': 'application/json' };

export function getInterceptState(): Promise<{
  rules: InterceptRules;
  paused: PausedFlow[];
}> {
  return request('/api/intercept');
}

export function patchInterceptRules(
  patch: Partial<InterceptRules>,
): Promise<InterceptRules> {
  return request<InterceptRules>('/api/intercept', {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify(patch),
  });
}

export function forwardFlow(
  id: string,
  edits: FlowEdits = {},
): Promise<{ ok: boolean }> {
  return request(`/api/intercept/${id}/forward`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(edits),
  });
}

export function dropFlow(id: string): Promise<{ ok: boolean }> {
  return request(`/api/intercept/${id}/drop`, { method: 'POST' });
}

export function forwardAll(): Promise<{ forwarded: number }> {
  return request('/api/intercept/forward-all', { method: 'POST' });
}

// --- automatic Match & Replace ------------------------------------------

export async function getMatchReplaceRules(): Promise<MatchReplaceRule[]> {
  const data = await request<{ rules: MatchReplaceRule[] }>('/api/match-replace');
  return data.rules ?? [];
}

export async function putMatchReplaceRules(
  rules: MatchReplaceRule[],
): Promise<MatchReplaceRule[]> {
  const data = await request<{ rules: MatchReplaceRule[] }>('/api/match-replace', {
    method: 'PUT',
    headers: JSON_HEADERS,
    body: JSON.stringify({ rules }),
  });
  return data.rules ?? [];
}

export function previewMatchReplace(
  rules: MatchReplaceRule[],
  phase: MatchReplaceRule['phase'],
  raw: string,
): Promise<{ raw: string }> {
  return request('/api/match-replace/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rules, phase, raw }),
  });
}

// --- body display --------------------------------------------------------

export function getCaptureStorageSettings(): Promise<{ media_body_limit_mb: number }> {
  return request('/api/capture-storage');
}

export function setCaptureStorageSettings(media_body_limit_mb: number): Promise<{ media_body_limit_mb: number }> {
  return request('/api/capture-storage', {
    method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify({ media_body_limit_mb }),
  });
}

export function getBodyDisplaySettings(): Promise<BodyDisplaySettings> {
  return request('/api/body-display');
}

export function setBodyDisplaySettings(
  auto_decompress: boolean,
): Promise<BodyDisplaySettings> {
  return request('/api/body-display', {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ auto_decompress }),
  });
}

// --- WebSocket proxy -----------------------------------------------------

export function getWebSocketState(): Promise<WebSocketState> {
  return request('/api/websockets');
}

export function listWebSocketMessages(before?: number, query = ''): Promise<{
  items: WebSocketMessage[]; has_more: boolean; next_before: number | null;
}> {
  const params = new URLSearchParams({ limit: '200' });
  if (before !== undefined) params.set('before', String(before));
  if (query) params.set('q', query);
  return request(`/api/websockets/messages?${params}`);
}

export function patchWebSocketIntercept(
  patch: Partial<WebSocketInterceptRules>,
): Promise<WebSocketInterceptRules> {
  return request('/api/websockets/intercept', {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify(patch),
  });
}

export function forwardWebSocketMessage(
  id: string,
  content: string,
  encoding: string,
): Promise<{ ok: boolean }> {
  return request(`/api/websockets/${id}/forward`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ content, encoding }),
  });
}

export function dropWebSocketMessage(id: string): Promise<{ ok: boolean }> {
  return request(`/api/websockets/${id}/drop`, { method: 'POST' });
}

export function repeatWebSocketMessage(payload: {
  connection_id: string;
  to_client: boolean;
  content: string;
  encoding: string;
  is_text: boolean;
}): Promise<{ ok: boolean }> {
  return request('/api/websockets/repeat', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
  });
}

export function clearWebSocketMessages(): Promise<{ ok: boolean }> {
  return request('/api/websockets', { method: 'DELETE' });
}

// --- replay (M3) --------------------------------------------------------

export function getHttpProtocol(): Promise<{ mode: import('./types').HttpMode }> {
  return request('/api/http-protocol');
}

export function setHttpProtocol(mode: import('./types').HttpMode): Promise<{ mode: import('./types').HttpMode }> {
  return request('/api/http-protocol', { method: 'PUT', headers: JSON_HEADERS, body: JSON.stringify({ mode }) });
}

export function getReplayBodyHex(payload: {
  headers: [string, string][];
  body: string;
}, signal?: AbortSignal): Promise<{ hex: string }> {
  return request('/api/replay/body-hex', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
    signal,
  });
}

export function sendReplayRequest(payload: {
  http_mode?: import('./types').HttpMode | null;
  http_version?: string;
  url: string;
  method: string;
  headers: [string, string][];
  body: string;
  body_hex?: string;
}, signal?: AbortSignal): Promise<import('../tabs/replayModel').ReplayResponse> {
  // Aborting closes the connection; the engine then cancels the upstream request.
  return request('/api/replay/send', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
    signal,
  });
}

// --- target / scope (M4) --------------------------------------------------

export function getScope(): Promise<import('./types').ScopeState> {
  return request('/api/scope');
}

export function addScopeRule(
  rule: Partial<import('./types').ScopeRule>,
): Promise<import('./types').ScopeRule> {
  return request('/api/scope/rules', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(rule),
  });
}

export function addScopeFromUrl(
  url: string,
  kind: 'include' | 'exclude' = 'include',
  regex = false,
): Promise<import('./types').ScopeRule> {
  return request('/api/scope/from-url', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ url, kind, regex }),
  });
}

export function patchScopeRule(
  id: number,
  patch: Partial<import('./types').ScopeRule>,
): Promise<import('./types').ScopeState> {
  return request(`/api/scope/rules/${id}`, {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify(patch),
  });
}

export function deleteScopeRule(id: number): Promise<{ ok: boolean }> {
  return request(`/api/scope/rules/${id}`, { method: 'DELETE' });
}

export function setRestrictCapture(
  restrict_capture: boolean,
): Promise<import('./types').ScopeState> {
  return request('/api/scope', {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ restrict_capture }),
  });
}

export function getSitemap(
  inScopeOnly = false,
  /** Include each site's paths, so the tree needs one request not one
   * per host. */
  withPaths = false,
): Promise<{ sites: import('./types').Site[] }> {
  return request(
    `/api/sitemap?in_scope_only=${inScopeOnly}&with_paths=${withPaths}`,
  );
}

export function getSitePaths(
  host: string,
  scheme: string,
  port: number | null,
  options: { limit?: number; offset?: number; pathPrefix?: string; inScopeOnly?: boolean } = {},
): Promise<{ items: import('./types').SitePath[]; count: number }> {
  const params = new URLSearchParams({ host, scheme });
  if (port !== null) params.set('port', String(port));
  else params.set('port_is_null', 'true');
  params.set('limit', String(options.limit ?? 200));
  params.set('offset', String(options.offset ?? 0));
  if (options.pathPrefix) params.set('path_prefix', options.pathPrefix);
  if (options.inScopeOnly) params.set('in_scope_only', 'true');
  return request(`/api/sitemap/paths?${params}`);
}

export function getSiteFolders(
  host: string, scheme: string, port: number | null,
  options: { limit?: number; offset?: number; pathPrefix?: string; inScopeOnly?: boolean } = {},
): Promise<{ items: string[]; has_more: boolean }> {
  const params = new URLSearchParams({ host, scheme });
  if (port !== null) params.set('port', String(port));
  else params.set('port_is_null', 'true');
  params.set('limit', String(options.limit ?? 200));
  params.set('offset', String(options.offset ?? 0));
  if (options.pathPrefix) params.set('path_prefix', options.pathPrefix);
  if (options.inScopeOnly) params.set('in_scope_only', 'true');
  return request(`/api/sitemap/folders?${params}`);
}

export function getEndpoints(
  host?: string,
  inScopeOnly = false,
  limit = 200,
  offset = 0,
): Promise<{ items: import('./types').EndpointGroup[]; count: number }> {
  const params = new URLSearchParams({ in_scope_only: String(inScopeOnly) });
  if (host) params.set('host', host);
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  return request(`/api/endpoints?${params}`);
}

export function getEndpointFlows(
  endpoint: import('./types').EndpointGroup,
  inScopeOnly = false,
  limit = 200,
  offset = 0,
): Promise<{ items: import('./types').SitePath[]; count: number }> {
  const params = new URLSearchParams({
    scheme: endpoint.scheme,
    host: endpoint.host,
    method: endpoint.method,
    template: endpoint.template,
    in_scope_only: String(inScopeOnly),
    limit: String(limit),
    offset: String(offset),
  });
  if (endpoint.port !== null) params.set('port', String(endpoint.port));
  return request(`/api/endpoints/flows?${params}`);
}

// --- fuzzer (M5) --------------------------------------------------------

export function getPositions(
  template: string,
): Promise<{ count: number; preview: string }> {
  return request('/api/fuzzer/positions', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ template }),
  });
}

export interface RunConfig {
  http_mode?: import('./types').HttpMode | null;
  url: string;
  template: string;
  mode: import('./types').RunMode;
  payload_sets: string[][];
  /** Saved sets to use, so a wordlist is not posted with every run. */
  payload_set_ids?: string[];
  concurrency?: number;
  delay?: number;
}

export interface PayloadSetSummary {
  id: string;
  name: string;
  count: number;
  source: string | null;
  created_at: number;
  updated_at: number;
}

export interface WordlistEntry {
  id: string;
  name: string;
  category: string;
  approx_lines: number;
  url: string;
}

export function planRun(config: RunConfig): Promise<{ total: number }> {
  return request('/api/fuzzer/plan', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(config),
  });
}

export function startRun(
  config: RunConfig,
): Promise<import('./types').RunSummary> {
  return request('/api/fuzzer/runs', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(config),
  });
}

export function getRun(id: string): Promise<import('./types').FuzzRun> {
  return request(`/api/fuzzer/runs/${id}`);
}

export function listRuns(): Promise<{ items: import('./types').RunSummary[] }> {
  return request('/api/fuzzer/runs');
}

export function stopRun(
  id: string,
): Promise<import('./types').RunSummary> {
  return request(`/api/fuzzer/runs/${id}/stop`, { method: 'POST' });
}

// --- decoder / diff (M6) ----------------------------------------------

export interface ChainStep {
  codec: string;
  direction: 'encode' | 'decode';
}

export function listCodecs(): Promise<{ codecs: string[]; hashes: string[] }> {
  return request('/api/codecs');
}

export interface InspectRequest {
  value: string;
  /** The edited text; only for applyInspect. */
  text?: string;
  /** The charset to read and write with, instead of the detected one. */
  charset?: string | null;
  /** Null/omitted uses auto-detection; otherwise decode exactly in this order. */
  decode_steps?: string[] | null;
  /** The raw request the value was selected from, for context. */
  request?: string;
  /** The value is form-encoded, so "+" is a space. */
  form?: boolean;
  locale?: string;
  /** The charset previously chosen for this host. */
  preferred?: string;
}

export interface InspectCharset {
  name: string;
  label: string;
  confidence: 'high' | 'medium' | 'low';
  reasons: { code: string; detail?: string }[];
  candidates: { name: string; label: string; text: string; score: number }[];
}

export interface InspectResult {
  layers: { kind: string; charset?: string; label?: string }[];
  text: string | null;
  hex: string | null;
  editable: boolean;
  charset: InspectCharset | null;
}

export function inspectValue(body: InspectRequest): Promise<InspectResult> {
  return request('/api/inspect', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

export function applyInspect(body: InspectRequest & { text: string }): Promise<{ value: string }> {
  return request('/api/inspect/apply', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

export function decodeChain(
  value: string,
  steps: ChainStep[],
): Promise<{
  input: string;
  output: string;
  steps: { codec: string; direction: string; value: string }[];
}> {
  return request('/api/decode', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ value, steps }),
  });
}

// --- plugins (M7) ---------------------------------------------------------

export function listPlugins(): Promise<{
  items: import('./types').PluginInfo[];
  directory: string;
  safe_mode: boolean;
  suspended: boolean;
  suspended_reason: string | null;
  development_mode: boolean;
}> {
  return request('/api/plugins');
}

export function setPluginEnabled(
  name: string,
  enabled: boolean,
): Promise<import('./types').PluginInfo> {
  return request(`/api/plugins/${name}/${enabled ? 'enable' : 'disable'}`, {
    method: 'POST',
  });
}

export function reloadPlugin(
  name: string,
): Promise<import('./types').PluginInfo> {
  return request(`/api/plugins/${name}/reload`, { method: 'POST' });
}

export function setPluginOrder(
  names: string[],
): Promise<{ items: import('./types').PluginInfo[] }> {
  return request('/api/plugins/order', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(names),
  });
}

export function setPluginAutoReload(
  name: string,
  enabled: boolean,
): Promise<import('./types').PluginInfo> {
  return request(`/api/plugins/${name}/auto-reload?enabled=${enabled}`, {
    method: 'PATCH',
  });
}

export function listPluginContributions(): Promise<
  import('./types').PluginContributionCatalogue
> {
  return request('/api/plugin-contributions');
}

export function getPluginSettings(
  name: string,
): Promise<import('./types').PluginSettings> {
  return request(`/api/plugins/${name}/settings`);
}

export function patchPluginSettings(
  name: string,
  values: Record<string, unknown>,
): Promise<import('./types').PluginSettings> {
  return request(`/api/plugins/${name}/settings`, {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ values }),
  });
}

export function getPluginDiagnostics(
  name: string,
): Promise<import('./types').PluginDiagnostics> {
  return request(`/api/plugins/${encodeURIComponent(name)}/diagnostics`);
}

export function resetPluginDiagnostics(
  name: string,
): Promise<import('./types').PluginDiagnostics> {
  return request(`/api/plugins/${encodeURIComponent(name)}/diagnostics/reset`, {
    method: 'POST',
  });
}

export function getPluginLogs(
  name: string,
  after = 0,
  limit = 500,
): Promise<import('./types').PluginLogPage> {
  const query = new URLSearchParams({ after: String(after), limit: String(limit) });
  return request(`/api/plugins/${encodeURIComponent(name)}/logs?${query}`);
}

export function clearPluginLogs(
  name: string,
): Promise<import('./types').PluginLogPage> {
  return request(`/api/plugins/${encodeURIComponent(name)}/logs`, {
    method: 'DELETE',
  });
}

export function listPluginSamples(): Promise<{
  items: import('./types').PluginSampleInfo[];
}> {
  return request('/api/plugin-samples');
}

export function installPluginSample(
  pluginId: string,
): Promise<{ plugin: import('./types').PluginInfo }> {
  return request(`/api/plugin-samples/${encodeURIComponent(pluginId)}/install`, {
    method: 'POST',
  });
}

export function invokePluginAction(
  actionId: string,
  context: Record<string, unknown>,
): Promise<{ result: unknown }> {
  return request(`/api/plugin-actions/${actionId}/invoke`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ context }),
  });
}

export function renderPluginMessageView(
  viewId: string,
  message: import('./types').PluginMessageInput,
  signal?: AbortSignal,
): Promise<{ text: string | null }> {
  return request(`/api/plugin-message-views/${encodeURIComponent(viewId)}/render`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ message }),
    signal,
  });
}

export function applyPluginMessageView(
  viewId: string,
  text: string,
  message: import('./types').PluginMessageInput,
  signal?: AbortSignal,
): Promise<{ raw: string }> {
  return request(`/api/plugin-message-views/${encodeURIComponent(viewId)}/apply`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ text, message }),
    signal,
  });
}

export function installPluginPackage(
  file: File,
): Promise<{ plugin: import('./types').PluginInfo; trust: string }> {
  return request('/api/plugins/install', {
    method: 'POST',
    headers: { 'Content-Type': 'application/octet-stream' },
    body: file,
  });
}

export function installDevelopmentPlugin(
  path: string,
): Promise<{ plugin: import('./types').PluginInfo; development: true }> {
  return request('/api/plugins/install-development', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ path }),
  });
}

export function uninstallPluginPackage(
  name: string,
): Promise<{ id: string; uninstalled: boolean }> {
  return request(`/api/plugins/${name}/package`, { method: 'DELETE' });
}

export function getPluginCatalogue(refresh = false): Promise<import('./types').PluginCatalogue> {
  return request(`/api/plugin-catalogue?refresh=${refresh}`);
}

export function savePluginCatalogueSources(
  sources: import('./types').PluginCatalogueSource[],
): Promise<{ sources: import('./types').PluginCatalogueSource[] }> {
  return request('/api/plugin-catalogue/sources', {
    method: 'PUT',
    headers: JSON_HEADERS,
    body: JSON.stringify({ sources }),
  });
}

export function installCataloguePlugin(
  source: string,
  plugin: string,
  version?: string,
): Promise<{ plugin: import('./types').PluginInfo; version: string }> {
  return request('/api/plugin-catalogue/install', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ source, plugin, version: version || null, enable: true }),
  });
}

export function rollbackPlugin(
  name: string,
  version?: string,
): Promise<{ plugin: import('./types').PluginInfo; version: string }> {
  return request(`/api/plugins/${encodeURIComponent(name)}/rollback`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ version: version || null }),
  });
}

export function pluginUiUrl(name: string, entrypoint: string): string {
  const asset = entrypoint.replace(/^ui\//, '');
  return `${API_BASE}/api/plugin-ui/${encodeURIComponent(name)}/${asset
    .split('/')
    .map(encodeURIComponent)
    .join('/')}`;
}

export function listIssues(filters: {
  status?: import('./types').IssueStatus | '';
  severity?: import('./types').IssueSeverity | '';
  search?: string;
} = {}): Promise<{
  items: import('./types').Issue[];
  count: number;
  summary: import('./types').IssueSummary;
}> {
  const params = new URLSearchParams();
  if (filters.status) params.set('status', filters.status);
  if (filters.severity) params.set('severity', filters.severity);
  if (filters.search) params.set('search', filters.search);
  return request(`/api/issues?${params}`);
}

export function setIssueStatus(
  id: string,
  status: import('./types').IssueStatus,
): Promise<import('./types').Issue> {
  return request(`/api/issues/${id}`, {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ status }),
  });
}

export function deleteIssue(id: string): Promise<{ id: string; deleted: true }> {
  return request(`/api/issues/${id}`, { method: 'DELETE' });
}

export function getScannerState(): Promise<import('./types').ScannerState> {
  return request('/api/scanner');
}

export function setPassiveScanner(enabled: boolean): Promise<{ passive_enabled: boolean }> {
  return request(`/api/scanner/passive?enabled=${enabled}`, { method: 'PATCH' });
}

export function startActiveScan(
  flowId: string,
  options: { check_ids?: string[]; concurrency?: number; requests_per_second?: number } = {},
): Promise<import('./types').ScanJob> {
  return request(`/api/scanner/active/${encodeURIComponent(flowId)}`, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(options),
  });
}

export function stopScanJob(id: string): Promise<import('./types').ScanJob> {
  return request(`/api/scanner/jobs/${id}/stop`, { method: 'POST' });
}

// --- logger / CA ----------------------------------------------------------

export interface LogEvent {
  id: number;
  ts: number;
  level: string;
  message: string;
}

export function listEvents(limit = 200): Promise<{ items: LogEvent[] }> {
  return request(`/api/events?limit=${limit}`);
}

export interface CaInfo {
  confdir: string;
  available: Record<string, boolean>;
  install_url: string;
  proxy: string;
  system_trust?: {
    platform: string;
    status: 'trusted' | 'not_trusted' | 'unsupported' | 'unknown' | 'invalid';
    fingerprint_sha256?: string;
    detail?: string;
  };
}

export function getCaInfo(): Promise<CaInfo> {
  return request('/api/ca');
}

export async function downloadCaCertificate(format: string): Promise<Blob> {
  const res = await apiFetch(`/api/ca/${encodeURIComponent(format)}`);
  if (!res.ok) throw new Error(await errorDetail(res));
  return res.blob();
}

/** Native Save As for a public CA certificate in the desktop app. */
export function saveDesktopCaCertificate(
  format: string, title: string,
): Promise<string | null> {
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string, args: unknown): Promise<string | null> };
  }).__TAURI_INTERNALS__;
  return internals.invoke('save_ca_certificate', { format, title });
}

export function getDashboard(top = 8): Promise<import('./types').Dashboard> {
  return request(`/api/dashboard?top=${top}`);
}

export function setLocalCapture(
  spec: string | null,
): Promise<import('./types').LocalCaptureState & { spec: string | null }> {
  return request('/api/capture/local', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    // null switches capture off; '' turns it on for every process, so the
    // two must stay distinct on the wire.
    body: JSON.stringify({ spec }),
  });
}

export function getBrowserState(): Promise<import('./types').BrowserState> {
  return request('/api/browser');
}

export function getCookieImportState(): Promise<import('./types').CookieImportState> {
  return request('/api/browser/cookies');
}

export function importBrowserCookies(
  sourceProfile: string, targetBrowser: string,
): Promise<import('./types').CookieImportResult> {
  return request('/api/browser/cookies/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source_profile: sourceProfile, target_browser: targetBrowser }),
  });
}

export async function downloadCookieExporter(): Promise<Blob> {
  const response = await apiFetch('/api/browser/cookies/extension');
  if (!response.ok) throw new Error(await errorDetail(response));
  return response.blob();
}

/** Native Save As for the cookie transfer extension in the desktop app. */
export function saveDesktopCookieExporter(title: string): Promise<string | null> {
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string, args: unknown): Promise<string | null> };
  }).__TAURI_INTERNALS__;
  return internals.invoke('save_cookie_exporter', { title });
}

export function createCookieExtensionTicket(
  targetBrowser: string,
): Promise<import('./types').CookieExtensionTicket> {
  return request('/api/browser/cookies/extension-ticket', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target_browser: targetBrowser }),
  });
}

export function getCookieExtensionStatus(): Promise<import('./types').CookieExtensionStatus> {
  return request('/api/browser/cookies/extension-ticket');
}

export function openBrowser(
  options?: { url?: string; browserId?: string },
): Promise<import('./types').LaunchedBrowser> {
  return request('/api/browser', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...(options?.url ? { url: options.url } : {}),
      ...(options?.browserId ? { browser_id: options.browserId } : {}),
    }),
  });
}

export function clearBrowserProfile(): Promise<{ cleared: boolean }> {
  return request('/api/browser/profile', { method: 'DELETE' });
}

/** Choose the browser's data directory; null goes back to the default. */
export function setBrowserProfileDir(
  path: string | null,
): Promise<import('./types').BrowserState> {
  return request('/api/browser/profile', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
  });
}

export function getMcpState(): Promise<import('./types').McpState> {
  return request('/api/mcp');
}

export function setMcpEnabled(
  enabled: boolean,
): Promise<import('./types').McpState> {
  return request('/api/mcp', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
}

/** Turn MCP bearer authentication on or off, or replace its token. */
export function setMcpAuth(
  change: { auth?: boolean; regenerate_token?: boolean },
): Promise<import('./types').McpState> {
  return request('/api/mcp', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(change),
  });
}

/** Serve MCP alone on another address (token required), or stop doing so. */
export function setMcpRemote(
  remote: { host: string; port: number } | false,
): Promise<import('./types').McpState> {
  return request('/api/mcp', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ remote }),
  });
}

export function getListener(): Promise<import('./types').ListenerState> {
  return request('/api/listener');
}

export function getListeners(): Promise<import('./types').ListenersState> {
  return request('/api/listeners');
}

export function addListener(
  host: string,
  port: number,
): Promise<import('./types').ListenersState> {
  return request('/api/listeners', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ host, port }),
  });
}

export function updateListener(
  id: string,
  host: string,
  port: number,
): Promise<import('./types').ListenersState> {
  return request(`/api/listeners/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ host, port }),
  });
}

export function deleteListener(
  id: string,
): Promise<import('./types').ListenersState> {
  return request(`/api/listeners/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

export function setPrimaryListener(
  id: string,
): Promise<import('./types').ListenersState> {
  return request(`/api/listeners/${encodeURIComponent(id)}/primary`, {
    method: 'POST',
  });
}

export function getUpstream(): Promise<import('./types').UpstreamState> {
  return request('/api/upstream');
}

export function setUpstream(
  hops: string[],
  authentication?: (import('./types').UpstreamAuthenticationInput | null)[],
): Promise<import('./types').UpstreamState> {
  return request('/api/upstream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ hops, authentication }),
  });
}

export function getEgressIpState(historyLimit?: number): Promise<import('./types').EgressIpState> {
  const query = historyLimit === undefined
    ? ''
    : `?history_limit=${Math.max(1, Math.min(1000, Math.trunc(historyLimit)))}`;
  return request(`/api/egress-ip${query}`);
}

export function getEgressIpEstimates(flowIds: string[]): Promise<Record<string, string | null>> {
  return request('/api/egress-ip/estimates', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ flow_ids: flowIds }),
  });
}

export function setEgressIpState(settings: {
  enabled: boolean;
  interval_seconds: 60 | 180 | 300;
  ipv4_url: string;
  ipv6_url: string;
}): Promise<import('./types').EgressIpState> {
  return request('/api/egress-ip', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  });
}

export function setEgressPin(pin: {
  enabled: boolean;
  ipv4?: string | null;
  ipv6?: string | null;
}): Promise<import('./types').EgressIpState> {
  return request('/api/egress-ip/pin', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(pin),
  });
}

export function setListener(
  host: string,
  port: number,
): Promise<import('./types').ListenerState> {
  return request('/api/listener', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ host, port }),
  });
}

export function getTlsState(): Promise<import('./types').TlsState> {
  return request('/api/tls');
}

export function setTlsProfile(
  profile: string,
  ciphers?: string | null,
): Promise<import('./types').TlsState> {
  return request('/api/tls', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ profile, ciphers: ciphers ?? '' }),
  });
}

export interface ProcessInfo {
  name: string;
  path: string;
  visible: boolean;
  system: boolean;
}

export function getTlsTrust(): Promise<import('./types').TlsTrustState> {
  return request('/api/tls/trust');
}

export function setTlsTrust(caPem: string): Promise<import('./types').TlsTrustState> {
  return request('/api/tls/trust', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ca_pem: caPem }),
  });
}

export function getTlsExceptions(): Promise<import('./types').TlsExceptionsState> {
  return request('/api/tls/exceptions');
}

export function setTlsExceptions(hosts: string[]): Promise<import('./types').TlsExceptionsState> {
  return request('/api/tls/exceptions', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ hosts }),
  });
}

export function getTlsInsecure(): Promise<import('./types').TlsInsecureState> {
  return request('/api/tls/insecure');
}

export function setTlsInsecure(enabled: boolean): Promise<import('./types').TlsInsecureState> {
  return request('/api/tls/insecure', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
}

/** Add one host to the project's upstream certificate exceptions. */
export async function addTlsException(host: string): Promise<import('./types').TlsExceptionsState> {
  const { hosts } = await getTlsExceptions();
  return setTlsExceptions([...hosts, host]);
}

export function listProcesses(visibleOnly = true): Promise<{
  items: ProcessInfo[];
  count: number;
}> {
  return request(`/api/processes?visible_only=${visibleOnly}`);
}

export function getWorkspace<T>(key: string): Promise<{ key: string; value: T | null }> {
  return request(`/api/workspace/${key}`);
}

export function putWorkspace(key: string, value: unknown): Promise<{ ok: boolean }> {
  return request(`/api/workspace/${key}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ value }),
  });
}

export function exportProject(includeFlows = true): Promise<Record<string, unknown>> {
  return request(`/api/project/export?include_flows=${includeFlows}`);
}

export async function downloadProjectBackup(): Promise<Blob> {
  const res = await apiFetch('/api/project/backup');
  if (!res.ok) throw new Error(await errorDetail(res));
  return res.blob();
}

/** Native Save As, then stream the export directly from the local engine. */
export function saveDesktopProjectFile(
  kind: 'json' | 'database', includeFlows: boolean, defaultName: string, title: string,
): Promise<string | null> {
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string, args: unknown): Promise<string | null> };
  }).__TAURI_INTERNALS__;
  return internals.invoke('save_project_file', { kind, includeFlows, defaultName, title });
}

export interface ProjectImportResult {
  ok: boolean;
  flows: number;
  scope: number;
  workspace: number;
  source?: 'lanius' | 'burp';
  match_replace?: number;
  listeners?: number;
  skipped?: number;
  warnings?: string[];
}

export function importProject(document: unknown): Promise<ProjectImportResult> {
  return request('/api/project/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(document),
  });
}

/** Send a project file as a Blob so large captures never need to be
 * parsed and serialized again on the UI thread. */
export function importProjectFile(
  file: File,
): Promise<ProjectImportResult> {
  return request('/api/project/import', {
    method: 'POST',
    headers: { 'Content-Type': file.type || 'application/octet-stream' },
    body: file,
  });
}

/** Apply a capture-free JSON export while keeping the current HTTP history. */
export function importProjectSettingsFile(file: File): Promise<ProjectImportResult> {
  return request('/api/project/import?settings_only=true', {
    method: 'POST',
    headers: { 'Content-Type': file.type || 'application/json' },
    body: file,
  });
}

export interface CompactSite {
  scheme: string | null;
  host: string | null;
  port: number | null;
  flows: number;
  content_bytes: number;
  in_scope: boolean;
}

export interface CompactOverview {
  db_bytes: number;
  reclaimable_bytes: number;
  total_flows: number;
  search_index_bodies?: boolean;
  sites: CompactSite[];
}

export interface CompactResult {
  deleted: number;
  before_bytes: number;
  after_bytes: number;
  reclaimed_bytes: number;
  reclaim_error: string | null;
}

export interface ResponseCleanupFilters {
  start_at: number | null;
  end_before: number | null;
  content: 'all' | 'png-jpg-webp' | 'images';
  min_bytes: number;
  keep_bookmarks: boolean;
}

export interface ResponseCleanupPreview {
  token: string;
  flows: number;
  body_bytes: number;
  reclaimable_body_bytes: number;
  vacuum_required_bytes: number;
  vacuum_available_bytes: number | null;
}

export function previewResponseCleanup(filters: ResponseCleanupFilters): Promise<ResponseCleanupPreview> {
  return request('/api/project/compact/responses/preview', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(filters),
  });
}

export function compactResponses(
  filters: ResponseCleanupFilters, preview: ResponseCleanupPreview, reclaim: boolean, operationId: string,
): Promise<Omit<CompactResult, 'deleted'> & { removed: number; reclaimable_body_bytes: number }> {
  return request('/api/project/compact/responses', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({ filters, token: preview.token, flows: preview.flows, reclaim, operation_id: operationId }),
  });
}

export interface CompactProgress {
  operation_id: string;
  phase: 'preparing' | 'deleting' | 'indexing' | 'optimizing' | 'vacuuming' | 'checkpointing' | 'refreshing' | 'done' | 'failed';
  processed_flows: number;
  total_flows: number;
  /** False once the cleanup has finished or failed. */
  active: boolean;
  elapsed_seconds: number;
  /** Never decreases; only the deletion count and VACUUM copy are measured. */
  percent: number;
  /** Null until there is a basis for it, or when a phase overran its estimate. */
  eta_seconds: number | null;
  /** Whether the current phase's progress is inferred from past timings. */
  estimated: boolean;
  reclaim_error?: string;
}

export function getCompactOverview(): Promise<CompactOverview> {
  return request('/api/project/compact');
}

export function setSearchIndexBodies(
  indexBodies: boolean, operationId: string,
): Promise<{ index_bodies: boolean; changed: boolean }> {
  return request('/api/project/search-index', {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ index_bodies: indexBodies, operation_id: operationId }),
  });
}

export function compactProject(sites: CompactSite[], operationId: string): Promise<CompactResult> {
  return request('/api/project/compact', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify({
      operation_id: operationId,
      sites: sites.map(({ scheme, host, port, flows }) => ({ scheme, host, port, flows })),
    }),
  });
}

export function getCompactProgress(operationId: string): Promise<CompactProgress> {
  return request(`/api/project/compact/progress/${encodeURIComponent(operationId)}`);
}

/** The cleanup already running, so a reloaded window can show it again. */
export function getRunningCompact(): Promise<CompactProgress | { active: false }> {
  return request('/api/project/compact/progress');
}

/** What the copy-as menus can offer, including plugin formats. */
export function listCodegenFormats(): Promise<{
  formats: { kind: string; label: string; source: string }[];
}> {
  return request('/api/codegen/formats');
}

/** Render a request as code.
 *
 * Done on the engine so that the rules about what is a secret, and the
 * formats plugins contribute, live in one place.
 */
export function renderCode(payload: {
  kind: string;
  flow_id?: string;
  url?: string;
  method?: string;
  headers?: string[][];
  body?: string;
}): Promise<{ kind: string; text: string }> {
  return request('/api/codegen', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

/** Write the CSRF page to disk and open it in the proxied browser.
 *
 * Seeing the forged request land in the history next to the real one is
 * what makes the proof convincing.
 */
export function openCsrfPoc(payload: {
  flow_id?: string;
  url?: string;
  method?: string;
  headers?: string[][];
  body?: string;
}): Promise<{ path: string }> {
  return request('/api/codegen/csrf/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind: 'csrf', ...payload }),
  });
}

export interface AboutInfo {
  version: string;
  commit: string | null;
  commit_short: string | null;
  release: string | null;
  built_at: string | null;
  dirty: boolean;
  source: 'release' | 'development';
}

/** What build this is: version alone does not identify one. */
export function getAbout(): Promise<AboutInfo> {
  return request('/api/about');
}

/** An error recorded by the engine, the shell or the UI, already redacted. */
export interface DiagnosticReport {
  id: string;
  source: 'engine' | 'shell' | 'ui';
  time: string;
  version?: string;
  kind: string;
  message: string;
  traceback: string;
  context: Record<string, unknown>;
}

export function getDiagnostics(): Promise<{ items: DiagnosticReport[]; count: number }> {
  return request('/api/diagnostics');
}

export function clearDiagnostics(): Promise<{ removed: number }> {
  return request('/api/diagnostics/reports', { method: 'DELETE' });
}

export interface ClientErrorReport {
  kind: string;
  message: string;
  stack?: string;
  component_stack?: string;
  where?: string;
}

/** Hand a caught UI error to the engine so it survives a reload. Never
 *  throws: reporting an error must not cause another one. */
export async function reportClientError(report: ClientErrorReport): Promise<void> {
  try {
    await fetch(`${API_BASE}/api/diagnostics/reports`, authenticatedInit({
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(report),
    }));
  } catch {
    // The engine may be the thing that is down.
  }
}

export async function downloadDiagnosticsBundle(): Promise<Blob> {
  const res = await apiFetch('/api/diagnostics/bundle');
  if (!res.ok) throw new Error(await errorDetail(res));
  return res.blob();
}

/** Native Save As for the diagnostic bundle in the desktop app. */
export function saveDesktopDiagnosticsBundle(
  defaultName: string, title: string,
): Promise<string | null> {
  const internals = (window as unknown as {
    __TAURI_INTERNALS__: { invoke(cmd: string, args: unknown): Promise<string | null> };
  }).__TAURI_INTERNALS__;
  return internals.invoke('save_diagnostics_bundle', { defaultName, title });
}

/** A prefilled new-issue page. Refused with 423 in Lockdown Mode. */
export function createIssueUrl(shell?: string | null): Promise<{ url: string }> {
  const query = shell ? `?shell=${encodeURIComponent(shell)}` : '';
  return request(`/api/diagnostics/issue${query}`, { method: 'POST' });
}

export type UpdateChannel = 'stable' | 'nightly';

/** One published build, as the release page describes it. */
export interface UpdateRelease {
  channel: UpdateChannel;
  name: string | null;
  tag: string | null;
  version: string | null;
  commit: string | null;
  commit_short: string | null;
  url: string | null;
  published_at: string | null;
  prerelease: boolean;
}

export interface UpdateCheck {
  checked_at: string;
  channel: UpdateChannel;
  current: AboutInfo;
  releases: Record<UpdateChannel, UpdateRelease | null>;
  latest: UpdateRelease | null;
  update_available: boolean;
  /** How it was decided: behind the published build, level with it,
   *  a build GitHub cannot place, or not comparable at all. */
  reason: 'behind' | 'current' | 'different' | 'unknown';
  download_url: string;
}

/** Ask GitHub whether a newer build exists.
 *
 * Only ever on request: a proxy on an isolated network should not reach
 * out on its own, so nothing here runs without someone asking for it.
 */
export function checkUpdates(
  options: { channel?: UpdateChannel; refresh?: boolean } = {},
): Promise<UpdateCheck> {
  const params = new URLSearchParams();
  if (options.channel) params.set('channel', options.channel);
  if (options.refresh) params.set('refresh', 'true');
  const query = params.toString();
  return request(`/api/updates${query ? `?${query}` : ''}`);
}

export interface LockdownStatus {
  global_enabled: boolean;
  project_enabled: boolean;
  effective: boolean;
  scope_egress_enabled: boolean;
  scope_egress_effective: boolean;
}

export function getLockdown(): Promise<LockdownStatus> {
  return request('/api/lockdown');
}

export function setProjectLockdown(enabled: boolean): Promise<LockdownStatus> {
  return request('/api/lockdown/project', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
}

export function setScopeEgress(enabled: boolean): Promise<LockdownStatus> {
  return request('/api/lockdown/scope-egress', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
}

export interface GlobalLockdownStatus {
  enabled: boolean;
  forced: boolean;
}

export async function getGlobalLockdown(): Promise<GlobalLockdownStatus> {
  const internals = shell();
  if (!internals) {
    const status = await getLockdown();
    return { enabled: status.global_enabled, forced: status.global_enabled };
  }
  return (await internals.invoke('get_global_lockdown')) as GlobalLockdownStatus;
}

export async function setGlobalLockdown(enabled: boolean): Promise<GlobalLockdownStatus> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  return (await internals.invoke('set_global_lockdown', { enabled })) as GlobalLockdownStatus;
}

export async function restartProjectEngine(): Promise<void> {
  const internals = shell();
  if (!internals) return;
  await internals.invoke('restart_project_engine');
}

export interface AnalyticsStatus {
  available: boolean;
  enabled: boolean;
  prompted: boolean;
  suspended: boolean;
  region: 'EU';
}

const analyticsFallback = (): AnalyticsStatus => ({
  available: false,
  enabled: false,
  prompted: false,
  suspended: false,
  region: 'EU',
});

export async function getAnalyticsStatus(): Promise<AnalyticsStatus> {
  const internals = shell();
  if (!internals) return analyticsFallback();
  return (await internals.invoke('get_analytics_status')) as AnalyticsStatus;
}

export async function setAnalyticsEnabled(enabled: boolean): Promise<AnalyticsStatus> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  return (await internals.invoke('set_analytics_enabled', { enabled })) as AnalyticsStatus;
}

export async function startAnalytics(): Promise<AnalyticsStatus> {
  const internals = shell();
  if (!internals) return analyticsFallback();
  return (await internals.invoke('start_analytics')) as AnalyticsStatus;
}

export async function recordAnalyticsUsage(
  appOpenSeconds: number,
  uiActiveSeconds: number,
  proxyActiveSeconds: number,
): Promise<void> {
  const internals = shell();
  if (!internals) return;
  await internals.invoke('record_analytics_usage', {
    appOpenSeconds,
    uiActiveSeconds,
    proxyActiveSeconds,
  });
}

export async function recordAnalyticsFeature(feature: string): Promise<void> {
  const internals = shell();
  if (!internals) return;
  await internals.invoke('record_analytics_feature', { feature });
}

export async function flushAnalyticsEvents(): Promise<void> {
  const internals = shell();
  if (!internals) return;
  await internals.invoke('flush_analytics');
}

/** What the desktop shell's updater found, when the build has one.
 *
 * The engine answers "is there a newer build" by comparing commits; this
 * answers the narrower question the shell can act on: is there a signed
 * build it is allowed to install. A build made without a signing key has
 * no updater, and says so, which is why every call here can fail softly.
 */
export interface UpdateOffer {
  version: string;
  current_version: string;
  date: string | null;
  notes: string | null;
}

export interface UpdateProgress {
  downloaded: number;
  /** Null while the server has not said how large the download is. */
  total: number | null;
}

function shell(): { invoke(cmd: string, args?: unknown): Promise<unknown> } | null {
  return (
    (window as unknown as {
      __TAURI_INTERNALS__?: { invoke(cmd: string, args?: unknown): Promise<unknown> };
    }).__TAURI_INTERNALS__ ?? null
  );
}

export function canOpenNetworkExtensionsSettings(): boolean {
  return shell() !== null;
}

/** Open the macOS Network Extensions controls for approving local capture. */
export async function openNetworkExtensionsSettings(): Promise<void> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  await internals.invoke('open_network_extensions_settings');
}

/** Capture the active Lanius window and copy its image to the OS clipboard. */
export async function captureWindowToClipboard(): Promise<void> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  await internals.invoke('capture_current_window');
}

/** Capture the active Lanius window as PNG bytes. */
export async function captureWindowPng(): Promise<ArrayBuffer> {
  const internals = shell();
  if (!internals) throw new Error('Window capture needs the desktop app');
  return await internals.invoke('capture_current_window_png') as ArrayBuffer;
}

/** Answer an engine ui.request: PNG bytes for a capture, otherwise a result. */
export async function answerUiRequest(
  id: string,
  answer: ArrayBuffer | { ok: boolean; error?: string },
): Promise<void> {
  const png = answer instanceof ArrayBuffer;
  await request<{ ok: boolean }>(`/api/ui/requests/${encodeURIComponent(id)}`, {
    method: 'POST',
    headers: { 'Content-Type': png ? 'image/png' : 'application/json' },
    body: png ? answer : JSON.stringify(answer),
  });
}

/** Reveal an existing local directory in the platform file manager. */
export async function openDirectory(path: string): Promise<void> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  await internals.invoke('open_directory', { path });
}

/** Ask for a directory with the native folder picker; null when cancelled. */
export async function pickDirectory(title: string, start?: string): Promise<string | null> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  return (await internals.invoke('pick_directory', { title, start: start ?? null })) as string | null;
}

/** Pick an executable with the native file dialog. */
export async function pickCaptureExecutable(title: string): Promise<string | null> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  return (await internals.invoke('pick_capture_executable', { title })) as string | null;
}

/** True when the shell can install an update itself. */
export function canInstallUpdates(): boolean {
  return shell() !== null;
}

export async function supportsLinuxManualUpdate(): Promise<boolean> {
  return (await shell()?.invoke('supports_linux_manual_update')) === true;
}

export async function desktopUpdateCheck(channel: UpdateChannel): Promise<UpdateOffer | null> {
  const internals = shell();
  if (!internals) return null;
  try {
    return (await internals.invoke('update_check', { channel })) as UpdateOffer | null;
  } catch (error) {
    if (String(error).includes('LOCKDOWN_MODE_BLOCKED')) notifyLockdownBlocked();
    throw error;
  }
}

/** Download, install, and restart onto the new build.
 *
 * Resolves only on the platforms where the app survives its own
 * installer; on Windows the installer closes it, so treat a resolved
 * promise and a vanished window as the same success.
 */
export async function desktopUpdateInstall(channel: UpdateChannel): Promise<void> {
  const internals = shell();
  if (!internals) throw new Error('Desktop shell is unavailable');
  try {
    await internals.invoke('update_install', { channel });
  } catch (error) {
    if (String(error).includes('LOCKDOWN_MODE_BLOCKED')) notifyLockdownBlocked();
    throw error;
  }
}

export async function desktopUpdateProgress(): Promise<UpdateProgress> {
  const internals = shell();
  if (!internals) return { downloaded: 0, total: null };
  return (await internals.invoke('update_progress')) as UpdateProgress;
}

/** The shell's own version, when running in the desktop app. */
export async function getShellVersion(): Promise<string | null> {
  const internals = (
    window as unknown as {
      __TAURI_INTERNALS__?: { invoke(cmd: string, args?: unknown): Promise<unknown> };
    }
  ).__TAURI_INTERNALS__;
  if (!internals) return null;
  try {
    const info = (await internals.invoke('engine_info')) as {
      shell_version?: string;
    };
    return info.shell_version ?? null;
  } catch {
    // The shell is optional context, not something to fail the page for.
    return null;
  }
}

/** Saved payload sets, without their payloads. */
export function listPayloadSets(): Promise<{ items: PayloadSetSummary[] }> {
  return request('/api/payload-sets');
}

export function savePayloadSet(body: {
  name: string;
  payloads: string;
  source?: string;
}): Promise<PayloadSetSummary> {
  return request('/api/payload-sets', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

export function getPayloadSet(
  id: string,
): Promise<PayloadSetSummary & { payloads: string[] }> {
  return request(`/api/payload-sets/${id}`);
}

export function deletePayloadSet(id: string): Promise<{ ok: boolean }> {
  return request(`/api/payload-sets/${id}`, { method: 'DELETE' });
}

/** Wordlists that can be fetched. A fixed catalogue, not a listing. */
export function listWordlists(): Promise<{
  items: WordlistEntry[];
  ref: string;
}> {
  return request('/api/wordlists');
}

/** Fetch a wordlist and keep it as a payload set. */
export function importWordlist(body: {
  list_id: string;
  name?: string;
}): Promise<PayloadSetSummary> {
  return request('/api/wordlists/import', {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
}

/** Rename a set in place, keeping its id and payloads. */
export function renamePayloadSet(
  id: string,
  name: string,
): Promise<PayloadSetSummary> {
  return request(`/api/payload-sets/${id}`, {
    method: 'PATCH',
    headers: JSON_HEADERS,
    body: JSON.stringify({ name }),
  });
}
