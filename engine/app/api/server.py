"""FastAPI application: REST routes + WebSocket flow stream."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.middleware.base import RequestResponseEndpoint
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import __version__, charset, startup_progress
from ..compact_progress import CompactProgress, CompactRates
from ..addons.intercept import InterceptError
from ..addons.match_replace import MatchReplaceError, preview as preview_match_replace
from ..addons.replay import (
    MAX_HEX_BODY_BYTES,
    ReplayError,
    build_flow,
    build_hex_flow,
    encode_replay_body,
    render_raw,
)
from ..addons.websocket_proxy import WebSocketProxyError
from ..addons.codecs import (
    ChainStep,
    CodecError,
    available_codecs,
    compare,
    run_chain,
)
from ..addons.fuzzer import (
    DEFAULT_CONCURRENCY,
    RunSpeed,
    FuzzerError,
    find_positions,
    strip_markers,
)
from ..db.payloads import PayloadSetError, parse_payloads
from .. import wordlists
from ..addons.plugins import PluginError
from ..addons.scanner import MAX_SCAN_BODY_BYTES, ScannerError, request_snapshot
from ..plugin_registry import PluginApiError
from ..plugin_packages import (
    MAX_ARCHIVE_BYTES,
    PluginPackageError,
    file_sha256,
    load_manifest,
)
from ..plugin_catalogue import PluginCatalogueError
from ..plugin_samples import bundled_sample_archive, bundled_samples
from .. import codegen
from .. import inspector
from ..build_info import build_info
from ..burp_import import BurpImportPlan, convert_burp_settings, is_burp_settings
from ..lockdown import BLOCKED_DETAIL, PROJECT_SETTING, SCOPE_EGRESS_SETTING, LockdownBlocked, LockdownPolicy
from ..tls_exceptions import TLS_EXCEPTIONS_SETTING, TLS_INSECURE_SETTING
from ..tls_trust import TRUSTED_CA_SETTING
from ..http_protocol import HttpMode
from .. import diagnostics, updates
from ..addons.scope import ScopeError, rule_from_url
from .. import browser, ca_trust, cookie_import
from ..config import Settings
from ..mcp.remote import (
    MCP_REMOTE_SETTING, RemoteListenerError, RemoteMcpApp, RemoteMcpListener, is_loopback,
)
from ..management import valid_management_host
from ..content_encoding import (
    AUTO_DECOMPRESS_SETTING,
    auto_decompress_enabled,
    content_encoding,
    decode_content_prefix,
)
from ..decoded_body_cache import DecodedBodyCache
from ..egress_ip import EgressIpConfig, EgressIpMonitor, EgressPinConflict
from ..media_storage import MEDIA_BODY_LIMIT_SETTING, MAX_MEDIA_BODY_LIMIT_MB
from ..ui_bridge import MAX_CAPTURE_BYTES
from ..db.store import ANNOTATION_COLORS, FlowStore
from ..db.compact_bodies import BodyCleanupFilter, ResponseContent
from ..db.database_import import SQLITE_HEADER, PreparedDatabase, prepare_database
from ..events import EventBroker
from ..processes import list_processes
from ..proxy import ProxyEngine, ProxyStartError, bindable_addresses, local_capture_state
from ..preview import (
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_STYLESHEETS,
    MAX_PREVIEW_STYLESHEET_URL,
    captured_stylesheets,
    response_preview,
)
from .disconnect import until_disconnected
from .history import history_page

logger = logging.getLogger(__name__)

# One definition of what counts as a secret, shared with the MCP server
# and the code generators. There were three lists, and the shortest of
# them left a real x-goog-api-key on screen.
SENSITIVE_HEADERS = codegen.SECRET_HEADERS
# Flows per batch in a streamed JSON export; each batch is decoded off the loop.
EXPORT_BATCH_SIZE = 200

# Bearer token MCP clients must send. Absent means no MCP authentication,
# which is the default. A local secret: never exported or imported.
MCP_AUTH_TOKEN_SETTING = "mcp_auth_token"
MCP_ENABLED_SETTING = "mcp_enabled"
LOCAL_TRUST_SETTINGS = (
    MCP_AUTH_TOKEN_SETTING, MCP_REMOTE_SETTING,
    TRUSTED_CA_SETTING, TLS_EXCEPTIONS_SETTING, TLS_INSECURE_SETTING,
)
# A detail pane is an inspection window, not a bulk-body transport.  The raw
# bytes remain in SQLite and can be fetched in explicit chunks below.
FLOW_BODY_PREVIEW_BYTES = 256 * 1024
MAX_FLOW_BODY_CHUNK_BYTES = 256 * 1024
# Later chunks of a compressed body are cut from one cached decoded copy.  Bound
# the stored input decoded for that, the decoded copy, and the whole cache.
MAX_DECODED_CHUNK_SOURCE_BYTES = 32 * 1024 * 1024
MAX_DECODED_CHUNK_END_BYTES = 64 * 1024 * 1024
DECODED_BODY_CACHE_BYTES = 64 * 1024 * 1024
# Loading a bigger request into a textarea is itself a UI denial of service.
# Never truncate it silently: reject the editable transfer instead.
MAX_REPLAY_EDITOR_REQUEST_BYTES = 16 * 1024 * 1024
# Replay tabs already persist at most this much response text.  Apply the same
# budget before JSON serialization, not after the browser received it.
REPLAY_RESPONSE_PREVIEW_BYTES = 256 * 1024


def _display_charset(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return charset.selectable(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="unsupported charset") from exc


def _content_type(headers: list[tuple[str, str]] | None) -> str | None:
    return next(
        (value for name, value in headers or [] if name.lower() == "content-type"),
        None,
    )


class InterceptRulesPatch(BaseModel):
    enabled: bool | None = None
    intercept_requests: bool | None = None
    intercept_responses: bool | None = None
    host_filter: str | None = None


class PreviewStylesheetsBody(BaseModel):
    urls: list[Annotated[str, Field(max_length=MAX_PREVIEW_STYLESHEET_URL)]] = Field(
        max_length=MAX_PREVIEW_STYLESHEETS,
    )


class ForwardBody(BaseModel):
    method: str | None = None
    path: str | None = None
    host: str | None = None
    port: int | None = None
    request_headers: list[list[str]] | None = None
    request_body: str | None = None
    status_code: int | None = None
    reason: str | None = None
    response_headers: list[list[str]] | None = None
    response_body: str | None = None


class HttpProtocolPatch(BaseModel):
    mode: HttpMode


class ReplayRequest(BaseModel):
    url: str
    method: str = "GET"
    headers: list[list[str]] = []
    body: str = ""
    body_hex: str | None = Field(default=None, max_length=2 * MAX_HEX_BODY_BYTES)
    http_version: str = "HTTP/1.1"
    http_mode: HttpMode | None = None
    auto_content_length: bool = True
    timeout: float = 30.0


class ReplayBodyPreview(BaseModel):
    headers: list[tuple[str, str]]
    body: str = Field(max_length=MAX_HEX_BODY_BYTES)


class MatchReplaceBody(BaseModel):
    rules: list[dict[str, Any]] = []


class MatchReplacePreviewBody(MatchReplaceBody):
    phase: str
    raw: str


class BodyDisplayPatch(BaseModel):
    auto_decompress: bool


class CaptureStoragePatch(BaseModel):
    media_body_limit_mb: int = Field(ge=0, le=MAX_MEDIA_BODY_LIMIT_MB, strict=True)


class LockdownPatch(BaseModel):
    enabled: bool


class ClientErrorBody(BaseModel):
    """An error the UI caught, posted so it survives a reload."""

    kind: str = Field(default="Error", max_length=200)
    message: str = Field(default="", max_length=diagnostics.MAX_FIELD_CHARS)
    stack: str = Field(default="", max_length=diagnostics.MAX_FIELD_CHARS)
    component_stack: str = Field(default="", max_length=diagnostics.MAX_FIELD_CHARS)
    where: str = Field(default="", max_length=200)


class EgressIpPatch(BaseModel):
    enabled: bool
    interval_seconds: int = Field(strict=True)
    ipv4_url: str
    ipv6_url: str


class EgressPinPatch(BaseModel):
    enabled: bool
    ipv4: str | None = None
    ipv6: str | None = None


class EgressIpEstimatesBody(BaseModel):
    flow_ids: list[str] = Field(max_length=1000)


class WebSocketRulesPatch(BaseModel):
    enabled: bool | None = None
    client_messages: bool | None = None
    server_messages: bool | None = None


class WebSocketForwardBody(BaseModel):
    content: str
    encoding: str = "utf-8"


class WebSocketRepeatBody(WebSocketForwardBody):
    connection_id: str
    to_client: bool = False
    is_text: bool = True


class CodegenBody(BaseModel):
    """A request to render as code.

    Either a stored flow (flow_id) or one being edited in Replay or
    Fuzzer, which has no id yet.
    """

    kind: str
    flow_id: str | None = None
    url: str = ""
    method: str = "GET"
    headers: list[list[str]] = []
    body: str = ""


class DeleteSubtree(BaseModel):
    host: str = Field(min_length=1)
    port: int | None = None
    port_is_null: bool = False
    scheme: str | None = None
    path_prefix: str | None = None


class DeleteFlowsBody(BaseModel):
    """What to remove from the history.

    Either a set of ids, or the subtree a site map folder stands for.
    Sending ids for a subtree would mean listing thousands of them to
    describe something the database can select itself.
    """

    ids: list[str] = Field(default_factory=list)
    subtrees: list[DeleteSubtree] = Field(default_factory=list)
    host: str | None = None
    port: int | None = None
    port_is_null: bool = False
    scheme: str | None = None
    path_prefix: str | None = None


class CompactSite(BaseModel):
    scheme: str | None
    host: str | None
    port: int | None
    flows: int = Field(gt=0)


class CompactProjectBody(BaseModel):
    sites: list[CompactSite] = Field(default_factory=list)
    operation_id: UUID | None = None


class CompactBodyFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_at: float | None = Field(default=None, allow_inf_nan=False)
    end_before: float | None = Field(default=None, allow_inf_nan=False)
    content: ResponseContent = "all"
    min_bytes: int = Field(default=1, ge=1, le=2**53 - 1)
    keep_bookmarks: bool = True

    @model_validator(mode="after")
    def check_dates(self) -> CompactBodyFilters:
        if self.start_at is not None and self.end_before is not None and self.start_at >= self.end_before:
            raise ValueError("the end of the date range must follow its start")
        return self


class CompactResponsesBody(BaseModel):
    filters: CompactBodyFilters
    token: str = Field(pattern=r"^[0-9a-f]{64}$")
    flows: int = Field(gt=0)
    reclaim: bool = False
    operation_id: UUID | None = None


class SearchIndexPatch(BaseModel):
    index_bodies: bool
    operation_id: UUID | None = None


class ScopeRuleBody(BaseModel):
    kind: str = "include"
    host: str = "*"
    path: str = "*"
    protocol: str = "any"
    port: int | None = None
    match_type: str = "glob"
    enabled: bool = True


class ScopeRulePatch(BaseModel):
    kind: str | None = None
    host: str | None = None
    path: str | None = None
    protocol: str | None = None
    port: int | None = None
    match_type: str | None = None
    enabled: bool | None = None


class ScopeFromUrl(BaseModel):
    url: str
    kind: str = "include"
    prefix: bool = True
    regex: bool = False


class CaptureRestriction(BaseModel):
    restrict_capture: bool


class FuzzRunBody(BaseModel):
    http_mode: HttpMode | None = None
    auto_content_length: bool = True
    use_host_header: bool = False
    url: str
    template: str
    mode: str = "single_position"
    payload_sets: list[list[str]] = []
    #: Ids of saved sets, used for any position a literal list does not
    #: cover. Saves posting a 30,000 line wordlist with every run.
    payload_set_ids: list[str] = []
    concurrency: int | None = None
    delay: float | None = None


class PayloadSetBody(BaseModel):
    name: str
    #: One payload per line, which is the shape a wordlist already has.
    payloads: str
    source: str | None = None


class PayloadSetRename(BaseModel):
    name: str


class WordlistImportBody(BaseModel):
    list_id: str
    #: Defaults to the wordlist's own name when not given.
    name: str | None = None


class PositionsBody(BaseModel):
    template: str


class ChainStepBody(BaseModel):
    codec: str
    direction: str = "decode"


class DecodeBody(BaseModel):
    value: str
    steps: list[ChainStepBody] = []


class InspectBody(BaseModel):
    value: str
    # The edited text, for /api/inspect/apply.
    text: str | None = None
    charset: str | None = None
    # None means automatic layer detection. A list applies exactly these
    # decoders in order and is reversed when an edit is written back.
    decode_steps: list[str] | None = None
    # Where the value came from: the raw request it was selected in, and
    # whether that part is form-encoded (so "+" means a space).
    request: str = ""
    form: bool = False
    locale: str = ""
    preferred: str = ""


# A selection is a value, not a capture; anything this large is a whole
# body, which the Inspector has no business re-encoding in one request.
INSPECT_LIMIT = 1_000_000


class CompareBody(BaseModel):
    left: str
    right: str
    mode: str = "word"


class PluginSettingsPatch(BaseModel):
    values: dict[str, Any]


class PluginActionBody(BaseModel):
    context: dict[str, Any] = {}


class PluginPayloadGeneratorBody(BaseModel):
    options: dict[str, Any] = {}


class PluginPayloadProcessorBody(BaseModel):
    value: str
    context: dict[str, Any] = {}


class PluginMessageViewRenderBody(BaseModel):
    message: dict[str, Any]


class PluginMessageViewApplyBody(BaseModel):
    text: str
    message: dict[str, Any]


class PluginDevelopmentInstall(BaseModel):
    path: str


class PluginCatalogueSourceBody(BaseModel):
    id: str
    title: str
    url: str
    public_key: str
    key_id: str | None = None
    enabled: bool = True


class PluginCatalogueSourcesBody(BaseModel):
    sources: list[PluginCatalogueSourceBody] = Field(default_factory=list)


class PluginCatalogueInstallBody(BaseModel):
    source: str
    plugin: str
    version: str | None = None
    enable: bool = True


class PluginRollbackBody(BaseModel):
    version: str | None = None


class IssueStatusPatch(BaseModel):
    status: str


class ActiveScanBody(BaseModel):
    check_ids: list[str] = []
    concurrency: int = 3
    requests_per_second: float = 5.0


def redact_headers(
    headers: list[tuple[str, str]] | None, *, reveal: bool = False
) -> list[tuple[str, str]] | None:
    """Redact sensitive header values unless explicitly opted in (codex.md §10)."""
    if headers is None:
        return None
    if reveal:
        return headers
    return [
        (k, "<redacted>" if codegen.is_secret_header(k) else v) for k, v in headers
    ]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    startup_progress.report("database")
    store = FlowStore(settings.db_path)
    compact_progress = CompactProgress(
        wal_path=None if store.path == ":memory:" else Path(f"{store.path}-wal"),
        rates=CompactRates(settings.data_dir / "compact-rates.json"),
    )
    lockdown = LockdownPolicy.from_env(store)
    diagnostics_log = diagnostics.Diagnostics.from_env(settings.data_dir)
    diagnostics.install(diagnostics_log)

    # Notable (non per-flow) events are persisted for the Logger tab.
    LOGGED_EVENTS = (
        "engine.",
        "intercept.rules",
        "scope.changed",
        "plugins.changed",
        "issues.",
        "scanner.",
        "fuzzer.started",
        "fuzzer.finished",
        "flows.cleared",
        "flows.deleted",
    )

    def _log_event(event_type: str, data: Any) -> None:
        if not event_type.startswith(LOGGED_EVENTS):
            return
        try:
            store.log_event(time.time(), "info", f"{event_type} {data}"[:2000])
        except Exception:  # pragma: no cover - logging must never break
            logger.exception("failed to log event %s", event_type)

    broker = EventBroker(on_publish=_log_event)
    startup_progress.report("engine")
    engine = ProxyEngine(settings, store, broker, lockdown)
    egress_ip = EgressIpMonitor(
        store, lockdown, engine.product_route_proxy_url, engine.egress_pin,
    )

    # Built below, then started by the lifespan (its session manager needs a
    # running task group before it can serve requests).
    mcp_app: Any | None = None
    # Optional MCP-only listener beyond loopback; see app/mcp/remote.py.
    mcp_remote: RemoteMcpListener | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A proxy that cannot bind must not take the API down with it.
        # Otherwise a port already held by another tool leaves the user with
        # a dead window and no way to change the port from inside the app.
        diagnostics.install_loop_handler(diagnostics_log)
        startup_progress.report("proxy")
        try:
            await engine.start()
        except ProxyStartError as exc:
            engine.start_error = str(exc)
            logger.error("proxy did not start: %s", exc)
        await egress_ip.start()
        async with contextlib.AsyncExitStack() as stack:
            if mcp_app is not None and hasattr(mcp_app, "router"):
                await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
            startup_progress.report("api")
            await start_saved_remote_mcp()
            loop = asyncio.get_running_loop()

            def prepare_stop_from_thread(timeout: float) -> None:
                """Let the watchdog thread prepare a hard exit."""
                asyncio.run_coroutine_threadsafe(engine.prepare_stop(), loop).result(timeout)

            app.state.prepare_stop_from_thread = prepare_stop_from_thread
            try:
                yield
            finally:
                app.state.prepare_stop_from_thread = None
                if mcp_remote is not None:
                    await mcp_remote.stop()
                await egress_ip.stop()
                mcp_server = getattr(app.state, "mcp", None)
                if mcp_server is not None:
                    await mcp_server.close_plugin_tools()
                await engine.stop()
                store.close()

    app = FastAPI(title="Lanius Engine", version=__version__, lifespan=lifespan)

    @app.exception_handler(LockdownBlocked)
    async def lockdown_blocked(_request: Request, _error: LockdownBlocked) -> JSONResponse:
        return JSONResponse(status_code=423, content={"detail": BLOCKED_DETAIL})

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, error: Exception) -> JSONResponse:
        # Starlette still re-raises after this, so the log keeps its traceback.
        await asyncio.to_thread(
            diagnostics_log.record_exception,
            "engine", error, {"where": f"{request.method} {request.url.path}"},
        )
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

    def mcp_enabled() -> bool:
        return not settings.disable_mcp and store.get_setting(MCP_ENABLED_SETTING) != "0"

    # MCP over streamable HTTP, on the same local-only port (codex.md §10).
    app.state.mcp = None
    if not settings.disable_mcp:
        try:
            from ..mcp import build_server as build_mcp
            from ..mcp import transport_security

            mcp_server = build_mcp(store, engine)
            mcp_app = mcp_server.streamable_http_app(
                transport_security=transport_security()
            )
            app.mount("/mcp", mcp_app)
            app.state.mcp = mcp_server
            mcp_remote = RemoteMcpListener(
                RemoteMcpApp(
                    mcp_app,
                    token=lambda: store.get_setting(MCP_AUTH_TOKEN_SETTING) or None,
                    enabled=lambda: mcp_enabled(),
                    loopback_authority=lambda: f"127.0.0.1:{settings.api_port}",
                ),
                log_level=settings.log_level,
            )
            # Proxy, Replay and upstream CONNECT must not reach it either.
            engine.management_guard.extra_listeners = lambda: (
                [(mcp_remote.host, mcp_remote.port)]
                if mcp_remote is not None and mcp_remote.running
                and mcp_remote.host is not None and mcp_remote.port is not None
                else []
            )
        except Exception:  # pragma: no cover - MCP is optional
            logger.warning("MCP server unavailable", exc_info=True)

    @app.middleware("http")
    async def guard_mcp(request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if path != "/mcp" and not path.startswith("/mcp/"):
            return await call_next(request)
        if settings.disable_mcp:
            return JSONResponse({"detail": "MCP is disabled at startup"}, status_code=403)
        if mcp_app is not None:
            if not mcp_enabled():
                return JSONResponse(
                    {"detail": "MCP is turned off in Settings"}, status_code=403
                )
            # Optional bearer authentication. MCP stays open by default so
            # local agents connect without setup; a token keeps out other
            # OS users and local pages that can reach loopback.
            expected = store.get_setting(MCP_AUTH_TOKEN_SETTING)
            if expected and request.method != "OPTIONS":
                given = request.headers.get("authorization") or ""
                if not (
                    given.startswith("Bearer ")
                    and secrets.compare_digest(
                        given.removeprefix("Bearer ").encode(), expected.encode()
                    )
                ):
                    return JSONResponse(
                        {"detail": "MCP authentication required"},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
        return await call_next(request)
    # Two callers, both local. The dev UI (vite) is served over http on a
    # localhost port. The desktop window is not: its documents come from the
    # bundle, so the webview sends "tauri://localhost" on macOS and Linux and
    # "http://tauri.localhost" on Windows. Keep the https form too for custom
    # protocol configurations. Without those the shipped app
    # gets a 200 the webview then refuses to hand over, which surfaces as
    # "Load failed" with nothing wrong on the server.
    allowed_origins = (
        r"(http://(127\.0\.0\.1|localhost):5173"
        r"|tauri://localhost"
        r"|https?://tauri\.localhost)"
    )
    allowed_origin = re.compile(allowed_origins)
    cookie_extension_origin = re.compile(r"chrome-extension://[a-p]{32}")
    cookie_extension_path = "/api/browser/cookies/extension-import"
    cookie_ticket: dict[str, Any] = {}
    cookie_import_lock = asyncio.Lock()

    def valid_api_token(value: str | None) -> bool:
        expected = settings.api_token
        if expected is None or value is None or not value.startswith("Bearer "):
            return expected is None
        return secrets.compare_digest(value.removeprefix("Bearer "), expected)

    @app.middleware("http")
    async def require_api_token(request: Request, call_next: Any) -> Any:
        """Protect capture data from unrelated local pages and processes.

        Sandboxed plugin UI files are URL-loaded resources, so they cannot
        attach an Authorization header. They expose no capture data; every
        other API route still requires the token.
        """
        path = request.url.path
        public_resource = request.method in {"GET", "HEAD"} and path.startswith(
            "/api/plugin-ui/"
        )
        extension_import = request.method == "POST" and path == cookie_extension_path
        if (
            settings.api_token is not None
            and path.startswith("/api/")
            and request.method != "OPTIONS"
            and not public_resource
            and not extension_import
            and not valid_api_token(request.headers.get("authorization"))
        ):
            return JSONResponse(
                {"detail": "API authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)

    @app.middleware("http")
    async def refuse_cross_site_writes(request: Any, call_next: Any) -> Any:
        """Stop other sites driving the API from the user's browser.

        CORS only hides responses; a page can still fire a no-preflight
        POST (for example a plugin archive to /api/plugins/install). Browsers
        always send Origin on such requests, so any foreign one is refused.
        Local tools that send no Origin are unaffected.
        """
        origin = request.headers.get("origin")
        extension_import = (
            request.url.path == cookie_extension_path
            and request.method == "POST"
            and origin is not None
            and cookie_extension_origin.fullmatch(origin)
        )
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and origin is not None
            and not allowed_origin.fullmatch(origin)
            and not extension_import
        ):
            return JSONResponse(
                {"detail": "cross-origin request refused"}, status_code=403
            )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=allowed_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def require_management_host(request: Request, call_next: Any) -> Any:
        if not valid_management_host(request, settings):
            return JSONResponse({"detail": "Host refused"}, status_code=400)
        return await call_next(request)

    app.state.settings = settings
    app.state.store = store
    app.state.broker = broker
    app.state.engine = engine
    app.state.lockdown = lockdown
    app.state.diagnostics = diagnostics_log
    app.state.egress_ip = egress_ip

    async def _apply_lockdown_to_plugins(locked: bool) -> None:
        """Plugins are arbitrary Python, so they follow the mode both ways."""
        if locked:
            await engine.plugins.suspend_for_lockdown()
        else:
            await engine.plugins.resume_after_lockdown()

    @app.get("/api/lockdown")
    async def lockdown_status() -> dict[str, Any]:
        return lockdown.status()

    @app.put("/api/lockdown/project")
    async def set_project_lockdown(body: LockdownPatch) -> dict[str, Any]:
        async with engine.project_lock:
            was_scope_egress = lockdown.scope_egress_effective
            result = lockdown.set_project(body.enabled)
            egress_ip.policy_changed()
            await _apply_lockdown_to_plugins(result["effective"])
            if was_scope_egress != result["scope_egress_effective"]:
                await engine.restart_for_scope_egress()
            broker.publish("lockdown.changed", result)
            return result

    @app.get("/api/egress-ip")
    async def egress_ip_state(
        history_limit: int = Query(20, ge=1, le=1000),
    ) -> dict[str, object]:
        return await asyncio.to_thread(egress_ip.state, history_limit=history_limit)

    @app.put("/api/egress-ip")
    async def set_egress_ip(payload: EgressIpPatch) -> dict[str, object]:
        try:
            await egress_ip.configure(EgressIpConfig(
                enabled=payload.enabled,
                interval_seconds=payload.interval_seconds,
                ipv4_url=payload.ipv4_url,
                ipv6_url=payload.ipv6_url,
            ))
        except EgressPinConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return await asyncio.to_thread(egress_ip.state)

    @app.put("/api/egress-ip/pin")
    async def set_egress_pin(payload: EgressPinPatch) -> dict[str, object]:
        """Only let user traffic leave while the public IP is the pinned one."""
        try:
            egress_ip.set_pin(payload.enabled, payload.ipv4, payload.ipv6)
        except EgressPinConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return await asyncio.to_thread(egress_ip.state)

    @app.post("/api/egress-ip/estimates")
    async def egress_ip_estimates(payload: EgressIpEstimatesBody) -> dict[str, str | None]:
        return await asyncio.to_thread(store.estimate_egress_ips, payload.flow_ids)

    @app.put("/api/lockdown/scope-egress")
    async def set_scope_egress(body: LockdownPatch) -> dict[str, Any]:
        async with engine.project_lock:
            was_effective = lockdown.scope_egress_effective
            result = lockdown.set_scope_egress(body.enabled)
            if was_effective != result["scope_egress_effective"]:
                await engine.restart_for_scope_egress()
            broker.publish("lockdown.changed", result)
            return result

    @app.post("/api/prepare-stop")
    async def prepare_stop() -> dict[str, Any]:
        """End all traffic and save captures, so the engine may be killed.

        The desktop shell calls this right before it stops the engine.
        SQLite in WAL mode keeps every committed write through a hard kill;
        only the capture queue and pending raw TCP saves live in memory.
        The proxy no longer accepts traffic afterwards; this is meant only
        for a stop that follows at once.
        """
        await engine.prepare_stop()
        return {"ready": True}

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        primary_listener = engine.listener_state()
        listener_states = engine.listeners_state()["listeners"]
        return {
            "version": __version__,
            "proxy": {
                "running": primary_listener["running"],
                "host": settings.proxy_host,
                "port": settings.proxy_port,
                # Why it is not running, when that is known.
                "error": primary_listener["error"],
                "listener_count": len(listener_states),
                "active_listeners": sum(
                    1 for listener in listener_states if listener["running"]
                ),
            },
            "flows": await asyncio.to_thread(store.count),
            "search_index_bodies": await asyncio.to_thread(store.search_index_bodies),
            "capture_writer": engine.capture.writer_status(),
            "subscribers": broker.subscriber_count,
            "db_path": str(settings.db_path),
            "intercept": engine.intercept.rules.as_dict(),
            "paused": len(engine.intercept.paused),
            # Per-mode state: a mode can fail while the engine stays up.
            "modes": engine.mode_status(),
            "local_capture": {
                **local_capture_state(),
                "spec": engine.local_capture_spec(),
            },
        }

    @app.get("/api/dashboard")
    async def dashboard(
        top: int = Query(8, ge=1, le=50),
        window: float = Query(300.0, gt=0),
    ) -> dict[str, Any]:
        """Everything the Dashboard tab needs, in one round trip."""
        data = await asyncio.to_thread(store.dashboard, top, window)
        primary_listener = engine.listener_state()
        listener_states = engine.listeners_state()["listeners"]
        return {
            **data,
            "fuzzer_runs": [
                run.summary() for run in engine.fuzzer.runs.values()
                if run.status in ("pending", "running")
            ],
            "proxy": {
                "running": primary_listener["running"],
                "host": settings.proxy_host,
                "port": settings.proxy_port,
                "listener_count": len(listener_states),
                "active_listeners": sum(
                    1 for listener in listener_states if listener["running"]
                ),
            },
            "intercept_enabled": engine.intercept.rules.enabled,
            "paused": len(engine.intercept.paused),
            "version": __version__,
            # A mode can be down, or local capture can be waiting for
            # approval, while the engine itself looks healthy. The
            # dashboard is where a user would notice.
            "modes": engine.mode_status(),
            "local_capture": {
                **local_capture_state(),
                "spec": engine.local_capture_spec(),
            },
        }

    # --- workspace: what you were working on ------------------------------

    @app.get("/api/workspace/{key}")
    async def get_workspace(key: str) -> dict[str, Any]:
        """Saved state for one part of the UI, e.g. the Replay tabs."""
        return {"key": key, "value": await asyncio.to_thread(store.get_workspace, key)}

    @app.put("/api/workspace/{key}")
    async def put_workspace(key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Autosave. The UI writes here as you work, so closing Lanius does
        not throw away the requests you had open."""
        if "value" not in payload:
            raise HTTPException(status_code=422, detail="payload needs a value")
        await asyncio.to_thread(store.set_workspace, key, payload["value"])
        return {"ok": True, "key": key}

    # --- project export and import ----------------------------------------

    @app.get("/api/project/export")
    async def export_project(include_flows: bool = True) -> Response:
        """The whole project as one document.

        Flows are optional because a long capture dwarfs everything else,
        and sharing a scope and a set of Replay requests is the common
        case.
        """
        if include_flows and await asyncio.to_thread(store.count) > 100_000:
            raise HTTPException(
                status_code=413,
                detail="JSON export is limited to 100,000 flows; use the complete SQLite backup",
            )
        exported_settings = await asyncio.to_thread(store.all_settings)
        # JSON projects are designed to be shared. Keep proxy passwords local;
        # a complete SQLite backup remains an exact, credential-bearing backup.
        exported_settings.pop(ProxyEngine.UPSTREAM_AUTH_SETTING, None)
        exported_settings.pop(MCP_AUTH_TOKEN_SETTING, None)
        data: dict[str, Any] = {
            "format": "lanius-project",
            "version": 1,
            "exported_at": time.time(),
            "engine_version": __version__,
            "scope": await asyncio.to_thread(store.list_scope_rules),
            "workspace": await asyncio.to_thread(store.all_workspace),
            "settings": exported_settings,
            "search_index_bodies": await asyncio.to_thread(store.search_index_bodies),
            "issues": await asyncio.to_thread(store.all_issues),
            "fuzzer_runs": await asyncio.to_thread(store.list_fuzzer_runs),
            "egress_ip_observations": await asyncio.to_thread(
                store.all_egress_ip_observations
            ),
        }
        if not include_flows:
            return JSONResponse(jsonable_encoder(data))
        flow_ids = await asyncio.to_thread(store.list_ids, limit=100_000)
        annotations = await asyncio.to_thread(store.all_annotations)

        def encode_flows(ids: list[str]) -> str:
            return ",".join(
                json.dumps(jsonable_encoder({**flow.detail(), **annotations.get(flow.id, {})}))
                for flow in store.get_many(ids)
            )

        async def body() -> AsyncIterator[bytes]:
            # Stream the flows in batches, decoding bodies off the event loop,
            # so a large export neither stalls the proxy nor sits in memory.
            head = json.dumps(jsonable_encoder(data))
            yield f'{head[:-1]}, "flows": ['.encode()
            first = True
            for start in range(0, len(flow_ids), EXPORT_BATCH_SIZE):
                chunk = await asyncio.to_thread(
                    encode_flows, flow_ids[start:start + EXPORT_BATCH_SIZE]
                )
                if chunk:
                    yield (chunk if first else "," + chunk).encode()
                    first = False
            yield b"]}"

        return StreamingResponse(body(), media_type="application/json")

    @app.get("/api/project/backup")
    async def backup_project() -> FileResponse:
        path = await asyncio.to_thread(store.backup_database)
        return FileResponse(
            path, filename="lanius-project.sqlite",
            media_type="application/x-sqlite3",
            background=BackgroundTask(Path(path).unlink, missing_ok=True),
        )

    project_import_lock = engine.project_lock

    async def apply_imported_project(was_locked: bool, was_scope_egress: bool) -> None:
        # Apply policy before reloading plugins or starting the proxy again.
        imported = lockdown.reload()
        lockdown.set_project(was_locked or imported["project_enabled"])
        if was_scope_egress:
            lockdown.set_scope_egress(True)
        engine.reload_route_settings()
        scope = await asyncio.to_thread(engine.scope.reload)
        engine.match_replace.reload()
        engine.scanner.reload()
        await egress_ip.reload()
        await _apply_lockdown_to_plugins(lockdown.enabled)
        if lockdown.scope_egress_effective:
            await engine.restart_for_scope_egress()
        broker.publish("scope.changed", scope.as_dict())

    async def import_sqlite(
        prepared: PreparedDatabase, *, preserve_settings: tuple[str, ...] = LOCAL_TRUST_SETTINGS,
    ) -> dict[str, Any]:
        was_locked = lockdown.project_enabled
        was_scope_egress = lockdown.scope_egress_effective
        was_running = engine.running
        await engine.fuzzer.stop_all()
        await engine.replay.cancel_active()
        await egress_ip.stop()
        await engine.stop()
        warnings = []
        can_resume = True
        try:
            if prepared.settings.get(PROJECT_SETTING) == "1":
                lockdown.set_project(True)
                await _apply_lockdown_to_plugins(True)
            await asyncio.to_thread(
                store.restore_database, prepared.path,
                preserve_settings=preserve_settings,
                keep_enabled=(PROJECT_SETTING, SCOPE_EGRESS_SETTING),
            )
            can_resume = False
            engine.websockets.clear(persist=False)
            engine.fuzzer.reload()
            try:
                await apply_imported_project(was_locked, was_scope_egress)
                can_resume = True
            except Exception as exc:
                logger.exception("could not apply all restored project settings")
                warnings.append(f"Project restored, but the proxy remains stopped: {exc}")
        finally:
            if was_running and can_resume:
                try:
                    await engine.start()
                except Exception as exc:
                    # Restoration already committed. Return success so the UI
                    # reloads imported tabs instead of autosaving stale drafts.
                    warnings.append(f"Project restored, but the proxy could not restart: {exc}")
            await egress_ip.reload()
            await egress_ip.start()
        broker.publish("project.imported", prepared.counts)
        return {"ok": True, **prepared.counts, "warnings": warnings}

    async def import_json(payload: dict[str, Any], burp_plan: BurpImportPlan | None) -> dict[str, Any]:
        was_locked = lockdown.project_enabled
        was_scope_egress = lockdown.scope_egress_effective
        was_running = engine.running
        if burp_plan is None:
            # Shared project files may never write local trust or credentials,
            # even transiently or if a later reload fails.
            settings = payload.get("settings", {})
            if not isinstance(settings, dict):
                raise ValueError("project settings must be an object")
            settings = dict(settings)
            local_settings = (*LOCAL_TRUST_SETTINGS, ProxyEngine.UPSTREAM_AUTH_SETTING)
            for key in local_settings:
                settings.pop(key, None)
            # An import may enable lockdown but must never persist a downgrade,
            # including when a local setting changes while the file is read.
            for key in (PROJECT_SETTING, SCOPE_EGRESS_SETTING):
                if str(settings.get(key)) != "1":
                    settings.pop(key, None)
            payload = {**payload, "settings": settings}
            if "flows" in payload:
                # Build a fresh project: deleting rows in place also copies
                # their freed SQLite pages into the next complete backup.
                with tempfile.TemporaryDirectory(prefix="lanius_project_") as directory:
                    path = Path(directory) / "project.sqlite"

                    def stage() -> PreparedDatabase:
                        with contextlib.closing(FlowStore(path)) as staged:
                            counts = staged.import_project(payload)
                            return PreparedDatabase(path, staged.all_settings(), counts)

                    prepared = await asyncio.to_thread(stage)
                    restored = await import_sqlite(prepared, preserve_settings=local_settings)
                    return {**restored, "source": "lanius", "match_replace": 0, "listeners": 0, "skipped": 0}
        await engine.fuzzer.stop_all()
        await engine.replay.cancel_active()
        await egress_ip.stop()
        await engine.stop()
        imported = False
        try:
            if burp_plan is None:
                counts = await asyncio.to_thread(store.import_project, payload)
            else:
                counts = await asyncio.to_thread(
                    store.import_settings_subset,
                    scope=burp_plan.scope,
                    settings=burp_plan.settings,
                )
            imported = True
            if burp_plan is None:
                engine.fuzzer.reload()
            warnings: list[str] = list(burp_plan.warnings) if burp_plan else []
            can_resume = False
            try:
                await apply_imported_project(was_locked, was_scope_egress)
                can_resume = True
            except Exception as exc:
                logger.exception("could not apply all imported project settings")
                warnings.append(
                    f"Project imported, but the proxy remains stopped: {exc}"
                )
            if was_running and can_resume:
                try:
                    await engine.start()
                except Exception as exc:
                    warnings.append(
                        f"Project imported, but the proxy could not restart: {exc}"
                    )
            broker.publish("project.imported", counts)
            return {
                "ok": True,
                **counts,
                "source": "burp" if burp_plan else "lanius",
                "match_replace": burp_plan.match_replace if burp_plan else 0,
                "listeners": burp_plan.listeners if burp_plan else 0,
                "skipped": burp_plan.skipped if burp_plan else 0,
                "warnings": warnings,
            }
        finally:
            # An invalid upload leaves the old in-memory route intact.
            # Bring it back because we stopped it before the database
            # transaction began. A committed import reports restart
            # failures above instead of silently reverting its route.
            if not imported and was_running and not engine.running:
                with contextlib.suppress(Exception):
                    await engine.start()
            await egress_ip.reload()
            await egress_ip.start()

    async def run_import(
        project: PreparedDatabase | dict[str, Any], burp_plan: BurpImportPlan | None = None,
    ) -> dict[str, Any]:
        async with project_import_lock:
            operation = (
                import_sqlite(project) if isinstance(project, PreparedDatabase)
                else import_json(project, burp_plan)
            )
            task = asyncio.create_task(operation)
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # A disconnect must not release the lock before policy and
                # runtime state have caught up with the committed database.
                await task
                raise

    @app.post("/api/project/import")
    async def import_project(
        request: Request, settings_only: bool = False
    ) -> dict[str, Any]:
        """Import a project, or apply a JSON settings export without its capture."""
        prepared: PreparedDatabase | None = None
        upload_path: Path | None = None
        try:
            # Close before reopening by name: Windows cannot reopen a temp
            # file held with delete-on-close access.
            with tempfile.NamedTemporaryFile(prefix="lanius_import_", suffix=".project", delete=False) as upload:
                upload_path = Path(upload.name)
                async for chunk in request.stream():
                    await asyncio.to_thread(upload.write, chunk)
                await asyncio.to_thread(upload.flush)

            def read_upload() -> Any:
                with open(upload.name, "rb") as source:
                    if source.read(16) == SQLITE_HEADER:
                        if settings_only:
                            raise ValueError(
                                "project settings import only accepts a JSON settings export"
                            )
                        return prepare_database(upload.name)
                    source.seek(0)
                    try:
                        return json.load(source)
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise ValueError("invalid project JSON or SQLite backup") from exc

            read_task = asyncio.create_task(asyncio.to_thread(read_upload))
            try:
                payload = await asyncio.shield(read_task)
            except asyncio.CancelledError:
                # Keep the upload alive until its worker is done, then remove
                # both temporary files even if the client disconnected.
                payload = await read_task
                if isinstance(payload, PreparedDatabase):
                    prepared = payload
                raise
            if isinstance(payload, PreparedDatabase):
                prepared = payload
                return await run_import(prepared)
            burp_plan: BurpImportPlan | None = None
            if settings_only and is_burp_settings(payload):
                burp_plan = convert_burp_settings(payload)
            else:
                if is_burp_settings(payload):
                    raise ValueError(
                        "Burp settings must be opened with the settings importer"
                    )
                if not isinstance(payload, dict) or payload.get("format") != "lanius-project":
                    raise ValueError("not a Lanius project or Burp settings file")
                if payload.get("version") != 1:
                    raise ValueError(f"unsupported project version: {payload.get('version')!r}")
                if settings_only and "flows" in payload:
                    raise ValueError(
                        "project settings import does not accept captured requests"
                    )
            return await run_import(payload, burp_plan)
        except (ValueError, sqlite3.DatabaseError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            if prepared is not None:
                await asyncio.to_thread(prepared.cleanup)
            if upload_path is not None:
                await asyncio.to_thread(upload_path.unlink, missing_ok=True)

    @app.get("/api/project/compact")
    async def compact_preview() -> dict[str, Any]:
        """Show actual file use and exact captured targets before deletion."""
        overview = await asyncio.to_thread(store.compact_overview)
        paths_by_site = await asyncio.to_thread(store.paths_by_site)
        for site in overview["sites"]:
            key = (site["scheme"], site["host"], site["port"])
            paths = {row["path"] for row in paths_by_site.get(key, []) if row.get("path")}
            site["in_scope"] = bool(site["host"]) and any(
                engine.scope.contains(site["scheme"], site["host"], site["port"], path)
                for path in (paths or {"/"})
            )
        return overview

    @app.post("/api/project/compact")
    async def compact_project(payload: CompactProjectBody) -> dict[str, Any]:
        """Delete selected exact sites, then return unused DB pages to disk.

        An empty selection only VACUUMs free pages left by earlier edits.
        Scope, project settings, and saved editor tabs are never cleared.
        """
        if len(payload.sites) > 5000:
            raise HTTPException(status_code=422, detail="too many sites selected")
        selected = {
            (site.scheme, site.host, site.port): site.flows for site in payload.sites
        }
        if len(selected) != len(payload.sites):
            raise HTTPException(status_code=422, detail="duplicate sites selected")
        operation_id = str(payload.operation_id or uuid4())
        if not compact_progress.start(operation_id, sum(selected.values())):
            raise HTTPException(status_code=409, detail="project compaction already running")
        succeeded = False
        reclaim_error = None
        try:
            before = await asyncio.to_thread(store.compact_overview)
            available = {
                (site["scheme"], site["host"], site["port"]): site["flows"]
                for site in before["sites"]
            }
            if not selected.keys() <= available.keys():
                raise HTTPException(status_code=422, detail="a selected site no longer exists")
            selected_bytes = sum(
                site["content_bytes"] or 0
                for site in before["sites"]
                if (site["scheme"], site["host"], site["port"]) in selected
            )
            compact_progress.plan(
                db_bytes=before["db_bytes"],
                live_bytes=before["db_bytes"] - before["reclaimable_bytes"] - selected_bytes,
            )
            compact_progress.update("deleting" if selected else "optimizing")
            try:
                deleted = await asyncio.to_thread(
                    store.delete_sites,
                    [(*key, count) for key, count in selected.items()],
                    lambda done, _total: compact_progress.update("deleting", done),
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            try:
                await asyncio.to_thread(store.reclaim_space, compact_progress.update)
            except (sqlite3.Error, OSError) as exc:
                # Deletion has committed. Report that accurately so the UI does
                # not suggest retrying a destructive action that already ran.
                reclaim_error = str(exc)
                logger.exception("could not compact project database")
            if deleted:
                broker.publish("flows.deleted", {"count": deleted})
            compact_progress.update("refreshing")
            after = await asyncio.to_thread(store.compact_overview)
            succeeded = True
            return {
                "deleted": deleted,
                "before_bytes": before["db_bytes"],
                "after_bytes": after["db_bytes"],
                "reclaimed_bytes": max(0, before["db_bytes"] - after["db_bytes"]),
                "reclaim_error": reclaim_error,
            }
        finally:
            compact_progress.finish(succeeded, reclaim_error=reclaim_error)

    @app.get("/api/project/compact/progress")
    async def compact_project_running() -> dict[str, Any]:
        """The cleanup in progress, if any, so a reloaded window can follow it."""
        return compact_progress.current() or {"active": False}

    @app.get("/api/project/compact/progress/{operation_id}")
    async def compact_project_progress(operation_id: UUID) -> dict[str, Any]:
        snapshot = compact_progress.get(str(operation_id))
        if snapshot is None:
            raise HTTPException(status_code=404, detail="compaction not found")
        return snapshot

    @app.post("/api/project/compact/responses/preview")
    async def preview_response_cleanup(payload: CompactBodyFilters) -> dict[str, Any]:
        if compact_progress.current() is not None:
            raise HTTPException(status_code=409, detail="project compaction already running")
        selection, required, available = await asyncio.to_thread(
            store.preview_response_cleanup, BodyCleanupFilter(**payload.model_dump())
        )
        return {
            **asdict(selection),
            "vacuum_required_bytes": required,
            "vacuum_available_bytes": available,
        }

    async def run_response_cleanup(payload: CompactResponsesBody) -> dict[str, Any]:
        succeeded = False
        reclaim_error = None
        try:
            filters = BodyCleanupFilter(**payload.filters.model_dump())
            before = await asyncio.to_thread(store.project_size)
            rebuild_bytes = before if payload.reclaim else 0
            compact_progress.plan(db_bytes=rebuild_bytes, live_bytes=rebuild_bytes)
            try:
                selection = await asyncio.to_thread(
                    store.remove_response_bodies, filters, payload.token, payload.flows,
                    lambda done: compact_progress.update("deleting", done),
                    check_compaction_space=payload.reclaim,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OSError as exc:
                raise HTTPException(status_code=507, detail=str(exc)) from exc
            except sqlite3.Error as exc:
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                    raise HTTPException(status_code=507, detail="disk full while removing response bodies") from exc
                raise

            broker.publish("flows.responses_removed", {"count": selection.flows})
            if payload.reclaim:
                try:
                    await asyncio.to_thread(store.reclaim_space, compact_progress.update)
                except (sqlite3.Error, OSError) as exc:
                    reclaim_error = str(exc)
                    logger.exception("could not compact project database after response cleanup")
            compact_progress.update("refreshing")
            after = await asyncio.to_thread(store.project_size)
            succeeded = True
            return {
                "removed": selection.flows,
                "body_bytes": selection.body_bytes,
                "reclaimable_body_bytes": selection.reclaimable_body_bytes,
                "before_bytes": before,
                "after_bytes": after,
                "reclaimed_bytes": max(0, before - after) if payload.reclaim else 0,
                "reclaim_error": reclaim_error,
            }
        finally:
            compact_progress.finish(succeeded, reclaim_error=reclaim_error)

    async def run_project_maintenance(
        operation_id: UUID | None, total_flows: int, operation: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        if not compact_progress.start(str(operation_id or uuid4()), total_flows):
            raise HTTPException(status_code=409, detail="project compaction already running")

        async def cleanup() -> dict[str, Any]:
            async with project_import_lock:
                return await operation()

        task = asyncio.create_task(cleanup())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The SQLite worker must finish before import or another
            # cleanup can proceed, even if this client disconnected.
            await task
            raise

    @app.post("/api/project/compact/responses")
    async def compact_responses(payload: CompactResponsesBody) -> dict[str, Any]:
        return await run_project_maintenance(
            payload.operation_id, payload.flows, lambda: run_response_cleanup(payload),
        )

    @app.patch("/api/project/search-index")
    async def update_search_index(payload: SearchIndexPatch) -> dict[str, Any]:
        async def rebuild() -> dict[str, Any]:
            succeeded = False
            try:
                size = await asyncio.to_thread(store.project_size)
                compact_progress.plan(db_bytes=0, live_bytes=0, index_bytes=size)
                compact_progress.update("indexing")
                try:
                    changed = await asyncio.to_thread(store.set_search_index_bodies, payload.index_bodies)
                except sqlite3.Error as exc:
                    if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                        raise HTTPException(status_code=507, detail="disk full while rebuilding the search index") from exc
                    raise
                if changed:
                    broker.publish("search_index.changed", {"index_bodies": payload.index_bodies})
                succeeded = True
                return {"index_bodies": payload.index_bodies, "changed": changed}
            finally:
                compact_progress.finish(succeeded)

        return await run_project_maintenance(payload.operation_id, 0, rebuild)

    @app.get("/api/processes")
    async def processes(visible_only: bool = True) -> dict[str, Any]:
        """Running executables, so capture rules can be picked not typed."""
        items = await asyncio.to_thread(list_processes, visible_only)
        return {"items": items, "count": len(items)}

    @app.post("/api/capture/local")
    async def set_local_capture(payload: dict[str, Any]) -> dict[str, Any]:
        """Turn OS-level capture on or off.

        ``spec`` is a mitmproxy intercept spec: omit it or send null to switch
        capture off, an empty string to capture every process, "curl" to target
        one process, or "!Slack" to exclude one.
        """
        spec = payload.get("spec")
        # Absent or null switches capture off; "" captures every process.
        if spec is not None and not isinstance(spec, str):
            raise HTTPException(status_code=422, detail="spec must be a string")
        try:
            return await engine.set_local_capture(spec)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/tls")
    async def tls_state() -> dict[str, Any]:
        return engine.tls_state()

    @app.post("/api/tls")
    async def set_tls(payload: dict[str, Any]) -> dict[str, Any]:
        """Change the TLS profile used towards the server.

        ``profile`` selects a preset; ``ciphers`` optionally overrides its
        cipher list with an OpenSSL cipher string.
        """
        profile = payload.get("profile")
        if not isinstance(profile, str):
            raise HTTPException(status_code=422, detail="profile must be a string")
        ciphers = payload.get("ciphers")
        if ciphers is not None and not isinstance(ciphers, str):
            raise HTTPException(status_code=422, detail="ciphers must be a string")
        try:
            return await engine.set_tls_profile(profile, ciphers)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/tls/trust")
    async def tls_trust_state() -> dict[str, Any]:
        return engine.tls_trust_state()

    @app.put("/api/tls/trust")
    async def set_tls_trust(payload: dict[str, Any]) -> dict[str, Any]:
        pem = payload.get("ca_pem")
        if not isinstance(pem, str):
            raise HTTPException(status_code=422, detail="ca_pem must be a string")
        try:
            return await engine.set_tls_trust(pem)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, ProxyStartError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/tls/exceptions")
    async def tls_exceptions_state() -> dict[str, Any]:
        return {"hosts": engine.tls_exceptions()}

    @app.put("/api/tls/exceptions")
    async def set_tls_exceptions(payload: dict[str, Any]) -> dict[str, Any]:
        hosts = payload.get("hosts")
        if not isinstance(hosts, list):
            raise HTTPException(status_code=422, detail="hosts must be a list")
        try:
            return await engine.set_tls_exceptions(hosts)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, ProxyStartError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/tls/insecure")
    async def tls_insecure_state() -> dict[str, bool]:
        return {"enabled": engine.tls_insecure()}

    @app.put("/api/tls/insecure")
    async def set_tls_insecure(payload: dict[str, Any]) -> dict[str, bool]:
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=422, detail="enabled must be a boolean")
        try:
            return await engine.set_tls_insecure(enabled)
        except (OSError, ProxyStartError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    BROWSER_PROFILE_SETTING = "browser_profile_dir"

    def browser_profile() -> str | None:
        """The profile directory chosen for this project, if any."""
        return store.get_setting(BROWSER_PROFILE_SETTING) or None

    @app.get("/api/browser")
    async def browser_state() -> dict[str, Any]:
        return browser.state(settings.data_dir, settings.confdir, browser_profile())

    @app.get("/api/browser/cookies")
    async def browser_cookie_import_state() -> dict[str, Any]:
        """List local source profiles and available Lanius browser targets."""
        return await asyncio.to_thread(
            cookie_import.state, settings.data_dir, browser_profile()
        )

    @app.post("/api/browser/cookies/import")
    async def import_browser_cookies(payload: dict[str, Any]) -> dict[str, int]:
        """Copy cookies locally; decrypted values never enter an HTTP response."""
        source = payload.get("source_profile")
        target = payload.get("target_browser")
        if not isinstance(source, str) or not source or not isinstance(target, str) or not target:
            raise HTTPException(status_code=422, detail="source_profile and target_browser are required")
        try:
            async with cookie_import_lock:
                return await asyncio.to_thread(
                    cookie_import.import_cookies,
                    source, target, settings.data_dir, browser_profile(),
                )
        except cookie_import.CookieImportError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/browser/cookies/extension")
    async def cookie_exporter_extension() -> Response:
        """Download the bundled extension; it sends only to local Lanius."""
        try:
            archive = await asyncio.to_thread(cookie_import.exporter_archive)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="cookie extension is unavailable") from exc
        return Response(
            archive, media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="lanius-cookie-transfer.zip"'},
        )

    @app.post("/api/browser/cookies/extension-ticket")
    async def cookie_extension_ticket(payload: dict[str, Any]) -> dict[str, Any]:
        target = payload.get("target_browser")
        if not isinstance(target, str):
            raise HTTPException(status_code=422, detail="target_browser is required")
        if cookie_ticket.get("phase") == "importing":
            raise HTTPException(status_code=409, detail="a cookie import is already running")
        try:
            await asyncio.to_thread(
                cookie_import._checked_target, target, settings.data_dir, browser_profile(),
            )
        except cookie_import.CookieImportError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if cookie_ticket.get("phase") == "importing":
            raise HTTPException(status_code=409, detail="a cookie import is already running")
        secret = secrets.token_urlsafe(24)
        cookie_ticket.clear()
        cookie_ticket.update({"secret": secret, "target": target,
                              "expires": time.monotonic() + 300, "phase": "waiting"})
        return {"code": f"{settings.api_port}:{secret}", "expires_seconds": 300}

    @app.get("/api/browser/cookies/extension-ticket")
    async def cookie_extension_ticket_status() -> dict[str, Any]:
        if cookie_ticket.get("phase") == "waiting" and time.monotonic() > cookie_ticket["expires"]:
            cookie_ticket["phase"] = "expired"
            cookie_ticket["secret"] = ""
        return {"phase": cookie_ticket.get("phase", "idle"),
                "result": cookie_ticket.get("result"), "error": cookie_ticket.get("error")}

    @app.post(cookie_extension_path)
    async def cookie_extension_import(request: Request) -> dict[str, Any]:
        """One-use local handoff from the source browser extension."""
        maximum = 32 * 1024 * 1024
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > maximum:
                raise HTTPException(status_code=413, detail="cookie transfer is too large")
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(status_code=422, detail="invalid cookie transfer") from exc
        secret = payload.get("code") if isinstance(payload, dict) else None
        if (
            cookie_ticket.get("phase") != "waiting"
            or time.monotonic() > cookie_ticket.get("expires", 0)
            or not isinstance(secret, str)
            or not secrets.compare_digest(secret, cookie_ticket.get("secret", ""))
        ):
            raise HTTPException(status_code=403, detail="cookie transfer code is invalid or expired")
        cookie_ticket["phase"] = "importing"
        cookie_ticket["secret"] = ""
        try:
            async with cookie_import_lock:
                result = await asyncio.to_thread(
                    cookie_import.import_exported_cookies, payload.get("cookies"),
                    cookie_ticket["target"], settings.data_dir, browser_profile(),
                )
        except cookie_import.CookieImportError as exc:
            cookie_ticket["phase"] = "error"
            cookie_ticket["error"] = str(exc)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            cookie_ticket["phase"] = "error"
            cookie_ticket["error"] = "cookie transfer failed unexpectedly"
            raise HTTPException(status_code=500, detail="cookie transfer failed unexpectedly") from exc
        cookie_ticket["phase"] = "done"
        cookie_ticket["result"] = result
        return {"imported": result["imported"]}

    @app.put("/api/browser/profile")
    async def set_browser_profile(payload: dict[str, Any]) -> dict[str, Any]:
        """Choose where the browser keeps its data; null restores the default.

        Several directories let one keep separate logins and cookies, for
        instance one per test account, and switch between them.
        """
        path = payload.get("path")
        if path is not None and not isinstance(path, str):
            raise HTTPException(status_code=422, detail="path must be a string or null")
        if path and path.strip():
            try:
                profile = browser.check_profile_dir(path, settings.data_dir)
            except browser.BrowserError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            store.set_setting(BROWSER_PROFILE_SETTING, str(profile))
        else:
            store.set_setting(BROWSER_PROFILE_SETTING, "")
        return browser.state(settings.data_dir, settings.confdir, browser_profile())

    @app.post("/api/browser")
    async def open_browser(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Open a browser already pointed at this proxy.

        Saves configuring a browser and installing the CA by hand, and
        leaves the user's own browser alone.
        """
        url = (payload or {}).get("url")
        if url is not None and not isinstance(url, str):
            raise HTTPException(status_code=422, detail="url must be a string")
        browser_id = (payload or {}).get("browser_id")
        if browser_id is not None and not isinstance(browser_id, str):
            raise HTTPException(status_code=422, detail="browser_id must be a string")
        try:
            return await asyncio.to_thread(
                browser.launch,
                proxy_host=settings.proxy_host,
                proxy_port=settings.proxy_port,
                data_dir=settings.data_dir,
                confdir=settings.confdir,
                url=url,
                custom_profile=browser_profile(),
                browser_id=browser_id,
            )
        except browser.BrowserError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/codegen/csrf/open")
    async def open_csrf_poc(payload: CodegenBody) -> dict[str, Any]:
        """Write the CSRF page to disk and open it in the proxied browser.

        A proof of concept is only convincing when it is watched: served
        from a file, through the proxy, the forged request shows up in the
        history next to the real one. Copying the HTML leaves the user to
        do that by hand.
        """
        spec = await _spec_from(payload)
        html = codegen.as_csrf_html(spec)
        if "<form" not in html:
            # It explained why not; sending the user to a blank page would
            # look like the tool failing rather than the request being
            # unforgeable.
            raise HTTPException(
                status_code=409,
                detail="this request cannot be forged with a cross-site form",
            )
        target = settings.data_dir / "csrf-poc.html"
        await asyncio.to_thread(target.write_text, html, encoding="utf-8")
        try:
            result = await asyncio.to_thread(
                browser.launch,
                proxy_host=settings.proxy_host,
                proxy_port=settings.proxy_port,
                data_dir=settings.data_dir,
                confdir=settings.confdir,
                url=target.as_uri(),
                custom_profile=browser_profile(),
            )
        except browser.BrowserError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {**result, "path": str(target)}

    @app.delete("/api/browser/profile")
    async def clear_browser_profile() -> dict[str, Any]:
        """Throw away the browser profile: cookies, logins and history."""
        try:
            removed = await asyncio.to_thread(
                browser.clear_profile, settings.data_dir, browser_profile()
            )
        except browser.BrowserError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"cleared": removed}

    async def start_saved_remote_mcp() -> None:
        """Reopen remote MCP access the user left on. Never fatal."""
        raw = store.get_setting(MCP_REMOTE_SETTING)
        if mcp_remote is None or not raw:
            return
        try:
            saved = json.loads(raw)
            if not store.get_setting(MCP_AUTH_TOKEN_SETTING):
                raise RemoteListenerError("authentication was turned off")
            await mcp_remote.start(str(saved["host"]), int(saved["port"]))
        except (RemoteListenerError, ValueError, KeyError, TypeError) as exc:
            mcp_remote.host = saved.get("host") if isinstance(saved, dict) else None
            mcp_remote.error = str(exc)
            logger.warning("remote MCP listener not started: %s", exc)

    def mcp_remote_state() -> dict[str, Any]:
        addresses = bindable_addresses()
        if mcp_remote is None:
            return {"available": False, "addresses": addresses}
        return {
            "available": True,
            "active": store.get_setting(MCP_REMOTE_SETTING) is not None,
            "running": mcp_remote.running,
            "host": mcp_remote.host,
            "port": mcp_remote.port,
            "error": mcp_remote.error,
            "exposed": mcp_remote.host is not None and not is_loopback(mcp_remote.host),
            "urls": mcp_remote.urls(addresses),
            "addresses": addresses,
        }

    def mcp_state() -> dict[str, Any]:
        server = getattr(app.state, "mcp", None)
        tools: list[dict[str, Any]] = []
        if server is not None:
            try:
                from ..mcp import describe_tools

                tools = describe_tools(server)
            except Exception:  # pragma: no cover - depends on the mcp package
                logger.debug("could not list MCP tools", exc_info=True)
        token = store.get_setting(MCP_AUTH_TOKEN_SETTING) or None
        return {
            "available": server is not None,
            "enabled": mcp_enabled(),
            "startup_disabled": settings.disable_mcp,
            # The UI is behind the API token, so it may show this one to
            # put into a client's configuration.
            "auth_required": token is not None,
            "token": token,
            # What a client connects to. The mount is at /mcp and the
            # transport adds its own /mcp beneath it, so the path a client
            # needs really is doubled; giving out /mcp alone fails to
            # connect. Local-only, like the rest of the API.
            "url": f"http://{settings.api_host}:{settings.api_port}/mcp/mcp",
            "host": settings.api_host,
            "port": settings.api_port,
            "tools": tools,
            "remote": mcp_remote_state(),
        }

    @app.get("/api/mcp")
    async def mcp_status() -> dict[str, Any]:
        return mcp_state()

    @app.post("/api/mcp")
    async def set_mcp(payload: dict[str, Any]) -> dict[str, Any]:
        """Turn the MCP server on or off, or change its authentication.

        The mount stays in place either way; requests are refused while it
        is off, which avoids rebuilding the app to change one setting.
        ``auth`` turns bearer authentication on (keeping an existing token)
        or off; ``regenerate_token`` replaces the token, so clients holding
        the old one stop working. ``remote`` is ``{"host", "port"}`` to
        serve MCP alone on another address (which forces a token on), or
        ``false`` to close that listener.
        """
        if settings.disable_mcp:
            raise HTTPException(status_code=409, detail="MCP is disabled at startup")
        enabled = payload.get("enabled")
        auth = payload.get("auth")
        regenerate = payload.get("regenerate_token", False)
        remote = payload.get("remote")
        if enabled is None and auth is None and not regenerate and remote is None:
            raise HTTPException(status_code=422, detail="enabled must be true or false")
        if remote is not None and remote is not False:
            if not isinstance(remote, dict):
                raise HTTPException(status_code=422, detail="remote must be an object or false")
            host = remote.get("host")
            port = remote.get("port")
            if isinstance(port, str) and port.isdigit():
                port = int(port)
            if not isinstance(host, str) or not host.strip():
                raise HTTPException(status_code=422, detail="remote.host must be an address")
            if not isinstance(port, int) or isinstance(port, bool):
                raise HTTPException(status_code=422, detail="remote.port must be a number")
            if port == settings.api_port:
                raise HTTPException(status_code=422, detail="remote.port must differ from the API port")
            remote = {"host": host.strip(), "port": port}
        if mcp_remote is None and remote:
            raise HTTPException(status_code=409, detail="MCP server unavailable")
        remote_on = bool(remote) or (
            remote is None and store.get_setting(MCP_REMOTE_SETTING) is not None
        )
        if auth is False and remote_on:
            raise HTTPException(
                status_code=409,
                detail="remote MCP access needs a token; turn remote access off first",
            )
        for name, value in (
            ("enabled", enabled), ("auth", auth), ("regenerate_token", regenerate),
        ):
            if value is not None and not isinstance(value, bool):
                raise HTTPException(status_code=422, detail=f"{name} must be true or false")
        if enabled is not None:
            store.set_setting(MCP_ENABLED_SETTING, "1" if enabled else "0")
            broker.publish("mcp.toggled", {"enabled": enabled})
        if auth is False:
            store.delete_setting(MCP_AUTH_TOKEN_SETTING)
        else:
            current = store.get_setting(MCP_AUTH_TOKEN_SETTING)
            if (regenerate and (current or auth)) or (auth and not current) or (
                remote and not current
            ):
                store.set_setting(MCP_AUTH_TOKEN_SETTING, secrets.token_urlsafe(32))
        if remote is False and mcp_remote is not None:
            await mcp_remote.stop()
            store.delete_setting(MCP_REMOTE_SETTING)
        elif remote and mcp_remote is not None:
            try:
                await mcp_remote.start(remote["host"], remote["port"])
            except RemoteListenerError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.set_setting(MCP_REMOTE_SETTING, json.dumps(remote))
        return mcp_state()

    @app.get("/api/http-protocol")
    async def http_protocol() -> dict[str, str]:
        return engine.http_protocol_state()

    @app.put("/api/http-protocol")
    async def set_http_protocol(body: HttpProtocolPatch) -> dict[str, str]:
        try:
            return await engine.set_http_protocol(body.mode)
        except (ValueError, ProxyStartError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/listener")
    async def listener() -> dict[str, Any]:
        return engine.listener_state()

    @app.get("/api/listeners")
    async def listeners() -> dict[str, Any]:
        return engine.listeners_state()

    def listener_port(payload: dict[str, Any], *, required: bool) -> int | None:
        if "port" not in payload:
            if required:
                raise HTTPException(status_code=422, detail="port is required")
            return None
        port = payload["port"]
        if isinstance(port, str) and port.isdigit():
            port = int(port)
        if not isinstance(port, int) or isinstance(port, bool):
            raise HTTPException(status_code=422, detail="port must be a number")
        return port

    @app.post("/api/listeners")
    async def add_listener(payload: dict[str, Any]) -> dict[str, Any]:
        host = payload.get("host")
        if not isinstance(host, str):
            raise HTTPException(status_code=422, detail="host must be a string")
        port = listener_port(payload, required=True)
        assert port is not None
        try:
            return await engine.add_listener(host, port)
        except ProxyStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.patch("/api/listeners/{listener_id}")
    async def update_listener(
        listener_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if "host" not in payload and "port" not in payload:
            raise HTTPException(status_code=422, detail="host or port is required")
        host = payload.get("host")
        if "host" in payload and not isinstance(host, str):
            raise HTTPException(status_code=422, detail="host must be a string")
        port = listener_port(payload, required=False)
        try:
            return await engine.update_listener(listener_id, host=host, port=port)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proxy listener not found") from exc
        except ProxyStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/listeners/{listener_id}")
    async def delete_listener(listener_id: str) -> dict[str, Any]:
        try:
            return await engine.delete_listener(listener_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proxy listener not found") from exc
        except ProxyStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/listeners/{listener_id}/primary")
    async def set_primary_listener(listener_id: str) -> dict[str, Any]:
        try:
            return await engine.set_primary_listener(listener_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="proxy listener not found") from exc
        except ProxyStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/upstream")
    async def upstream() -> dict[str, Any]:
        return engine.upstream_state()

    @app.post("/api/upstream")
    async def set_upstream(payload: dict[str, Any]) -> dict[str, Any]:
        hops = payload.get("hops") if "hops" in payload else payload.get("url")
        if hops is not None and not (
            isinstance(hops, str)
            or (isinstance(hops, list) and all(isinstance(hop, str) for hop in hops))
        ):
            raise HTTPException(status_code=422, detail="hops must be a list of proxy URLs")
        authentication = payload.get("authentication")
        if "authentication" in payload and not (
            authentication is None
            or (
                isinstance(authentication, list)
                and all(entry is None or isinstance(entry, dict) for entry in authentication)
            )
        ):
            raise HTTPException(
                status_code=422,
                detail="authentication must be a list of objects or null values",
            )
        egress_ip.route_changed()
        try:
            return await engine.set_upstream(hops, authentication)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ProxyStartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            egress_ip.route_changed()

    @app.post("/api/listener")
    async def set_listener(payload: dict[str, Any]) -> dict[str, Any]:
        """Move the proxy to a different address or port.

        Needed when another tool already holds the port, and to expose the
        proxy to other machines by binding beyond loopback.
        """
        host = payload.get("host", settings.proxy_host)
        if not isinstance(host, str):
            raise HTTPException(status_code=422, detail="host must be a string")
        port = payload.get("port", settings.proxy_port)
        if isinstance(port, str) and port.isdigit():
            port = int(port)
        if not isinstance(port, int) or isinstance(port, bool):
            raise HTTPException(status_code=422, detail="port must be a number")
        try:
            return await engine.set_listener(host, port)
        except ProxyStartError as exc:
            # The old listener has been restored, so this is a rejection of
            # the new address rather than an outage.
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/flows")
    async def list_flows(
        request: Request,
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        anchor: int | None = Query(None, ge=0),
        cursor: str | None = None,
        sort_by: str = "started_at",
        sort_desc: bool = True,
        host: str | None = None,
        method: str | None = None,
        status_code: int | None = None,
        search: str | None = None,
        search_bodies: bool = False,
        # Repeatable, so the filter can be a set of checkboxes rather
        # than a single choice: ?methods=GET&methods=POST
        methods: list[str] | None = Query(None),
        status_classes: list[int] | None = Query(None),
        extensions: list[str] | None = Query(None),
        exclude_extensions: list[str] | None = Query(None),
        exclude_sources: list[str] | None = Query(None),
        in_scope_only: bool = False,
        bookmarked_only: bool = False,
        annotation_color: str | None = None,
    ) -> dict[str, Any]:
        try:
            page = await history_page(
                request, store,
                limit=limit,
                offset=offset,
                anchor=anchor,
                cursor=cursor,
                sort_by=sort_by,
                sort_desc=sort_desc,
                scope_predicate=(engine.scope.contains if in_scope_only and any(
                    rule.enabled for rule in engine.scope.scope.rules
                ) else None),
                host=host,
                method=method,
                status_code=status_code,
                search=search,
                search_bodies=search_bodies,
                methods=methods,
                status_classes=status_classes,
                extensions=extensions,
                exclude_extensions=exclude_extensions,
                exclude_sources=exclude_sources,
                bookmarked_only=bookmarked_only,
                annotation_color=annotation_color,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {**page, "count": len(page["items"])}

    @app.get("/api/flows/{flow_id}")
    async def get_flow(
        flow_id: str,
        reveal: bool = False,
        request_charset: str | None = None,
        response_charset: str | None = None,
        repair_response_mojibake: bool = False,
    ) -> dict[str, Any]:
        preview = await asyncio.to_thread(
            store.get_preview, flow_id, body_limit=FLOW_BODY_PREVIEW_BYTES
        )
        if preview is None:
            raise HTTPException(status_code=404, detail="flow not found")
        record, body_info = preview
        auto_decompress = await asyncio.to_thread(auto_decompress_enabled, store)
        # Decode only the bounded window.  A tiny compressed input can expand
        # enormously, so the decoded output has the same memory budget; a
        # compressed body shows the first decoded bytes rather than nothing.
        data = await asyncio.to_thread(
            record.detail,
            auto_decompress=auto_decompress,
            request_charset_override=_display_charset(request_charset),
            response_charset_override=_display_charset(response_charset),
            repair_response_mojibake=repair_response_mojibake,
            preview_limit=FLOW_BODY_PREVIEW_BYTES,
            request_body_complete=not body_info["request_body_truncated"],
            response_body_complete=not body_info["response_body_truncated"],
        )
        data["request_body_captured_size"] = body_info["request_body_captured_size"]
        data["response_body_captured_size"] = body_info["response_body_captured_size"]
        data["request_variants_truncated"] = body_info["request_variants_truncated"]
        for side in ("request", "response"):
            encoded = bool(data.get(f"{side}_content_encoding")) and auto_decompress
            # A window from the middle of a compressed stream cannot be
            # decoded by itself; the chunk endpoint decodes again from the
            # start, which needs the whole stored body within its budget.
            data[f"{side}_body_chunkable"] = bool(
                data[f"{side}_body_truncated"]
                and (
                    not encoded
                    or (
                        data.get(f"{side}_body_decoded")
                        and body_info[f"{side}_body_captured_size"]
                        <= MAX_DECODED_CHUNK_SOURCE_BYTES
                    )
                )
            )
            # Never render a truncated window of undecodable compressed bytes.
            if (
                encoded
                and not data.get(f"{side}_body_decoded")
                and data[f"{side}_body_truncated"]
            ):
                data[f"{side}_body"] = ""
                data[f"{side}_body_preview_size"] = 0
        annotation = await asyncio.to_thread(store.get_annotation, flow_id)
        data.update(annotation or {})
        data["request_headers"] = redact_headers(
            record.request_headers, reveal=reveal
        )
        data["response_headers"] = redact_headers(
            record.response_headers, reveal=reveal
        )
        variants = data.get("request_variants")
        if isinstance(variants, dict):
            for variant in variants.values():
                if isinstance(variant, dict):
                    variant["headers"] = redact_headers(
                        variant.get("headers"), reveal=reveal
                    )
        return data

    @app.get("/api/flows/{flow_id}/replay-request")
    async def get_replay_request(
        flow_id: str,
        reveal: bool = False,
        request_charset: str | None = None,
    ) -> dict[str, Any]:
        """The editable request only; never select the captured response BLOB."""
        request_size = await asyncio.to_thread(store.body_size, flow_id, "request")
        if request_size is None:
            raise HTTPException(status_code=404, detail="flow not found")
        if request_size > MAX_REPLAY_EDITOR_REQUEST_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    "request body is too large for the Replay editor "
                    f"({request_size} bytes; maximum {MAX_REPLAY_EDITOR_REQUEST_BYTES})"
                ),
            )
        record = await asyncio.to_thread(store.get_request, flow_id)
        if record is None:
            raise HTTPException(status_code=404, detail="flow not found")
        data = await asyncio.to_thread(
            record.detail,
            auto_decompress=auto_decompress_enabled(store),
            request_charset_override=_display_charset(request_charset),
            body_output_limit=MAX_REPLAY_EDITOR_REQUEST_BYTES,
        )
        # Replay must receive an exact editable request.  Falling back to the
        # compressed bytes after a failed/bounded decode would silently change
        # the request when the text editor encodes it again.
        if content_encoding(record.request_headers) and data.get("request_decode_error"):
            raise HTTPException(
                status_code=413,
                detail=(
                    "encoded request body cannot be opened safely in Replay: "
                    f"{data['request_decode_error']}"
                ),
            )
        data["request_body_captured_size"] = request_size
        data["request_body_preview_size"] = request_size
        data["request_body_truncated"] = False
        data["response_body_captured_size"] = 0
        data["response_body_preview_size"] = 0
        data["response_body_truncated"] = False
        data["request_headers"] = redact_headers(record.request_headers, reveal=reveal)
        data["response_headers"] = None
        return data

    @app.patch("/api/flows/{flow_id}/annotation")
    async def patch_flow_annotation(flow_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        allowed = {"bookmarked", "annotation_color"}
        if not payload or payload.keys() - allowed:
            raise HTTPException(status_code=422, detail="provide bookmarked or annotation_color")
        if "bookmarked" in payload and not isinstance(payload["bookmarked"], bool):
            raise HTTPException(status_code=422, detail="bookmarked must be a boolean")
        if "annotation_color" in payload:
            color = payload["annotation_color"]
            if color is not None and (not isinstance(color, str) or color not in ANNOTATION_COLORS):
                raise HTTPException(status_code=422, detail="invalid annotation color")
        annotation = await asyncio.to_thread(store.patch_annotation, flow_id, payload)
        if annotation is None:
            raise HTTPException(status_code=404, detail="flow not found")
        broker.publish("flow.annotation", annotation)
        return annotation

    @app.get("/api/flows/{flow_id}/body/{side}")
    async def get_flow_body(
        flow_id: str,
        side: str,
        offset: int | None = Query(None, ge=0),
        limit: int | None = Query(None, ge=1, le=MAX_FLOW_BODY_CHUNK_BYTES),
    ) -> Response:
        if side not in {"request", "response"}:
            raise HTTPException(status_code=400, detail="side must be request or response")
        metadata = await asyncio.to_thread(
            store.get_body_chunk, flow_id, side, offset=0, limit=0
        )
        if metadata is None or metadata[0] is None or metadata[3]:
            raise HTTPException(status_code=404, detail="body not found")
        total = metadata[1]

        # Hex inspection needs the stored bytes, but loading an arbitrarily
        # large BLOB merely to show its first screenful defeats the bounded
        # detail API. Supplying either range parameter opts into one SQL
        # substring and a non-streaming response; no parameters preserve the
        # full-body download endpoint used elsewhere.
        if offset is not None or limit is not None:
            start = offset or 0
            count = limit or MAX_FLOW_BODY_CHUNK_BYTES
            result = await asyncio.to_thread(
                store.get_body_chunk, flow_id, side, offset=start, limit=count
            )
            if result is None or result[0] is None or result[3]:
                raise HTTPException(status_code=404, detail="body not found")
            chunk = result[0]
            end = start + len(chunk)
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Length": str(len(chunk)),
                "X-Lanius-Body-Total": str(total),
            }
            if total and (start > 0 or end < total):
                headers["Content-Range"] = f"bytes {start}-{max(start, end) - 1}/{total}"
            return Response(
                content=chunk,
                status_code=206 if start > 0 or end < total else 200,
                media_type="application/octet-stream",
                headers=headers,
            )

        def chunks() -> Iterable[bytes]:
            offset = 0
            while offset < total:
                result = store.get_body_chunk(
                    flow_id, side, offset=offset, limit=1024 * 1024
                )
                if result is None or result[0] is None or result[3] or not result[0]:
                    break
                chunk = result[0]
                offset += len(chunk)
                yield chunk

        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={"Content-Length": str(total)},
        )

    decoded_bodies = DecodedBodyCache(DECODED_BODY_CACHE_BYTES)

    def _decoded_body_window(
        flow_id: str, side: str, coding: str, total: int, offset: int, limit: int
    ) -> tuple[bytes, bool]:
        if total > MAX_DECODED_CHUNK_SOURCE_BYTES:
            raise HTTPException(
                status_code=409,
                detail="compressed body is too large to load in decoded chunks",
            )

        def decode() -> bytes:
            result = store.get_body_chunk(flow_id, side, offset=0, limit=total)
            if result is None or result[0] is None or result[3]:
                raise HTTPException(status_code=404, detail="body not stored")
            try:
                # One byte past the budget says whether the body continues.
                decoded, _ = decode_content_prefix(
                    result[0], coding, MAX_DECODED_CHUNK_END_BYTES + 1,
                    input_complete=True,
                )
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return decoded

        # The stored size is in the key, so a rewritten body is decoded anew.
        decoded = decoded_bodies.get((flow_id, side, coding, total), decode)
        end = offset + limit
        if end > MAX_DECODED_CHUNK_END_BYTES and len(decoded) > MAX_DECODED_CHUNK_END_BYTES:
            raise HTTPException(
                status_code=409,
                detail="compressed body is too large to load in decoded chunks",
            )
        return decoded[offset:end], end < len(decoded)

    @app.get("/api/flows/{flow_id}/body/{side}/preview")
    async def get_flow_body_preview(
        flow_id: str,
        side: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(FLOW_BODY_PREVIEW_BYTES, ge=1, le=MAX_FLOW_BODY_CHUNK_BYTES),
        charset_name: str | None = Query(None, alias="charset"),
        repair_mojibake: bool = False,
    ) -> dict[str, Any]:
        if side not in {"request", "response"}:
            raise HTTPException(status_code=400, detail="side must be request or response")
        result = await asyncio.to_thread(
            store.get_body_chunk, flow_id, side, offset=offset, limit=limit
        )
        if result is None:
            raise HTTPException(status_code=404, detail="flow not found")
        stored, total, headers, omitted = result
        if stored is None or omitted:
            raise HTTPException(status_code=404, detail="body not stored")
        chunk: bytes = stored
        encoding_name = content_encoding(headers)
        if encoding_name and auto_decompress_enabled(store):
            # ``offset`` counts decoded bytes here, and ``total_bytes`` stays
            # the stored (compressed) size the hex view reads.
            chunk, more = await asyncio.to_thread(
                _decoded_body_window, flow_id, side, encoding_name, total, offset, limit
            )
        else:
            more = offset + len(chunk) < total
        complete = not more
        selected = (
            _display_charset(charset_name) or charset.DEFAULT_CHARSET
            if charset_name
            else charset.charset_of_prefix(_content_type(headers), chunk)
            if more
            else charset.charset_of(_content_type(headers), chunk)
        )
        if more:
            # End on a character boundary so the next chunk starts on one too.
            chunk = charset.complete_characters(chunk, selected)
        next_offset = offset + len(chunk)
        if side == "response":
            decoded = charset.decode_for_display(
                chunk, selected, repair_mojibake=repair_mojibake
            )
            text = decoded.text
        else:
            text = charset.decode(chunk, selected)
            decoded = charset.DisplayDecode(text)
        payload = {
            "text": text,
            "charset": selected,
            "offset": offset,
            "next_offset": next_offset,
            "total_bytes": total,
            "truncated": not complete,
        }
        if decoded.had_errors:
            payload["decode_had_errors"] = True
        if decoded.mojibake_detected:
            payload["mojibake_detected"] = True
        if decoded.mojibake_repaired:
            payload["mojibake_repaired"] = True
        return payload

    @app.get("/api/flows/{flow_id}/response-preview")
    async def get_response_preview(
        flow_id: str,
        charset: str | None = None,
        repair_mojibake: bool = False,
    ) -> dict[str, Any]:
        captured_size = await asyncio.to_thread(store.body_size, flow_id, "response")
        if captured_size is None:
            raise HTTPException(status_code=404, detail="flow not found")
        # Do this before store.get(): response_preview's own limit previously
        # ran only after the complete BLOB was already resident in memory.
        if captured_size > MAX_PREVIEW_BYTES:
            return {"kind": "unavailable", "reason": "too_large"}
        record = await asyncio.to_thread(store.get, flow_id)
        if record is None:
            raise HTTPException(status_code=404, detail="flow not found")
        preview = await asyncio.to_thread(
            response_preview,
            record,
            _display_charset(charset),
            repair_mojibake,
        )
        if preview["kind"] == "html" and record.host:
            preview["url"] = codegen.rebuild_url(
                scheme=record.scheme, host=record.host, port=record.port,
                path=record.path, query=record.query,
            )
        return preview

    @app.post("/api/flows/{flow_id}/response-preview/stylesheets")
    async def get_preview_stylesheets(flow_id: str, body: PreviewStylesheetsBody) -> dict[str, str]:
        return await asyncio.to_thread(captured_stylesheets, store, flow_id, body.urls)

    @app.get("/api/about")
    async def about() -> dict[str, Any]:
        """What build this is, for a bug report.

        A version alone does not say which build someone is running.
        """
        return build_info()

    # --- diagnostics --------------------------------------------------------
    @app.get("/api/diagnostics")
    async def list_diagnostics() -> dict[str, Any]:
        """Recorded errors, redacted exactly as a saved bundle would be."""
        reports = await asyncio.to_thread(diagnostics_log.reports)
        return {"items": reports, "count": len(reports)}

    @app.post("/api/diagnostics/reports")
    async def record_client_error(body: ClientErrorBody) -> dict[str, Any]:
        trace = body.stack
        if body.component_stack:
            trace = f"{trace}\n\nComponent stack:{body.component_stack}"
        report = await asyncio.to_thread(
            diagnostics_log.record,
            "ui", body.kind or "Error", body.message, trace,
            {"where": body.where} if body.where else None,
        )
        return {"recorded": report is not None}

    @app.delete("/api/diagnostics/reports")
    async def clear_diagnostics() -> dict[str, Any]:
        return {"removed": await asyncio.to_thread(diagnostics_log.clear)}

    async def _diagnostic_state() -> dict[str, Any]:
        """What the app was doing, without anything it captured."""
        from .. import doctor as preflight

        listener = engine.listener_state()
        plugins = engine.plugins.list()
        checks = await asyncio.to_thread(
            lambda: [
                preflight.check_runtime(),
                preflight.check_data_dir(settings.data_dir),
                preflight.check_ca(settings.confdir),
            ]
        )
        return {
            "about": build_info(),
            "lockdown": lockdown.status(),
            "proxy": {
                "running": listener["running"],
                "port": settings.proxy_port,
                "error": listener["error"] or engine.start_error,
                "modes": engine.mode_status(),
            },
            "plugins": {
                "suspended": engine.plugins.suspended,
                "safe_mode": engine.plugins.safe_mode,
                "items": [
                    {key: plugin.get(key) for key in ("name", "version", "enabled", "loaded", "error")}
                    for plugin in plugins
                ],
            },
            "flows": await asyncio.to_thread(store.count),
            "doctor": checks,
        }

    @app.get("/api/diagnostics/bundle")
    async def diagnostics_bundle(
        shell: str | None = Query(None, max_length=64, pattern=r"^[\w.+-]+$"),
    ) -> Response:
        state = await _diagnostic_state()
        if shell:
            state["shell_version"] = shell
        data = await asyncio.to_thread(diagnostics_log.bundle, state)
        name = time.strftime("lanius-diagnostics-%Y%m%d-%H%M%S.zip")
        return Response(
            data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @app.post("/api/diagnostics/issue")
    async def diagnostics_issue(
        shell: str | None = Query(None, max_length=64, pattern=r"^[\w.+-]+$"),
    ) -> dict[str, Any]:
        """The new-issue page to open. Refused in Lockdown Mode: the page
        carries the latest error off this machine."""
        lockdown.require_outbound("bug report")
        url = await asyncio.to_thread(diagnostics_log.issue_url, build_info(), shell)
        return {"url": url}

    @app.get("/api/updates")
    async def check_updates(
        channel: str | None = None, refresh: bool = False
    ) -> dict[str, Any]:
        """Whether a newer build has been published.

        Asked for, never volunteered: the engine makes no outbound call
        until the UI asks, because a proxy on an isolated network should
        not phone home on its own.
        """
        try:
            return await updates.check(channel=channel, refresh=refresh, policy=lockdown)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except updates.UpdateError as exc:
            # Offline is the common case here, and the reason belongs on
            # screen rather than as a bare 502.
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/codegen/formats")
    async def codegen_formats() -> dict[str, Any]:
        """What the copy-as menus should offer, plugins included."""
        return {"formats": codegen.available_formats()}

    @app.post("/api/codegen")
    async def render_code(payload: CodegenBody) -> dict[str, Any]:
        """Render a request as curl, fetch, Python, or a CSRF PoC.

        Done here rather than in the UI so that plugins can add formats
        and so the rules about what counts as a secret live in one place.
        """
        spec = await _spec_from(payload)
        try:
            text = codegen.generate(payload.kind, spec)
        except PluginApiError as exc:
            # If Lockdown changed after the request began, preserve the shared
            # 423 contract instead of returning a generic plugin error.
            lockdown.require_outbound("plugin execution")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"kind": payload.kind, "text": text}

    async def _spec_from(payload: CodegenBody) -> codegen.RequestSpec:
        """The request to render, whether stored or still being edited."""
        if payload.flow_id:
            record = await asyncio.to_thread(store.get_request, payload.flow_id)
            if record is None:
                raise HTTPException(status_code=404, detail="flow not found")
            detail = record.detail()
            spec = codegen.RequestSpec(
                method=detail.get("method") or "GET",
                # A record stores the parts, not the URL, so it is rebuilt
                # here. Passing detail["url"] gave an empty string and a
                # curl command that requested nothing at all.
                url=codegen.rebuild_url(
                    scheme=detail.get("scheme"),
                    host=detail.get("host"),
                    port=detail.get("port"),
                    path=detail.get("path"),
                    query=detail.get("query"),
                ),
                headers=[(k, v) for k, v in (record.request_headers or [])],
                body=detail.get("request_body") or "",
            )
        else:
            if not payload.url:
                raise HTTPException(
                    status_code=400, detail="url or flow_id is required"
                )
            spec = codegen.RequestSpec(
                method=payload.method,
                url=payload.url,
                headers=[(h[0], h[1]) for h in payload.headers if len(h) >= 2],
                body=payload.body,
            )
        return spec

    @app.delete("/api/flows")
    async def clear_flows() -> dict[str, Any]:
        # Captures accepted before Clear must not reappear after deletion.
        await engine.capture.clear_history()
        await asyncio.to_thread(store.reclaim_space)
        broker.publish("flows.cleared", {})
        return {"ok": True}

    @app.post("/api/flows/delete")
    async def delete_flows(payload: DeleteFlowsBody) -> dict[str, Any]:
        """Delete some of the history.

        A POST rather than DELETE /api/flows/{id}: a selection is
        several ids, and a site map folder is a filter rather than a
        list, neither of which fits in a path.
        """
        if payload.subtrees:
            if len(payload.subtrees) > 5000:
                raise HTTPException(status_code=422, detail="too many subtrees selected")
            deleted = await asyncio.to_thread(
                store.delete_selection,
                payload.ids,
                [
                    (item.host, item.port, item.port_is_null, item.scheme, item.path_prefix)
                    for item in payload.subtrees
                ],
            )
        elif payload.ids:
            deleted = await asyncio.to_thread(store.delete, payload.ids)
        elif payload.host or payload.path_prefix:
            deleted = await asyncio.to_thread(
                store.delete_by_prefix,
                host=payload.host,
                port=payload.port,
                port_is_null=payload.port_is_null,
                scheme=payload.scheme,
                path_prefix=payload.path_prefix,
            )
        else:
            # An empty body would otherwise mean "everything", which is
            # not something to arrive at by accident. Clearing has its
            # own endpoint and its own confirmation.
            raise HTTPException(
                status_code=400, detail="nothing to delete: give ids or a host"
            )

        if deleted:
            # Deleting is for saving space, and sqlite keeps the pages
            # unless asked. Done here so the file shrinks when the user
            # expects it to.
            await asyncio.to_thread(store.reclaim_space)
            broker.publish("flows.deleted", {"count": deleted})
        return {"deleted": deleted}

    # --- intercept (M2) ---------------------------------------------------
    @app.get("/api/intercept")
    async def intercept_state() -> dict[str, Any]:
        return {
            "rules": engine.intercept.rules.as_dict(),
            "paused": engine.intercept.list_paused(),
        }

    @app.patch("/api/intercept")
    async def update_intercept(patch: InterceptRulesPatch) -> dict[str, Any]:
        rules = engine.intercept.set_rules(**patch.model_dump(exclude_unset=True))
        return rules.as_dict()

    @app.post("/api/intercept/{flow_id}/forward")
    async def forward_flow(flow_id: str, edits: ForwardBody | None = None) -> dict[str, Any]:
        payload = edits.model_dump(exclude_unset=True) if edits else {}
        try:
            engine.intercept.forward(flow_id, payload)
        except InterceptError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/intercept/{flow_id}/drop")
    async def drop_flow(flow_id: str) -> dict[str, Any]:
        try:
            engine.intercept.drop(flow_id)
        except InterceptError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/intercept/forward-all")
    async def forward_all() -> dict[str, Any]:
        return {"forwarded": engine.intercept.resume_all()}

    # --- automatic Match & Replace --------------------------------------
    @app.get("/api/match-replace")
    async def match_replace_state() -> dict[str, Any]:
        return {"rules": engine.match_replace.state()}

    @app.put("/api/match-replace")
    async def put_match_replace(payload: MatchReplaceBody) -> dict[str, Any]:
        try:
            rules = engine.match_replace.replace_rules(payload.rules)
        except MatchReplaceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"rules": rules}

    @app.post("/api/match-replace/preview")
    async def match_replace_preview(payload: MatchReplacePreviewBody) -> dict[str, str]:
        try:
            result = await asyncio.to_thread(
                preview_match_replace, payload.raw, payload.phase, payload.rules
            )
        except MatchReplaceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"raw": result}

    @app.get("/api/capture-storage")
    async def capture_storage_state() -> dict[str, int]:
        return {"media_body_limit_mb": store.media_body_limit_mb}

    @app.patch("/api/capture-storage")
    async def patch_capture_storage(payload: CaptureStoragePatch) -> dict[str, int]:
        store.set_setting(MEDIA_BODY_LIMIT_SETTING, str(payload.media_body_limit_mb))
        return {"media_body_limit_mb": store.media_body_limit_mb}

    # --- body display ----------------------------------------------------
    @app.get("/api/body-display")
    async def body_display_state() -> dict[str, bool]:
        return {"auto_decompress": auto_decompress_enabled(store)}

    @app.patch("/api/body-display")
    async def patch_body_display(payload: BodyDisplayPatch) -> dict[str, bool]:
        store.set_setting(
            AUTO_DECOMPRESS_SETTING, "1" if payload.auto_decompress else "0"
        )
        state = {"auto_decompress": payload.auto_decompress}
        broker.publish("body_display.changed", state)
        return state

    # --- WebSocket proxy -------------------------------------------------
    @app.get("/api/websockets")
    async def websocket_state() -> dict[str, Any]:
        return await asyncio.to_thread(engine.websockets.state)

    @app.get("/api/websockets/messages")
    async def websocket_messages(
        limit: int = Query(200, ge=1, le=1000),
        before: int | None = Query(None, ge=1),
        q: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(store.page_websocket_messages, limit=limit, before=before, query=q)

    @app.get("/api/websockets/messages/{message_id}/raw")
    async def websocket_message_raw(message_id: str) -> Response:
        body = await asyncio.to_thread(store.get_websocket_message_bytes, message_id)
        if body is None:
            raise HTTPException(status_code=404, detail="message not found")
        return Response(body, media_type="application/octet-stream")

    @app.patch("/api/websockets/intercept")
    async def patch_websocket_intercept(
        patch: WebSocketRulesPatch,
    ) -> dict[str, bool]:
        return engine.websockets.set_rules(**patch.model_dump(exclude_unset=True))

    @app.post("/api/websockets/{message_id}/forward")
    async def forward_websocket_message(
        message_id: str, payload: WebSocketForwardBody
    ) -> dict[str, bool]:
        try:
            engine.websockets.forward(message_id, payload.content, payload.encoding)
        except WebSocketProxyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/websockets/{message_id}/drop")
    async def drop_websocket_message(message_id: str) -> dict[str, bool]:
        try:
            engine.websockets.drop(message_id)
        except WebSocketProxyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/websockets/repeat")
    async def repeat_websocket_message(
        payload: WebSocketRepeatBody,
    ) -> dict[str, bool]:
        try:
            engine.websockets.repeat(
                payload.connection_id,
                to_client=payload.to_client,
                content=payload.content,
                encoding=payload.encoding,
                is_text=payload.is_text,
            )
        except WebSocketProxyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    @app.delete("/api/websockets")
    async def clear_websocket_messages() -> dict[str, bool]:
        await asyncio.to_thread(store.clear_websocket_messages)
        engine.websockets.clear(persist=False)
        return {"ok": True}

    # --- replay (M3) ----------------------------------------------------
    def _require_automatic_framing(auto_content_length: bool) -> None:
        """Refuse a manual Content-Length while the scope guard is active.

        Bytes past the announced length reach the authorized server as a
        second request the guard never checked. The guard refuses the flow
        as well; refusing here first gives the UI a clear 423.
        """
        if not auto_content_length and lockdown.scope_egress_effective:
            raise LockdownBlocked("manual Content-Length")

    @app.post("/api/replay/body-hex")
    async def replay_body_hex(req: ReplayBodyPreview) -> dict[str, str]:
        try:
            body = await asyncio.to_thread(
                encode_replay_body, req.body, [list(h) for h in req.headers],
                auto_decompress_enabled(store),
            )
        except ReplayError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if len(body) > MAX_HEX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request body is too large for the Hex editor")
        return {"hex": body.hex()}

    @app.post("/api/replay/send")
    async def replay_send(req: ReplayRequest, request: Request) -> dict[str, Any]:
        _require_automatic_framing(req.auto_content_length)
        try:
            if req.body_hex is None:
                flow = build_flow(
                    url=req.url,
                    method=req.method,
                    headers=req.headers,
                    body=req.body,
                    http_version=req.http_version,
                    encode_content_body=auto_decompress_enabled(store),
                    auto_content_length=req.auto_content_length,
                )
            else:
                if req.body:
                    raise ReplayError("supply either a text body or a hex body")
                flow = build_hex_flow(
                    url=req.url,
                    method=req.method,
                    headers=req.headers,
                    body_hex=req.body_hex,
                    http_version=req.http_version,
                )
            record = await until_disconnected(
                request,
                engine.replay.send(flow, timeout=req.timeout, http_mode=req.http_mode),
            )
        except ReplayError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return render_raw(
            store.prepare_capture_record(record),
            auto_decompress=auto_decompress_enabled(store),
            body_limit=REPLAY_RESPONSE_PREVIEW_BYTES,
        )

    # --- scope / target (M4) ----------------------------------------------
    @app.get("/api/scope")
    async def get_scope() -> dict[str, Any]:
        return engine.scope.scope.as_dict()

    @app.post("/api/scope/rules")
    async def add_scope_rule(body: ScopeRuleBody) -> dict[str, Any]:
        try:
            rule = await engine.change_scope_rules(
                lambda: engine.scope.add_rule(**body.model_dump())
            )
        except ScopeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return rule.as_dict()

    @app.post("/api/scope/from-url")
    async def add_scope_from_url(body: ScopeFromUrl) -> dict[str, Any]:
        try:
            template = rule_from_url(body.url, kind=body.kind, prefix=body.prefix, regex=body.regex)  # type: ignore[arg-type]
            fields = template.as_dict()
            fields.pop("id", None)
            rule = await engine.change_scope_rules(lambda: engine.scope.add_rule(**fields))
        except ScopeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return rule.as_dict()

    @app.patch("/api/scope/rules/{rule_id}")
    async def patch_scope_rule(rule_id: int, patch: ScopeRulePatch) -> dict[str, Any]:
        changes = patch.model_dump(exclude_unset=True)
        try:
            scope = await engine.change_scope_rules(
                lambda: engine.scope.update_rule(rule_id, **changes)
            )
        except ScopeError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return scope.as_dict()

    @app.delete("/api/scope/rules/{rule_id}")
    async def delete_scope_rule(rule_id: int) -> dict[str, Any]:
        try:
            await engine.change_scope_rules(lambda: engine.scope.delete_rule(rule_id))
        except ScopeError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True}

    @app.patch("/api/scope")
    async def set_scope_capture(body: CaptureRestriction) -> dict[str, Any]:
        scope = await asyncio.to_thread(engine.scope.set_restrict_capture, body.restrict_capture)
        broker.publish("scope.changed", scope.as_dict())
        return scope.as_dict()

    @app.get("/api/scope/check")
    async def check_scope(url: str) -> dict[str, Any]:
        try:
            return {"url": url, "in_scope": engine.scope.scope.contains_url(url)}
        except ScopeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sitemap")
    async def sitemap(
        in_scope_only: bool = False, with_paths: bool = False
    ) -> dict[str, Any]:
        """Site summaries; small legacy callers can include all paths."""
        sites = await asyncio.to_thread(store.distinct_sites)
        # Keep small legacy callers working without letting a combined
        # response materialize millions of Python objects again.
        if with_paths and await asyncio.to_thread(store.count) > 50_000:
            raise HTTPException(
                status_code=413,
                detail="site map is too large; use /api/sitemap/paths pages",
            )
        by_site = await asyncio.to_thread(store.paths_by_site) if with_paths else {}
        active_rules = [rule for rule in engine.scope.scope.rules if rule.enabled]
        items = []
        for site in sites:
            key = (site["scheme"], site["host"], site["port"])
            rows = by_site.get(key, [])
            path_independent_scope = all(
                rule.path in ({"", "*"} if rule.match_type == "glob" else {".*"})
                or (rule.match_type == "glob" and rule.path == "/*"
                    and site["scheme"] in {"http", "https"})
                for rule in active_rules
            )
            if not active_rules:
                inside = True
            elif path_independent_scope or site["paths"] == 0:
                inside = engine.scope.contains(*key, "/")
            else:
                def matches_site_path(path: str) -> bool:
                    return engine.scope.contains(*key, path)

                inside = await asyncio.to_thread(
                    store.any_path_for_site,
                    *key,
                    matches_site_path,
                )
            if in_scope_only and not inside:
                continue
            item = {**site, "in_scope": inside}
            if with_paths:
                # Not "paths": that key is already the count of them.
                item["path_items"] = rows
            items.append(item)
        return {"sites": items}

    @app.get("/api/sitemap/paths")
    async def sitemap_paths(
        host: str,
        scheme: str = "https",
        port: int | None = None,
        port_is_null: bool = False,
        in_scope_only: bool = False,
        path_prefix: str | None = None,
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        predicate, site_wide = await endpoint_scope_mode(in_scope_only)
        if predicate is not None and site_wide and (port is not None or port_is_null):
            if not predicate(scheme, host, port, "/"):
                return {"items": [], "count": 0}
            predicate = None
        return await asyncio.to_thread(
            store.page_paths_for_site,
            scheme, host, port,
            path_prefix=path_prefix, limit=limit, offset=offset,
            port_is_null=port_is_null,
            scope_predicate=predicate,
        )

    @app.get("/api/sitemap/folders")
    async def sitemap_folders(
        host: str, scheme: str = "https", port: int | None = None,
        port_is_null: bool = False, path_prefix: str | None = None,
        in_scope_only: bool = False,
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        predicate, site_wide = await endpoint_scope_mode(in_scope_only)
        if predicate is not None and site_wide and (port is not None or port_is_null):
            if not predicate(scheme, host, port, "/"):
                return {"items": [], "has_more": False}
            predicate = None
        return await asyncio.to_thread(
            store.page_folders_for_site, scheme, host, port,
            path_prefix=path_prefix, limit=limit, offset=offset,
            port_is_null=port_is_null,
            scope_predicate=predicate,
        )

    async def endpoint_scope_mode(in_scope_only: bool) -> tuple[Any, bool]:
        if not in_scope_only:
            return None, False
        rules = [rule for rule in engine.scope.scope.rules if rule.enabled]
        if not rules:
            return None, False
        def any_path(rule: Any) -> bool:
            return rule.path in ("", "*") or (
                rule.match_type == "regex" and rule.path == ".*"
            )
        site_wide = all(any_path(rule) for rule in rules)
        if not site_wide and all(
            any_path(rule) or (rule.match_type == "glob" and rule.path == "/*")
            for rule in rules
        ):
            site_wide = await asyncio.to_thread(store.all_paths_start_with_slash)
        return engine.scope.contains, site_wide

    @app.get("/api/endpoints")
    async def endpoints(
        host: str | None = None,
        in_scope_only: bool = False,
        limit: int = Query(5000, ge=1, le=20000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        predicate, site_wide = await endpoint_scope_mode(in_scope_only)
        return await asyncio.to_thread(
            store.page_endpoints, host=host, limit=limit, offset=offset,
            scope_predicate=predicate, scope_site_wide=site_wide,
        )

    @app.get("/api/endpoints/flows")
    async def endpoint_flows(
        scheme: str,
        host: str,
        method: str,
        template: str,
        port: int | None = None,
        in_scope_only: bool = False,
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        predicate, site_wide = await endpoint_scope_mode(in_scope_only)
        return await asyncio.to_thread(
            store.page_endpoint_flows, scheme, host, port, method, template,
            limit=limit, offset=offset,
            scope_predicate=predicate, scope_site_wide=site_wide,
        )

    # --- fuzzer (M5) ----------------------------------------------------
    @app.post("/api/fuzzer/positions")
    async def fuzzer_positions(body: PositionsBody) -> dict[str, Any]:
        try:
            positions = find_positions(body.template)
            return {
                "positions": [
                    {"start": p.start, "end": p.end, "value": p.value}
                    for p in positions
                ],
                "count": len(positions),
                "preview": strip_markers(body.template),
            }
        except FuzzerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/fuzzer/plan")
    async def fuzzer_plan(body: FuzzRunBody) -> dict[str, Any]:
        try:
            total = engine.fuzzer.plan(
                mode=body.mode,  # type: ignore[arg-type]
                template=body.template,
                payload_sets=body.payload_sets,
                url=body.url,
                use_host_header=body.use_host_header,
            )
        except FuzzerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"total": total}

    def _resolve_payload_sets(body: FuzzRunBody) -> list[list[str]]:
        """Literal lists first, then any saved sets named by id.

        Both are allowed so a quick one-off run does not need a saved
        set, and a real wordlist does not need to be posted every time.
        """
        sets = [list(entry) for entry in body.payload_sets]
        for set_id in body.payload_set_ids:
            found = store.payload_sets.get(set_id)
            if found is None:
                raise HTTPException(
                    status_code=404, detail=f"payload set not found: {set_id}"
                )
            sets.append(found.payloads)
        return sets

    def _speed(body: FuzzRunBody) -> RunSpeed:
        try:
            return RunSpeed(
                concurrency=(
                    body.concurrency
                    if body.concurrency is not None
                    else DEFAULT_CONCURRENCY
                ),
                delay=body.delay or 0.0,
            )
        except FuzzerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/fuzzer/runs")
    async def fuzzer_start(body: FuzzRunBody) -> dict[str, Any]:
        _require_automatic_framing(body.auto_content_length)
        try:
            async with project_import_lock:
                run = await engine.fuzzer.start(
                    url=body.url,
                    template=body.template,
                    mode=body.mode,  # type: ignore[arg-type]
                    payload_sets=_resolve_payload_sets(body),
                    speed=_speed(body),
                    http_mode=body.http_mode,
                    auto_content_length=body.auto_content_length,
                    use_host_header=body.use_host_header,
                )
        except FuzzerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run.summary()

    # --- payload sets -----------------------------------------------------
    @app.get("/api/payload-sets")
    async def payload_sets_list() -> dict[str, Any]:
        """Names and sizes only: a picker does not need 30,000 entries."""
        items = await asyncio.to_thread(store.payload_sets.list)
        return {"items": [s.summary() for s in items]}

    @app.get("/api/payload-sets/{set_id}")
    async def payload_set_get(set_id: str) -> dict[str, Any]:
        found = await asyncio.to_thread(store.payload_sets.get, set_id)
        if found is None:
            raise HTTPException(status_code=404, detail="payload set not found")
        return found.as_dict()

    @app.post("/api/payload-sets")
    async def payload_set_save(body: PayloadSetBody) -> dict[str, Any]:
        try:
            saved = await asyncio.to_thread(
                lambda: store.payload_sets.save(
                    name=body.name,
                    payloads=parse_payloads(body.payloads),
                    source=body.source,
                )
            )
        except PayloadSetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return saved.summary()

    @app.patch("/api/payload-sets/{set_id}")
    async def payload_set_rename(set_id: str, body: PayloadSetRename) -> dict[str, Any]:
        try:
            renamed = await asyncio.to_thread(
                store.payload_sets.rename, set_id, body.name
            )
        except PayloadSetError as exc:
            status = 404 if "not found" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return renamed.summary()

    @app.delete("/api/payload-sets/{set_id}")
    async def payload_set_delete(set_id: str) -> dict[str, Any]:
        removed = await asyncio.to_thread(store.payload_sets.delete, set_id)
        if not removed:
            raise HTTPException(status_code=404, detail="payload set not found")
        return {"ok": True}

    # --- wordlists --------------------------------------------------------
    @app.get("/api/wordlists")
    async def wordlists_catalogue() -> dict[str, Any]:
        """What can be fetched. A fixed list, not a directory listing."""
        return {"items": wordlists.catalogue(), "ref": wordlists.SECLISTS_REF}

    @app.post("/api/wordlists/import")
    async def wordlist_import(body: WordlistImportBody) -> dict[str, Any]:
        """Fetch a wordlist and keep it as a payload set.

        Nothing is fetched until this is called: a proxy that reaches out
        on its own is not one to trust.
        """
        try:
            entry, payloads = await wordlists.fetch(body.list_id, lockdown)
        except wordlists.WordlistError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        try:
            saved = await asyncio.to_thread(
                lambda: store.payload_sets.save(
                    name=body.name or entry.name,
                    payloads=payloads,
                    source=entry.url,
                )
            )
        except PayloadSetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return saved.summary()

    @app.get("/api/fuzzer/runs")
    async def fuzzer_list() -> dict[str, Any]:
        return {
            "items": [run.summary() for run in sorted(engine.fuzzer.runs.values(), key=lambda run: run.started_at, reverse=True)],
        }

    @app.get("/api/fuzzer/runs/{run_id}")
    async def fuzzer_get(run_id: str) -> dict[str, Any]:
        try:
            run = engine.fuzzer.get(run_id)
            detail = run.as_dict()
            if engine.fuzzer.store is not None:
                detail["results"] = await asyncio.to_thread(store.get_fuzzer_results, run_id)
                detail["completed"] = len(detail["results"])
            return detail
        except FuzzerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/fuzzer/runs/{run_id}/stop")
    async def fuzzer_stop(run_id: str) -> dict[str, Any]:
        try:
            async with project_import_lock:
                return (await engine.fuzzer.stop(run_id)).summary()
        except FuzzerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # --- decoder / diff (M6) ------------------------------------------
    @app.get("/api/codecs")
    async def list_codecs() -> dict[str, Any]:
        return available_codecs()

    @app.post("/api/decode")
    async def decode_chain(body: DecodeBody) -> dict[str, Any]:
        steps = [
            ChainStep(codec=s.codec, direction=s.direction)  # type: ignore[arg-type]
            for s in body.steps
        ]
        try:
            outputs = run_chain(body.value, steps)
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CodecError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "input": body.value,
            "steps": outputs,
            "output": outputs[-1]["value"] if outputs else body.value,
        }

    def _inspect_context(body: InspectBody) -> inspector.Context:
        if len(body.value) > INSPECT_LIMIT or len(body.request) > 4 * INSPECT_LIMIT:
            raise HTTPException(status_code=413, detail="INSPECT_TOO_LARGE")
        return inspector.Context(
            request=body.request,
            form=body.form,
            locale=body.locale,
            preferred=body.preferred,
            referer_charset=store.page_charset,
        )

    @app.post("/api/inspect")
    async def inspect_value(body: InspectBody) -> dict[str, Any]:
        ctx = _inspect_context(body)
        try:
            return await asyncio.to_thread(
                inspector.inspect,
                body.value,
                ctx,
                body.charset,
                body.decode_steps,
            )
        except inspector.InspectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/inspect/apply")
    async def inspect_apply(body: InspectBody) -> dict[str, Any]:
        if body.text is None:
            raise HTTPException(status_code=422, detail="text is required")
        ctx = _inspect_context(body)
        try:
            value = await asyncio.to_thread(
                inspector.write,
                body.value,
                body.text,
                ctx,
                body.charset,
                body.decode_steps,
            )
        except inspector.InspectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"value": value}

    # difflib is quadratic in the worst case: 20 KB compared by character
    # took minutes. The Diff tab now compares in the UI; this endpoint stays
    # for API callers, bounded and off the event loop the proxy runs on.
    COMPARE_LIMITS = {"byte": 5_000, "word": 50_000}

    @app.post("/api/compare")
    async def compare_texts(body: CompareBody) -> dict[str, Any]:
        limit = COMPARE_LIMITS.get(body.mode)
        if limit is not None and max(len(body.left), len(body.right)) > limit:
            raise HTTPException(
                status_code=413,
                detail=f"{body.mode} comparison is limited to {limit:,} characters per side",
            )
        try:
            return await asyncio.to_thread(compare, body.left, body.right, body.mode)  # type: ignore[arg-type]
        except CodecError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- CA certificate / settings ----------------------------------------
    # Only the public CA certificate is exposed; the private key never is
    # (codex.md §10).
    CA_FILES = {
        "pem": "mitmproxy-ca-cert.pem",
        "cer": "mitmproxy-ca-cert.cer",
        "p12": "mitmproxy-ca-cert.p12",
    }

    @app.get("/api/ca")
    async def ca_info() -> dict[str, Any]:
        available = {
            fmt: (settings.confdir / filename).exists()
            for fmt, filename in CA_FILES.items()
        }
        return {
            "confdir": str(settings.confdir),
            "available": available,
            "install_url": "http://mitm.it",
            "proxy": f"{settings.proxy_host}:{settings.proxy_port}",
            "system_trust": await asyncio.to_thread(ca_trust.system_trust, settings.confdir),
        }

    @app.get("/api/ca/{fmt}")
    async def ca_download(fmt: str) -> FileResponse:
        filename = CA_FILES.get(fmt)
        if filename is None:
            raise HTTPException(status_code=404, detail=f"unknown format {fmt!r}")
        path = settings.confdir / filename
        if not path.exists():
            raise HTTPException(
                status_code=404,
                detail="CA not generated yet; start the proxy once",
            )
        return FileResponse(
            path, filename=filename, media_type="application/octet-stream"
        )

    # --- events / logger --------------------------------------------------
    @app.get("/api/events")
    async def list_events(limit: int = Query(200, ge=1, le=2000)) -> dict[str, Any]:
        rows = await asyncio.to_thread(store.list_events, limit)
        return {"items": rows, "count": len(rows)}

    # --- plugins (M7) -----------------------------------------------------
    @app.get("/api/plugins")
    async def list_plugins() -> dict[str, Any]:
        await engine.plugins.refresh()
        return {
            "items": engine.plugins.list(),
            "directory": str(settings.plugins_dir),
            "safe_mode": engine.plugins.safe_mode,
            "suspended": engine.plugins.suspended,
            "suspended_reason": (
                engine.plugins.suspended_reason if engine.plugins.suspended else None
            ),
            "development_mode": settings.plugin_dev_mode,
        }

    @app.get("/api/plugin-samples")
    async def list_plugin_samples() -> dict[str, Any]:
        await engine.plugins.refresh()
        items = await asyncio.to_thread(bundled_samples)
        for item in items:
            plugin = engine.plugins.plugins.get(str(item["id"]))
            item["installed"] = plugin is not None
            item["installed_version"] = (
                plugin.meta.get("version") if plugin is not None else None
            )
        return {"items": items}

    @app.post("/api/plugin-samples/{plugin_id}/install")
    async def install_plugin_sample(plugin_id: str) -> dict[str, Any]:
        """Install a local bundled sample, but never enable it implicitly."""

        try:
            archive = await asyncio.to_thread(bundled_sample_archive, plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="plugin sample not found") from exc
        try:
            result = await asyncio.to_thread(
                engine.plugin_packages.install,
                archive,
                allow_unsigned=True,
                install_record={"source": "bundled"},
            )
            await engine.plugins.refresh()
            plugin = engine.plugins.get(plugin_id)
            return {**result, "plugin": plugin.as_dict()}
        except PluginPackageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ui/requests/{request_id}")
    async def answer_ui_request(request_id: str, request: Request) -> dict[str, Any]:
        """Answer a ui.request event: PNG bytes for a capture, JSON otherwise."""
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_CAPTURE_BYTES:
                raise HTTPException(status_code=413, detail="window capture is too large")
        if request.headers.get("content-type", "").split(";")[0].strip() == "image/png":
            if not body.startswith(b"\x89PNG\r\n\x1a\n"):
                raise HTTPException(status_code=422, detail="window capture is not a PNG")
            result: dict[str, Any] = {"ok": True, "png": bytes(body)}
        else:
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise HTTPException(status_code=422, detail="invalid UI answer") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
                raise HTTPException(status_code=422, detail="invalid UI answer")
            result = {"ok": payload["ok"], "error": str(payload.get("error") or "")[:500]}
        if not engine.ui.resolve(request_id, result):
            raise HTTPException(status_code=404, detail="UI request not found")
        return {"ok": True}

    @app.post("/api/plugins/{name}/enable")
    async def enable_plugin(name: str) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            return (await engine.plugins.enable_async(name)).as_dict()
        except PluginError as exc:
            status = 404 if "not found" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.post("/api/plugins/{name}/disable")
    async def disable_plugin(name: str) -> dict[str, Any]:
        try:
            return (await engine.plugins.disable_async(name)).as_dict()
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/plugins/{name}/reload")
    async def reload_plugin(name: str) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            return (await engine.plugins.reload_async(name)).as_dict()
        except PluginError as exc:
            status = 404 if "not found" in str(exc) else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.put("/api/plugins/order")
    async def order_plugins(names: list[str]) -> dict[str, Any]:
        try:
            return {"items": await engine.plugins.set_order(names)}
        except PluginError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/plugins/{name}/auto-reload")
    async def auto_reload_plugin(name: str, enabled: bool) -> dict[str, Any]:
        try:
            return (await engine.plugins.set_auto_reload(name, enabled)).as_dict()
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/plugin-contributions")
    async def plugin_contributions() -> dict[str, Any]:
        """Serializable catalogue of every live SDK contribution."""

        return engine.plugins.registry.list()

    @app.post("/api/plugins/install")
    async def install_plugin_package(
        request: Request,
        allow_unsigned: bool = True,
        replace: bool = False,
        enable: bool = False,
    ) -> dict[str, Any]:
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_ARCHIVE_BYTES:
                raise HTTPException(status_code=413, detail="package archive exceeds 50 MiB")
            chunks.append(chunk)
        archive = b"".join(chunks)
        try:
            result = await asyncio.to_thread(
                engine.plugin_packages.install,
                archive,
                allow_unsigned=allow_unsigned,
                replace=replace,
            )
            # A replaced package must not keep running the old code, and its
            # metadata only refreshes while unloaded.
            existing = engine.plugins.plugins.get(result["id"])
            restore_enabled = bool(existing and existing.enabled)
            if existing is not None and existing.loaded:
                await engine.plugins.disable_async(existing.name)
            await engine.plugins.refresh()
            plugin = engine.plugins.get(result["id"])
            if enable or restore_enabled:
                plugin = await engine.plugins.enable_async(plugin.name)
            return {**result, "plugin": plugin.as_dict()}
        except PluginPackageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/plugins/install-development")
    async def install_development_plugin(
        payload: PluginDevelopmentInstall,
    ) -> dict[str, Any]:
        try:
            result = await asyncio.to_thread(
                engine.plugin_packages.install_development, Path(payload.path)
            )
            await engine.plugins.refresh()
            await engine.plugins.set_auto_reload(result["id"], True)
            return {
                **result,
                "plugin": engine.plugins.get(result["id"]).as_dict(),
            }
        except (PluginPackageError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/plugins/{name}/package")
    async def uninstall_plugin_package(name: str) -> dict[str, Any]:
        try:
            plugin = engine.plugins.get(name)
            if plugin.package_root is None:
                raise PluginPackageError(f"installed package not found: {name}")
            if plugin.loaded or plugin.enabled:
                await engine.plugins.disable_async(name)
            result = await asyncio.to_thread(engine.plugin_packages.uninstall, name)
            await engine.plugins.refresh()
            return result
        except PluginPackageError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/plugin-catalogue")
    async def plugin_catalogue(refresh: bool = False) -> dict[str, Any]:
        # Only a refresh leaves the machine; the cached catalogue is local.
        if refresh:
            lockdown.require_outbound("plugin catalogue refresh")
        try:
            result = await asyncio.to_thread(
                engine.plugin_catalogue.catalogue, refresh=refresh
            )
            if refresh:
                await engine.plugins.refresh()
            return result
        except PluginCatalogueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/plugin-catalogue/sources")
    async def save_plugin_catalogue_sources(
        payload: PluginCatalogueSourcesBody,
    ) -> dict[str, Any]:
        try:
            sources = await asyncio.to_thread(
                engine.plugin_catalogue.save_sources,
                [source.model_dump() for source in payload.sources],
            )
            broker.publish("plugins.catalogue", {"sources": sources})
            return {"sources": sources}
        except PluginCatalogueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/plugin-catalogue/install")
    async def install_catalogue_plugin(
        payload: PluginCatalogueInstallBody,
    ) -> dict[str, Any]:
        # Refuse before the installed plugin is torn down, so a blocked
        # install leaves the working one running.
        check = lockdown.download_guard("plugin catalogue install")
        try:
            install_release = await asyncio.to_thread(
                engine.plugin_catalogue.prepare_install, payload.source, payload.plugin, payload.version
            )
        except (PluginCatalogueError, PluginPackageError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        async with engine.project_lock:
            check()
            existing = engine.plugins.plugins.get(payload.plugin)
            restore_enabled = bool(existing and existing.enabled)
            if existing is not None and (existing.loaded or existing.enabled):
                await engine.plugins.disable_async(payload.plugin)
            try:
                result = await asyncio.to_thread(install_release)
                await engine.plugins.refresh()
                plugin = engine.plugins.get(payload.plugin)
                if payload.enable or restore_enabled:
                    plugin = await engine.plugins.enable_async(plugin.name)
                broker.publish("plugins.catalogue", {"installed": result})
                return {**result, "plugin": plugin.as_dict()}
            except (PluginCatalogueError, PluginPackageError) as exc:
                await engine.plugins.refresh()
                if restore_enabled and payload.plugin in engine.plugins.plugins:
                    await engine.plugins.enable_async(payload.plugin)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except PluginError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/plugins/{name}/rollback")
    async def rollback_plugin(
        name: str, payload: PluginRollbackBody
    ) -> dict[str, Any]:
        restore_enabled = False
        try:
            plugin = engine.plugins.get(name)
            restore_enabled = plugin.enabled
            if plugin.loaded or plugin.enabled:
                await engine.plugins.disable_async(name)
            result = await asyncio.to_thread(
                engine.plugin_packages.rollback, name, payload.version
            )
            await engine.plugins.refresh()
            plugin = engine.plugins.get(name)
            if restore_enabled:
                plugin = await engine.plugins.enable_async(name)
            broker.publish("plugins.catalogue", {"rolled_back": result})
            return {**result, "plugin": plugin.as_dict()}
        except PluginPackageError as exc:
            await engine.plugins.refresh()
            if restore_enabled and name in engine.plugins.plugins:
                await engine.plugins.enable_async(name)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/plugin-ui/{name}/{asset:path}")
    async def plugin_ui_asset(name: str, asset: str) -> FileResponse:
        try:
            plugin = engine.plugins.get(name)
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not plugin.loaded or plugin.package_root is None or not plugin.meta.get("ui"):
            raise HTTPException(status_code=404, detail="plugin UI is not active")
        root = (plugin.package_root / "ui").resolve()
        candidate = (root / asset).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="UI asset not found") from exc
        relative = candidate.relative_to(plugin.package_root.resolve()).as_posix()
        integrity = load_manifest(plugin.package_root).integrity
        if (
            relative not in integrity
            or not candidate.is_file()
            or (
                not plugin.package_root.is_symlink()
                and file_sha256(candidate) != integrity[relative]
            )
        ):
            raise HTTPException(status_code=404, detail="UI asset not found")
        # WKWebView versions can resolve CSP 'self' against the sandbox's opaque
        # origin and refuse external CSS/scripts. Explicit package-scoped sources
        # keep those assets loadable without granting allow-same-origin or network
        # access. Use configured loopback addresses, never the request Host header.
        asset_sources = " ".join(
            f"http://{host}:{settings.api_port}/api/plugin-ui/{name}/"
            for host in ("127.0.0.1", "localhost")
        )
        return FileResponse(
            candidate,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    f"default-src 'none'; script-src 'self' {asset_sources}; "
                    f"style-src 'self' 'unsafe-inline' {asset_sources}; "
                    f"img-src 'self' data: {asset_sources}; font-src 'self' {asset_sources}; "
                    "connect-src 'none'; "
                    "base-uri 'none'; form-action 'none'; navigate-to 'none'; "
                    "frame-src 'none'; frame-ancestors 'self' http://127.0.0.1:5173 "
                    "http://localhost:5173 tauri://localhost http://tauri.localhost "
                    "https://tauri.localhost; sandbox allow-scripts"
                    + (" allow-downloads" if "ui.downloads" in plugin.meta.get("package", {}).get("permissions", []) else "")
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/plugins/{name}/settings")
    async def plugin_settings(name: str) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            return engine.plugins.registry.settings(name)
        except (PluginError, PluginApiError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/plugins/{name}/diagnostics")
    async def plugin_diagnostics(name: str) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            return engine.plugins.registry.diagnostics(name)
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/plugins/{name}/logs")
    async def plugin_logs(
        name: str,
        after: int = Query(0, ge=0),
        limit: int = Query(500, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            return engine.plugins.registry.logs(name, after=after, limit=limit)
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/plugins/{name}/logs")
    async def clear_plugin_logs(name: str) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            return engine.plugins.registry.clear_logs(name)
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/plugins/{name}/diagnostics/reset")
    async def reset_plugin_diagnostics(name: str) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            result = engine.plugins.registry.reset_diagnostics(name)
            broker.publish("plugins.diagnostics", {"plugin": name, "reset": True})
            return result
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/plugins/{name}/settings")
    async def patch_plugin_settings(
        name: str, payload: PluginSettingsPatch
    ) -> dict[str, Any]:
        try:
            engine.plugins.get(name)
            for key, value in payload.values.items():
                engine.plugins.registry.set_setting(name, key, value)
            broker.publish("plugins.settings", {"plugin": name})
            return engine.plugins.registry.settings(name)
        except PluginApiError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/plugin-actions/{action_id}/invoke")
    async def invoke_plugin_action(
        action_id: str, payload: PluginActionBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            result = await engine.plugins.registry.invoke_action(
                action_id, payload.context
            )
            return {"result": result}
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            status = 404 if str(exc).startswith("unknown") else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.post("/api/plugin-payload-generators/{generator_id}/generate")
    async def generate_plugin_payloads(
        generator_id: str, payload: PluginPayloadGeneratorBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            values = await engine.plugins.registry.generate_payloads(
                generator_id, payload.options
            )
            return {"values": values, "count": len(values)}
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            status = 404 if str(exc).startswith("unknown") else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.post("/api/plugin-payload-processors/{processor_id}/process")
    async def process_plugin_payload(
        processor_id: str, payload: PluginPayloadProcessorBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            value = await engine.plugins.registry.process_payload(
                processor_id, payload.value, payload.context
            )
            return {"value": value}
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            status = 404 if str(exc).startswith("unknown") else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.post("/api/plugin-message-views/{view_id}/render")
    async def render_plugin_message_view(
        view_id: str, payload: PluginMessageViewRenderBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            text = await engine.plugins.registry.render_message_view(
                view_id, payload.message
            )
            return {"text": text}
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            status = 404 if str(exc).startswith("unknown") else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @app.post("/api/plugin-message-views/{view_id}/apply")
    async def apply_plugin_message_view(
        view_id: str, payload: PluginMessageViewApplyBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            raw = await engine.plugins.registry.apply_message_view(
                view_id, payload.text, payload.message
            )
            return {"raw": raw}
        except PluginApiError as exc:
            lockdown.require_outbound("plugin execution")
            status = 404 if str(exc).startswith("unknown") else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    # --- scanner and issues ---------------------------------------------
    @app.get("/api/issues")
    async def list_issues(
        status: str | None = None,
        severity: str | None = None,
        host: str | None = None,
        search: str | None = None,
        limit: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        if status not in (None, "open", "resolved", "false_positive"):
            raise HTTPException(status_code=422, detail="invalid issue status")
        if severity not in (None, "info", "low", "medium", "high", "critical"):
            raise HTTPException(status_code=422, detail="invalid issue severity")
        items = await asyncio.to_thread(
            store.list_issues,
            status=status,
            severity=severity,
            host=host,
            search=search,
            limit=limit,
        )
        summary = await asyncio.to_thread(store.issue_summary)
        return {"items": items, "count": len(items), "summary": summary}

    @app.get("/api/issues/{issue_id}")
    async def get_issue(issue_id: str) -> dict[str, Any]:
        issue = await asyncio.to_thread(store.get_issue, issue_id)
        if issue is None:
            raise HTTPException(status_code=404, detail="issue not found")
        return issue

    @app.patch("/api/issues/{issue_id}")
    async def patch_issue(
        issue_id: str, payload: IssueStatusPatch
    ) -> dict[str, Any]:
        if payload.status not in ("open", "resolved", "false_positive"):
            raise HTTPException(status_code=422, detail="invalid issue status")
        issue = await asyncio.to_thread(
            store.set_issue_status, issue_id, payload.status
        )
        if issue is None:
            raise HTTPException(status_code=404, detail="issue not found")
        broker.publish("issues.changed", issue)
        return issue

    @app.delete("/api/issues/{issue_id}")
    async def delete_issue(issue_id: str) -> dict[str, Any]:
        deleted = await asyncio.to_thread(store.delete_issue, issue_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="issue not found")
        broker.publish("issues.changed", {"id": issue_id, "deleted": True})
        return {"id": issue_id, "deleted": True}

    @app.get("/api/scanner")
    async def scanner_state() -> dict[str, Any]:
        contributions = engine.plugins.registry.list()
        return {
            "passive_enabled": engine.scanner.passive_enabled,
            "passive_checks": contributions["passive_scanners"],
            "active_checks": contributions["active_scanners"],
            "jobs": [job.as_dict() for job in engine.scanner.jobs.values()],
        }

    @app.patch("/api/scanner/passive")
    async def set_passive_scanner(enabled: bool) -> dict[str, Any]:
        engine.scanner.set_passive_enabled(enabled)
        return {"passive_enabled": enabled}

    @app.post("/api/scanner/passive/{flow_id}")
    async def run_passive_scanner(flow_id: str) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        preview = await asyncio.to_thread(
            store.get_preview, flow_id, body_limit=MAX_SCAN_BODY_BYTES
        )
        if preview is None or preview[0].type != "http":
            raise HTTPException(status_code=404, detail="HTTP flow not found")
        record = preview[0]
        lockdown.require_outbound("plugin execution")
        issues = await engine.scanner.scan_passive(request_snapshot(record))
        lockdown.require_outbound("plugin execution")
        return {"items": issues, "count": len(issues)}

    @app.post("/api/scanner/active/{flow_id}")
    async def start_active_scan(
        flow_id: str, payload: ActiveScanBody
    ) -> dict[str, Any]:
        lockdown.require_outbound("plugin execution")
        try:
            job = await engine.scanner.start_active(
                flow_id,
                check_ids=payload.check_ids or None,
                concurrency=payload.concurrency,
                requests_per_second=payload.requests_per_second,
            )
            return job.as_dict()
        except ScannerError as exc:
            lockdown.require_outbound("plugin execution")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/scanner/jobs/{job_id}")
    async def get_scan_job(job_id: str) -> dict[str, Any]:
        try:
            return engine.scanner.get_job(job_id).as_dict()
        except ScannerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/scanner/jobs/{job_id}/stop")
    async def stop_scan_job(job_id: str) -> dict[str, Any]:
        try:
            job = engine.scanner.stop_job(job_id)
            await asyncio.sleep(0)
            return job.as_dict()
        except ScannerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.websocket("/ws")
    async def ws_stream(websocket: WebSocket) -> None:
        if not valid_management_host(websocket, settings):
            await websocket.close(code=1008, reason="Host refused")
            return
        origin = websocket.headers.get("origin")
        if origin is not None and not allowed_origin.fullmatch(origin):
            await websocket.close(code=1008, reason="origin refused")
            return

        protocols = {
            item.strip()
            for item in websocket.headers.get("sec-websocket-protocol", "").split(",")
            if item.strip()
        }
        if settings.api_token is not None:
            authenticated = any(
                item.startswith("lanius-auth-")
                and secrets.compare_digest(
                    item.removeprefix("lanius-auth-"), settings.api_token
                )
                for item in protocols
            )
            if not authenticated:
                await websocket.close(code=1008, reason="authentication required")
                return

        await websocket.accept(subprotocol="lanius" if "lanius" in protocols else None)
        async with broker.stream() as queue:
            await websocket.send_json({"type": "hello", "data": {"version": __version__}})
            try:
                while True:
                    event = await queue.get()
                    await websocket.send_json(event)
            except WebSocketDisconnect:
                pass
            except Exception:  # pragma: no cover - defensive
                logger.exception("websocket stream error")

    return app
