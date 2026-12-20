/** Shared types mirroring the engine's flow model (engine/app/db/store.py). */

export type HttpMode = 'auto' | 'http1.0' | 'http1.1' | 'http2';

export interface FlowSummary {
  id: string;
  request_number?: number | null;
  type: string;
  client_addr: string | null;
  server_addr: string | null;
  local_source_ip?: string | null;
  scheme: string | null;
  method: string | null;
  host: string | null;
  port: number | null;
  path: string | null;
  query: string | null;
  http_version: string | null;
  http_mode?: HttpMode | null;
  upstream_http_version?: string | null;
  response_http_version?: string | null;
  request_size: number;
  started_at: number | null;
  status_code: number | null;
  reason: string | null;
  response_size: number;
  response_mime: string | null;
  completed_at: number | null;
  duration_ms: number | null;
  error: string | null;
  source: string;
  comment: string | null;
  bookmarked?: boolean;
  annotation_color?: HistoryColor | null;
  /** True when Match & Replace, Intercept, or a plugin changed the request. */
  modified?: boolean;
  auto_modified?: boolean;
  request_body_omitted?: boolean;
  response_body_omitted?: boolean;
}

export type HistoryColor = 'red' | 'orange' | 'yellow' | 'green' | 'blue' | 'purple';

export type HistorySortKey = 'request_number' | 'started_at' | 'method' | 'host' | 'url' |
  'status_code' | 'modified' | 'response_size' | 'duration_ms';

export interface RequestVariant {
  method: string;
  scheme: string;
  host: string;
  port: number;
  /** Request target including any query string. */
  path: string;
  http_version: string;
  headers: [string, string][];
  body: string;
  body_omitted?: boolean;
  body_size?: number;
  charset: string;
  content_encoding: string | null;
  body_decoded: boolean;
  decode_error: string | null;
}

export interface FlowDetail extends FlowSummary {
  request_headers: [string, string][];
  request_body: string | null;
  response_headers: [string, string][] | null;
  response_body: string | null;
  response_body_removed?: boolean;
  /** Raw bytes retained in the project and included in this bounded view. */
  request_body_captured_size?: number;
  response_body_captured_size?: number;
  request_body_preview_size?: number;
  response_body_preview_size?: number;
  /** The project has more bytes than this detail response contains. */
  request_body_truncated?: boolean;
  response_body_truncated?: boolean;
  /** Independent raw chunks are available (false for encoded streams). */
  request_body_chunkable?: boolean;
  response_body_chunkable?: boolean;
  request_variants_truncated?: boolean;
  /** How the bytes were read. Worth showing: a page that is not UTF-8
   *  looks wrong if the charset was guessed badly. */
  request_charset?: string;
  response_charset?: string;
  request_content_encoding?: string | null;
  response_content_encoding?: string | null;
  request_body_decoded?: boolean;
  response_body_decoded?: boolean;
  request_decode_error?: string | null;
  response_decode_error?: string | null;
  /** Invalid sequences were replaced only at their locations for display. */
  response_body_decode_had_errors?: boolean;
  /** A read-only response may have an extra UTF-8-via-Latin-1 layer. */
  response_body_mojibake_detected?: boolean;
  response_body_mojibake_repaired?: boolean;
  request_variants?: {
    original: RequestVariant;
    auto_modified: RequestVariant;
    modified: RequestVariant;
  } | null;
}

export interface FlowBodyPreviewChunk {
  text: string;
  charset: string;
  decode_had_errors?: boolean;
  mojibake_detected?: boolean;
  mojibake_repaired?: boolean;
  offset: number;
  next_offset: number;
  total_bytes: number;
  truncated: boolean;
}

export type ResponsePreview =
  | { kind: 'html'; text: string; url?: string }
  | { kind: 'image'; mime: string; data: string }
  | { kind: 'pdf'; data: string }
  | { kind: 'text'; text: string; mime?: string; path?: string | null }
  | { kind: 'csv'; rows: string[][] }
  | { kind: 'archive'; total_entries: number; entries: { name: string; size: number; compressed_size: number; directory: boolean; text: string | null }[] }
  | { kind: 'spreadsheet'; total_sheets: number; sheets: { name: string; rows: { number: string; cells: { ref: string; value: string }[] }[] }[] }
  | { kind: 'unavailable'; reason: string };

export interface BodyDisplaySettings {
  auto_decompress: boolean;
}

export interface InterceptRules {
  enabled: boolean;
  intercept_requests: boolean;
  intercept_responses: boolean;
  host_filter: string | null;
}

export interface PausedFlow {
  id: string;
  phase: 'request' | 'response';
  method: string;
  scheme: string;
  host: string;
  port: number;
  path: string;
  http_version: string;
  request_headers: [string, string][];
  request_body: string;
  status_code?: number;
  reason?: string;
  response_headers?: [string, string][];
  response_body?: string;
  in_scope?: boolean;
  bookmarked?: boolean;
  annotation_color?: HistoryColor | null;
  request_variants?: {
    original: RequestVariant;
    auto_modified: RequestVariant;
  };
  response_variants?: {
    original: PausedResponseVariant;
    auto_modified: PausedResponseVariant;
  };
}

export interface PausedResponseVariant {
  http_version: string;
  status_code: number;
  reason: string;
  headers: [string, string][];
  body: string;
}

export interface FlowEdits {
  method?: string;
  path?: string;
  request_headers?: [string, string][];
  request_body?: string;
  status_code?: number;
  response_headers?: [string, string][];
  response_body?: string;
}

export type MatchReplacePhase = 'request' | 'response';
export type MatchReplaceTarget = 'url' | 'headers' | 'body' | 'message';

export interface MatchReplaceRule {
  id: string;
  name: string;
  enabled: boolean;
  phase: MatchReplacePhase;
  target: MatchReplaceTarget;
  match: string;
  replace: string;
  regex: boolean;
  case_sensitive: boolean;
}

export interface WebSocketInterceptRules {
  enabled: boolean;
  client_messages: boolean;
  server_messages: boolean;
}

export interface WebSocketConnection {
  id: string;
  host: string;
  path: string;
  url: string;
  active: boolean;
  started_at: number | null;
}

export interface WebSocketMessage {
  protocol?: string | null;
  seq?: number;
  id: string;
  connection_id: string;
  host: string;
  path: string;
  from_client: boolean;
  is_text: boolean;
  timestamp: number;
  size: number;
  content: string;
  encoding: 'utf-8' | 'base64';
  injected: boolean;
  dropped: boolean;
  paused: boolean;
}

export interface WebSocketState {
  rules: WebSocketInterceptRules;
  connections: WebSocketConnection[];
  messages: WebSocketMessage[];
  has_more?: boolean;
  next_before?: number | null;
  paused: string[];
}

export interface EngineStatus {
  version: string;
  proxy: {
    running: boolean;
    host: string;
    port: number;
    error?: string | null;
    listener_count?: number;
    active_listeners?: number;
  };
  flows: number;
  search_index_bodies?: boolean;
  subscribers: number;
  db_path: string;
  intercept: InterceptRules;
  paused: number;
  /** One entry per configured proxy mode. A mode can fail while the
   *  engine as a whole stays up. */
  modes?: ProxyModeStatus[];
  /** Whether OS-level capture of this machine is usable. On macOS it
   *  needs the user to approve a system extension first. */
  local_capture?: LocalCaptureState;
}

export interface ProxyModeStatus {
  spec: string;
  running: boolean;
  listening: boolean;
  error: string | null;
}

export interface LocalCaptureState {
  supported: boolean;
  approved: boolean;
  detail: string | null;
  /** The configured intercept spec, or null when capture is off. */
  spec?: string | null;
  /** The OS redirector is a process-wide singleton that cannot always be
   *  reconfigured in place, so a change may only take effect on restart. */
  restart_required?: boolean;
}

/** Workspace views a plugin with `ui.navigate` may open. */
export type UiTab =
  | 'dashboard' | 'history' | 'intercept' | 'target' | 'replay' | 'fuzzer'
  | 'decoder' | 'diff' | 'issues' | 'logger';

export type EngineEvent =
  | { type: 'hello'; data: { version: string } }
  | { type: 'flow.request' | 'flow.response_headers' | 'flow.response' | 'flow.error'; data: FlowSummary }
  | { type: 'flow.annotation'; data: { id: string; bookmarked: boolean; annotation_color: HistoryColor | null } }
  | { type: 'flows.cleared'; data: Record<string, never> }
  | { type: 'flows.responses_removed'; data: { count: number } }
  | { type: 'search_index.changed'; data: { index_bodies: boolean } }
  | { type: 'project.imported'; data: { flows: number; scope: number; workspace: number } }
  | { type: 'intercept.paused'; data: PausedFlow }
  | { type: 'intercept.resolved'; data: { id: string; action: string } }
  | { type: 'intercept.rules'; data: InterceptRules }
  | { type: 'match_replace.changed'; data: { rules: MatchReplaceRule[] } }
  | { type: 'body_display.changed'; data: BodyDisplaySettings }
  | { type: 'websocket.started' | 'websocket.ended'; data: WebSocketConnection }
  | { type: 'websocket.message' | 'websocket.intercepted'; data: WebSocketMessage }
  | { type: 'websocket.resolved'; data: { id: string; action: string } }
  | { type: 'websocket.rules'; data: WebSocketInterceptRules }
  | { type: 'websocket.cleared'; data: Record<string, never> }
  | { type: 'engine.started' | 'engine.stopped'; data: Record<string, unknown> }
  | { type: 'engine.local_capture_blocked'; data: LocalCaptureState }
  | {
      type: 'engine.egress_pin_blocked';
      data: { reason: EgressPinReason; host: string; port: number | null };
    }
  | {
      type: 'engine.scope_egress_blocked';
      data: {
        scheme: string;
        host: string;
        port: number | null;
        path: string;
        source: 'proxy' | 'replay';
      };
    }
  | {
      type: 'engine.mode_failed';
      data: {
        spec: string;
        running: boolean;
        listening: boolean;
        error: string | null;
      };
    }
  | { type: 'plugins.changed'; data: PluginInfo[] }
  | { type: 'mcp.tools_changed'; data: Record<string, never> }
  | {
      type: 'ui.request';
      data:
        | { id: string; plugin: string; action: 'navigate'; tab: UiTab; flow?: string }
        | { id: string; plugin: string; action: 'capture' };
    }
  | { type: 'scope.changed'; data: ScopeState }
  | {
      type: 'lockdown.changed';
      data: {
        global_enabled: boolean;
        project_enabled: boolean;
        effective: boolean;
        scope_egress_enabled: boolean;
        scope_egress_effective: boolean;
      };
    }
  | { type: 'fuzzer.started' | 'fuzzer.finished'; data: RunSummary }
  | {
      type: 'fuzzer.result';
      // How many results the run has published so far, this one included.
      data: { run_id: string; result: RunResult; completed?: number };
    };

/** Tools that send their own requests into the history. */
export type FlowTool = 'replay' | 'fuzzer';

export interface FlowFilters {
  host?: string;
  method?: string;
  statusCode?: number;
  search?: string;
  /** Scan stored HTTP bodies for this explicit search. */
  searchBodies?: boolean;
  /** Checkbox filters: several at once, rather than a single choice. */
  methods?: string[];
  /** By class (2 for 2xx), because that is the useful unit. */
  statusClasses?: number[];
  extensions?: string[];
  excludeExtensions?: string[];
  /** Flows sent by these tools are left out. */
  excludeSources?: FlowTool[];
  inScopeOnly?: boolean;
  bookmarkedOnly?: boolean;
  annotationColor?: HistoryColor;
}

// --- target / scope (M4) --------------------------------------------------

export interface ScopeRule {
  id: number | null;
  kind: 'include' | 'exclude';
  host: string;
  path: string;
  protocol: 'any' | 'http' | 'https';
  port: number | null;
  match_type: 'glob' | 'regex';
  enabled: boolean;
}

export interface ScopeState {
  rules: ScopeRule[];
  restrict_capture: boolean;
}

export interface Site {
  scheme: string;
  host: string;
  port: number | null;
  flows: number;
  paths: number;
  last_seen: number | null;
  in_scope: boolean;
  /** Present when the site map was asked for paths as well. */
  path_items?: SitePath[];
}

export interface SitePath {
  id: string;
  method: string;
  path: string;
  query: string | null;
  status_code: number | null;
  response_size: number;
  started_at: number | null;
}

export interface EndpointGroup {
  key: string;
  method: string;
  scheme: string;
  host: string;
  port: number | null;
  template: string;
  count: number;
  path_params: string[];
  query_params: string[];
  statuses: number[];
  examples: string[];
  last_seen: number | null;
}

// --- fuzzer (M5) --------------------------------------------------------

export type RunMode =
  | 'single_position'
  | 'shared_payload'
  | 'lockstep'
  | 'cartesian';

export interface RunResult {
  index: number;
  payloads: string[];
  status_code: number | null;
  length: number;
  duration_ms: number | null;
  error: string | null;
  flow_id: string | null;
}

export interface RunSummary {
  http_mode?: HttpMode | null;
  id: string;
  mode: RunMode;
  url: string;
  status: 'pending' | 'running' | 'completed' | 'stopped' | 'failed';
  total: number;
  completed: number;
  started_at: number;
  finished_at: number | null;
  error: string | null;
}

export interface FuzzRun extends RunSummary {
  template: string;
  payload_sets: string[][];
  speed: { concurrency: number; delay: number };
  results: RunResult[];
}

// --- plugins (M7) ---------------------------------------------------------

export interface PluginInfo {
  name: string;
  path: string;
  enabled: boolean;
  loaded: boolean;
  error: string | null;
  description: string | null;
  version: string | null;
  author: string | null;
  hooks: string[];
  order: number;
  auto_reload: boolean;
  sdk_api_version: string | null;
  contributions: PluginContributionCounts;
  package: PluginPackageInfo | null;
  ui: { views: PluginUiView[] } | null;
}

export interface PluginPackageInfo {
  schema: number;
  id: string;
  name: string;
  permissions: string[];
  signature_present: boolean;
  trust: 'trusted' | 'unsigned' | 'development' | 'unmanaged';
  development: boolean;
  source: 'archive' | 'catalogue' | 'development' | 'unmanaged' | 'bundled';
  catalog_source: string | null;
}

export interface PluginCatalogueSource {
  id: string;
  title: string;
  url: string;
  public_key: string;
  key_id: string | null;
  enabled: boolean;
}

export interface PluginCatalogueRelease {
  version: string;
  url: string;
  sha256: string;
  package_key_id: string;
  compatibility: { lanius: string; sdk: string };
  published_at?: string;
  yanked?: boolean;
  compatible: boolean;
  revoked: boolean;
  revocation_reason: string | null;
}

export interface PluginCatalogueItem {
  id: string;
  name: string;
  description?: string;
  details?: string;
  icon?: string;
  author?: string;
  homepage?: string;
  categories?: string[];
  source: string;
  source_title: string;
  releases: PluginCatalogueRelease[];
  latest_version: string | null;
  installed_version: string | null;
  update_available: boolean;
  rollback_versions: string[];
}

export interface PluginCatalogue {
  sources: PluginCatalogueSource[];
  items: PluginCatalogueItem[];
  errors: Record<string, string>;
  refreshed: boolean;
}

export interface PluginUiView {
  placement?: 'panel' | 'tab';
  id: string;
  title: string;
  entrypoint: string;
}

export interface PluginContributionCounts {
  actions?: number;
  codecs?: number;
  message_views?: number;
  payload_generators?: number;
  payload_processors?: number;
  settings?: number;
  passive_scanners?: number;
  active_scanners?: number;
  mcp_tools?: number;
}

export interface PluginSettingField {
  key: string;
  title: string;
  kind: 'string' | 'boolean' | 'integer' | 'number' | 'enum';
  default: string | boolean | number | null;
  description: string | null;
  scope: 'project' | 'user';
  choices: string[];
}

export interface PluginSettings {
  plugin: string;
  fields: PluginSettingField[];
  values: Record<string, unknown>;
}

export interface PluginContributionDiagnostic {
  id: string;
  kind: string | null;
  title: string | null;
  calls: number;
  errors: number;
  total_ms: number;
  average_ms: number;
  max_ms: number;
  last_ms: number;
  last_called_at: number | null;
  last_error: string | null;
  consecutive_errors: number;
  suspended: boolean;
}

export interface PluginLogEntry {
  sequence: number;
  timestamp: number;
  plugin: string;
  source: 'sdk' | 'logging' | 'stdout' | 'stderr' | 'host';
  level: string;
  message: string;
}

export interface PluginLogPage {
  plugin: string;
  items: PluginLogEntry[];
  count: number;
  next_sequence: number;
  dropped: number;
}

export interface PluginSampleInfo {
  id: string;
  name: string;
  version: string;
  description: string | null;
  author: string | null;
  installed: boolean;
  installed_version: string | null;
}

export interface PluginDiagnostics {
  plugin: string;
  contributions: PluginContributionDiagnostic[];
  logs: PluginLogEntry[];
}

export type PluginActionLocation =
  | 'global'
  | 'history'
  | 'flow'
  | 'request'
  | 'response'
  | 'replay'
  | 'fuzzer'
  | 'target'
  | 'plugin';

export interface PluginActionContribution {
  id: string;
  plugin: string;
  title: string;
  description: string | null;
  locations: PluginActionLocation[];
}

export type PluginMessageSide = 'request' | 'response';
export type PluginMessageLocation = 'history' | 'replay' | 'fuzzer' | 'intercept';

/** A plugin tab shown beside Pretty, Raw and Hex. */
export interface PluginMessageViewContribution {
  id: string;
  plugin: string;
  title: string;
  description: string | null;
  sides: PluginMessageSide[];
  /** The plugin can turn edited tab text back into the raw message. */
  editable: boolean;
}

/** What a message view is asked to render. */
export interface PluginMessageInput {
  side: PluginMessageSide;
  location: PluginMessageLocation;
  raw: string;
  flow_id?: string | null;
  body_truncated?: boolean;
  editable?: boolean;
}

export interface PluginContributionCatalogue {
  actions: PluginActionContribution[];
  message_views?: PluginMessageViewContribution[];
  codecs: Array<{
    id: string;
    plugin: string;
    title: string;
    directions: Array<'encode' | 'decode'>;
  }>;
  payload_generators: Array<{
    id: string;
    plugin: string;
    title: string;
    description: string | null;
  }>;
  payload_processors: Array<{
    id: string;
    plugin: string;
    title: string;
    description: string | null;
  }>;
  settings: Array<{
    id: string;
    plugin: string;
    title: string;
    kind: PluginSettingField['kind'];
    scope: PluginSettingField['scope'];
  }>;
  passive_scanners: ScannerCheck[];
  active_scanners: ScannerCheck[];
}

export type IssueSeverity = 'info' | 'low' | 'medium' | 'high' | 'critical';
export type IssueStatus = 'open' | 'resolved' | 'false_positive';

export interface Issue {
  id: string;
  fingerprint: string;
  plugin_id: string;
  check_id: string;
  scan_mode: 'passive' | 'active';
  title: string;
  severity: IssueSeverity;
  confidence: 'tentative' | 'firm' | 'certain';
  status: IssueStatus;
  detail: string;
  remediation: string | null;
  url: string | null;
  host: string | null;
  path: string | null;
  parameter: string | null;
  flow_id: string | null;
  evidence: Record<string, unknown> | null;
  first_seen: number;
  last_seen: number;
  occurrences: number;
}

export interface IssueSummary {
  total: number;
  by_severity: Record<IssueSeverity, number>;
  by_status: Record<IssueStatus, number>;
}

export interface ScannerCheck {
  id: string;
  plugin: string;
  title: string;
  description: string | null;
  mode: 'passive' | 'active';
}

export interface ScanJob {
  id: string;
  flow_id: string;
  check_ids: string[];
  concurrency: number;
  requests_per_second: number;
  total: number;
  completed: number;
  requests: number;
  issues: number;
  status: 'pending' | 'running' | 'completed' | 'stopped' | 'failed';
  error: string | null;
  started_at: number;
  finished_at: number | null;
}

export interface ScannerState {
  passive_enabled: boolean;
  passive_checks: ScannerCheck[];
  active_checks: ScannerCheck[];
  jobs: ScanJob[];
}

// --- dashboard ------------------------------------------------------------

export interface DashboardHost {
  host: string;
  scheme: string | null;
  port: number | null;
  flows: number;
  errors: number;
  bytes: number;
  last_seen: number | null;
}

export interface Dashboard {
  project_bytes: number;
  flows: number;
  hosts: number;
  bytes: number;
  avg_duration_ms: number | null;
  errors: number;
  pending: number;
  first_seen: number | null;
  last_seen: number | null;
  span_seconds: number;
  recent_flows: number;
  recent_window_seconds: number;
  status_groups: Record<string, number>;
  methods: { method: string; count: number }[];
  top_hosts: DashboardHost[];
  proxy: {
    running: boolean;
    host: string;
    port: number;
    listener_count?: number;
    active_listeners?: number;
  };
  intercept_enabled: boolean;
  paused: number;
  version: string;
  modes: ProxyModeStatus[];
  local_capture: LocalCaptureState;
  fuzzer_runs?: RunSummary[];
}

// --- upstream TLS ---------------------------------------------------------

export interface TlsProfileOption {
  id: string;
  label: string;
}

export interface BrowserState {
  available: boolean;
  name: string | null;
  /** Known browsers, including installed and unavailable choices. */
  browsers?: { id: string; name: string; available: boolean }[];
  profile: string;
  /** The project's own profile, used when no directory is chosen. */
  default_profile: string;
  /** True when the user chose the data directory. */
  custom_profile: boolean;
  /** True when HTTPS will work without installing the CA by hand. */
  ca_trusted: boolean;
}

export interface LaunchedBrowser {
  id?: string;
  name: string;
  path: string;
  pid: number;
  profile: string;
  proxy: string;
  ca_trusted: boolean;
}

export interface CookieImportState {
  profiles: { id: string; name: string; browser_id: string; cookie_count: number }[];
  targets: { id: string; name: string; available: boolean; ready: boolean; open: boolean }[];
}

export interface CookieImportResult {
  imported: number;
  expired: number;
  partitioned: number;
  unsupported: number;
  protected: number;
  session_extended: number;
}

export interface CookieExtensionTicket {
  code: string;
  expires_seconds: number;
}

export interface CookieExtensionStatus {
  phase: 'idle' | 'waiting' | 'importing' | 'done' | 'error' | 'expired';
  result: CookieImportResult | null;
  error: string | null;
}

export interface McpTool {
  name: string;
  description: string;
  /** True when the tool changes something rather than just reading. */
  writes: boolean;
  /** Owning plugin; absent for built-in tools. */
  plugin?: string;
}

export interface McpState {
  available: boolean;
  enabled: boolean;
  startup_disabled?: boolean;
  /** MCP clients must send the token as a bearer credential. Off by default. */
  auth_required?: boolean;
  token?: string | null;
  url: string;
  host: string;
  port: number;
  tools: McpTool[];
  /** Optional MCP-only listener beyond loopback. Absent on older engines. */
  remote?: McpRemoteState;
}

export interface McpRemoteState {
  available: boolean;
  /** Remote access is switched on (it may still have failed to bind). */
  active?: boolean;
  running?: boolean;
  host?: string | null;
  port?: number | null;
  error?: string | null;
  exposed?: boolean;
  /** One per reachable address; several when bound to all interfaces. */
  urls?: string[];
  addresses: BindAddress[];
}

export interface BindAddress {
  host: string;
  label: string;
}

export interface ProxyListenerState {
  id: string;
  host: string;
  port: number;
  running: boolean;
  /** Why the proxy is not listening, when it failed to start. */
  error: string | null;
  /** True when bound beyond loopback, so other machines can reach it. */
  exposed: boolean;
  primary: boolean;
}

export interface ListenerState extends ProxyListenerState {
  addresses: BindAddress[];
}

export interface ListenersState {
  listeners: ProxyListenerState[];
  primary_id: string;
  addresses: BindAddress[];
}

export interface UpstreamState {
  enabled: boolean;
  hops: string[];
  url: string | null;
  authentication: (UpstreamAuthentication | null)[];
}

export interface UpstreamAuthentication {
  username: string;
  password_set: boolean;
}

export interface UpstreamAuthenticationInput {
  username: string;
  password?: string;
}

export interface EgressIpObservation {
  id: number;
  family: 4 | 6;
  ip: string;
  first_seen_at: number;
  last_seen_at: number;
  check_count: number;
  observer_url: string;
}

export interface EgressIpState {
  enabled: boolean;
  interval_seconds: 60 | 180 | 300;
  ipv4_url: string;
  ipv6_url: string;
  blocked_by_lockdown: boolean;
  last_checked_at: number | null;
  last_success_at: number | null;
  errors: { ipv4: string | null; ipv6: string | null };
  current: { ipv4: EgressIpObservation | null; ipv6: EgressIpObservation | null };
  history: EgressIpObservation[];
  poll_seconds?: number;
  pin?: EgressPinState;
}

export type EgressPinReason = 'lockdown' | 'unverified' | 'mismatch';

export interface EgressPinState {
  enabled: boolean;
  ipv4: string | null;
  ipv6: string | null;
  allowed: boolean;
  reason: EgressPinReason | null;
  mismatch: { ipv4: string | null; ipv6: string | null };
  /** Addresses confirmed by the latest observation round, offered for pinning. */
  candidates: { ipv4: string | null; ipv6: string | null };
}

export interface TlsState {
  profile: string;
  custom_ciphers: string | null;
  ciphers: string | null;
  selected_ciphers: string[];
  supported_ciphers: TlsCipherOption[];
  /** OpenSSL offers these independently; set_ciphers cannot reorder them. */
  tls13_ciphers: string[];
  available: TlsProfileOption[];
}

export interface TlsCipherOption {
  name: string;
  protocol: string;
  strength_bits: number;
  recommended: boolean;
}

/** Exact hosts whose upstream certificate is deliberately not verified. */
export interface TlsExceptionsState {
  hosts: string[];
}

/** Project-local escape hatch that skips every upstream certificate check. */
export interface TlsInsecureState {
  enabled: boolean;
}

export interface TlsTrustState {
  system_trust: 'macos' | 'windows' | 'linux' | 'certifi';
  certificates: {
    subject: string;
    expires_at: string;
    sha256: string;
    valid: boolean;
  }[];
}
