"""Embedded mitmproxy engine (DumpMaster) lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import ipaddress
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from mitmproxy import options
from mitmproxy.proxy.mode_specs import ProxyMode
from mitmproxy.proxy.server import ConnectionHandler
from mitmproxy.tools.dump import DumpMaster
from mitmproxy_rs.local import LocalRedirector
import psutil

from .addons.capture import CaptureAddon
from .addons.intercept import InterceptAddon
from .addons.management import ManagementGuardAddon
from .addons.match_replace import MatchReplaceAddon
from .addons.replay import ReplayAddon
from .addons.websocket_proxy import WebSocketProxyAddon
from .addons.fuzzer import FuzzerAddon
from .addons.plugins import PluginManager
from .addons.scanner import ScannerAddon
from .plugin_packages import PluginPackageManager
from .plugin_catalogue import PluginCatalogueManager
from .addons.scope import ScopeManager
from .addons.egress_pin import EgressPinAddon
from .addons.scope_egress import ScopeEgressEarlyAddon, ScopeEgressGuardAddon
from .addons.system_trust import MacOSSystemTrustAddon
from .config import Settings
from .egress_pin import EgressPinPolicy
from .lockdown import LockdownPolicy
from .db.store import FlowStore
from .events import EventBroker
from .ui_bridge import UiBridge
from .tls import (
    DEFAULT_PROFILE,
    PROFILES as TLS_PROFILES,
    options_for,
    patch_version_probe,
    resolve_ciphers,
    supported_ciphers,
    tls13_ciphers,
    validate_ciphers,
)
from .upstream import UpstreamBridge, UpstreamCredential
from .http_protocol import HttpProtocolAddon, SETTING as HTTP_MODE_SETTING, project_mode, validate_mode
from . import error_page
from .tls_exceptions import (
    TLS_EXCEPTIONS_SETTING,
    TLS_INSECURE_SETTING,
    UpstreamTlsExceptionsAddon,
    dump_setting as dump_tls_exceptions,
    normalize_hosts as normalize_tls_exceptions,
    parse_setting as parse_tls_exceptions,
)
from .tls_trust import (
    TRUSTED_CA_SETTING,
    linux_ca_dir,
    parse_ca_bundle,
    upstream_ca_file,
)

logger = logging.getLogger(__name__)

BIND_TIMEOUT_SECONDS = 5.0
# mitmproxy marks a local mode running as soon as its in-process instance exists,
# but the OS redirector applies a new process filter asynchronously. Without a
# short settling period, the first request launched after Settings says the
# change is applied can escape capture. This was reproduced with the approved
# macOS redirector: an immediate curl was missed and the delayed request was
# captured.
LOCAL_CAPTURE_SETTLE_SECONDS = 1.0


# macOS ships the local-capture redirector as a system extension. It only
# takes effect once the user approves it, and until then mitmproxy reports
# the mode as running with no error, so the state has to be read from the
# OS instead. Reading it needs no privileges and takes milliseconds.
MACOS_REDIRECTOR_EXTENSION = "org.mitmproxy.macos-redirector"


# Approval changes only when the user acts on a system dialog, so asking
# the OS more than once every few seconds is wasted work. It is read on
# every status poll and by several tests, which on a slow machine adds up
# to minutes of subprocess spawning for an answer that did not change.
_STATE_TTL_SECONDS = 5.0
_state_cache: tuple[float, dict[str, object]] | None = None


def reset_local_capture_cache() -> None:
    """Forget the cached answer.

    For tests, which change what the OS would report between cases, and
    after anything that could plausibly have changed the approval.
    """
    global _state_cache
    _state_cache = None


def _local_redirector_unavailable_reason() -> str | None:
    """Native availability probe, split out so platform tests are deterministic."""
    return LocalRedirector.unavailable_reason()


def local_capture_state(*, refresh: bool = False) -> dict[str, object]:
    """Whether OS-level local capture is ready on this machine.

    Returns ``supported`` (does this platform have it at all),
    ``approved`` (may it actually run) and a ``detail`` string. On
    platforms where approval is not a concept, ``approved`` mirrors
    ``supported``.

    Cached briefly; pass ``refresh`` when the user has just been asked to
    approve something and the answer is expected to have changed.
    """
    global _state_cache
    if not refresh and _state_cache is not None:
        cached_at, cached = _state_cache
        if time.monotonic() - cached_at < _STATE_TTL_SECONDS:
            return cached
    state = _read_local_capture_state()
    _state_cache = (time.monotonic(), state)
    return state


def _read_local_capture_state() -> dict[str, object]:
    if sys.platform != "darwin":
        # There is no persistent approval state off macOS, but the native
        # redirector can still be unavailable because Windows is not elevated,
        # Linux lacks privileges/a new enough kernel, or the platform is not
        # supported at all. Report the dependency's real answer instead of
        # claiming every non-macOS machine is ready.
        try:
            reason = _local_redirector_unavailable_reason()
        except Exception as exc:  # pragma: no cover - native boundary
            reason = f"could not check local capture availability: {exc}"
        available = reason is None
        return {
            "supported": available,
            "approved": available,
            "detail": reason,
        }

    try:
        proc = subprocess.run(
            ["systemextensionsctl", "list"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"supported": True, "approved": False, "detail": str(exc)}

    for line in proc.stdout.splitlines():
        if MACOS_REDIRECTOR_EXTENSION not in line:
            continue
        state = ""
        if (match := re.search(r"\[(.+?)\]", line)) is not None:
            state = match.group(1).strip()
        # "activated enabled" is the working state; anything else, most
        # commonly "activated waiting for user", is not yet usable.
        return {
            "supported": True,
            "approved": state == "activated enabled",
            "detail": state or None,
        }

    return {
        "supported": True,
        "approved": False,
        "detail": "not installed",
    }


# Bind addresses with a meaning worth naming in the UI.
LOOPBACK = "127.0.0.1"
ALL_INTERFACES = "0.0.0.0"  # noqa: S104 - deliberate, and warned about in the UI


def _is_loopback(host: str) -> bool:
    """Is this address reachable only from this machine?"""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in {"localhost", ""}


def _bindable_addresses() -> list[dict[str, str]]:
    """Addresses this machine can bind, for the UI to offer.

    Includes the two that always make sense, then whatever the interfaces
    report, so a user can pick the LAN address a phone would point at
    rather than exposing every interface.
    """
    found: list[dict[str, str]] = [
        {"host": LOOPBACK, "label": "This machine only"},
        {"host": ALL_INTERFACES, "label": "All interfaces"},
    ]
    seen = {entry["host"] for entry in found}
    # Resolving the machine's hostname can spend tens of seconds in DNS on
    # macOS runners and on networks that do not publish a host record. The
    # interfaces themselves already contain the addresses we need.
    try:
        interfaces = psutil.net_if_addrs()
    except (OSError, RuntimeError):  # pragma: no cover - depends on the host OS
        logger.debug("could not enumerate local addresses", exc_info=True)
        return found
    for addresses in interfaces.values():
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            host = str(address.address)
            if host not in seen and not _is_loopback(host):
                found.append({"host": host, "label": host})
                seen.add(host)
    return found


class ProxyStartError(RuntimeError):
    """The proxy could not bind its listen address."""


@dataclass(frozen=True, slots=True)
class ProxyListenerConfig:
    """One browser-facing proxy socket owned by this project."""

    id: str
    host: str
    port: int


def normalize_upstream_url(value: str) -> str:
    """Accept an explicit HTTP, HTTPS or SOCKS5 proxy URL."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid upstream proxy address") from exc
    if (
        parsed.scheme not in {"http", "https", "socks5"}
        or not parsed.hostname
        or any(character.isspace() for character in parsed.hostname)
        or "," in parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("use an HTTP, HTTPS or SOCKS5 proxy URL without credentials or a path")
    if port is None:
        port = {"http": 80, "https": 443, "socks5": 1080}[parsed.scheme]
    if not 1 <= port <= 65535:
        raise ValueError("upstream proxy port must be between 1 and 65535")
    host = parsed.hostname
    authority = f"[{host}]" if ":" in host else host
    normalized = f"{parsed.scheme}://{authority}:{port}"
    if parsed.scheme != "socks5":
        try:
            ProxyMode.parse(f"upstream:{normalized}@8080")
        except ValueError as exc:
            raise ValueError("invalid upstream proxy address") from exc
    return normalized


def _upstream_credential(username: Any, password: Any) -> UpstreamCredential:
    if not isinstance(username, str) or not username.strip():
        raise ValueError("upstream proxy username must not be empty")
    if len(username) > 1024:
        raise ValueError("upstream proxy username is too long")
    if not isinstance(password, str):
        raise ValueError("upstream proxy password must be a string")
    if len(password) > 4096:
        raise ValueError("upstream proxy password is too long")
    return UpstreamCredential(username, password)


def _upstream_loops_back(url: str, listen_host: str, listen_port: int) -> bool:
    parsed = urlsplit(url)
    if parsed.port != listen_port:
        return False
    host = parsed.hostname or ""
    if host == listen_host:
        return True
    if _is_loopback(host):
        return listen_host in {ALL_INTERFACES, "::", ""} or _is_loopback(listen_host)
    if listen_host in {ALL_INTERFACES, "::", ""}:
        return host in {entry["host"] for entry in _bindable_addresses()}
    return False


class ProxyEngine:
    """Runs mitmproxy inside the app's asyncio loop."""

    def __init__(
        self, settings: Settings, store: FlowStore, broker: EventBroker,
        lockdown: LockdownPolicy | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.broker = broker
        self.lockdown = lockdown or LockdownPolicy.from_env(store)
        self.master: DumpMaster | None = None
        self.management_guard = ManagementGuardAddon(settings, self._connection_handler)
        self.scope = ScopeManager(store)
        self.scope_egress = ScopeEgressGuardAddon(self.scope, self.lockdown, broker)
        self.scope_egress_early = ScopeEgressEarlyAddon(self.scope_egress)
        self.egress_pin = EgressPinPolicy(store, self.lockdown)
        self.egress_pin.on_revoked = self._egress_pin_revoked
        self.egress_pin_guard = EgressPinAddon(self.egress_pin, broker)
        self._pin_closing: set[asyncio.Task[None]] = set()
        self.capture = CaptureAddon(store, broker, self.scope)
        self.match_replace = MatchReplaceAddon(store, broker)
        self.intercept = InterceptAddon(
            broker,
            store=store,
            scope_predicate=self.scope.contains,
            # A request edited while held does not fire the request hook a
            # second time. Persist it immediately so History can show the
            # final "Modified request" even before a response arrives.
            on_forwarded=self._intercept_forwarded,
            may_release=self.egress_pin_guard.allows_http,
        )
        self.websockets = WebSocketProxyAddon(broker, store=store, should_capture=self.capture.in_scope)
        self.replay = ReplayAddon(store)
        self.fuzzer = FuzzerAddon(self.replay, broker, store=store)
        self.plugin_packages = PluginPackageManager(
            settings.plugins_dir,
            trusted_keys_path=settings.plugin_trusted_keys,
            revocations_path=settings.plugin_revocations,
            development_mode=settings.plugin_dev_mode,
        )
        self.plugin_catalogue = PluginCatalogueManager(
            settings.plugin_catalogue_sources,
            settings.plugin_catalogue_cache,
            settings.plugin_revocations,
            self.plugin_packages,
            lockdown=self.lockdown,
        )
        self.plugins = PluginManager(
            settings.plugins_dir,
            store,
            broker,
            on_chain_changed=self._reorder_capture_last,
            user_values_path=settings.data_dir / "plugin-values.json",
            packages=self.plugin_packages,
            safe_mode=settings.disable_plugins,
            lockdown_enabled=lambda: self.lockdown.enabled,
            scope_predicate=self.scope.contains,
        )
        self.scanner = ScannerAddon(
            self.plugins.registry,
            store,
            broker,
            self.replay,
            self.scope,
        )
        self.plugins.registry.active_scan_start = self.scanner.start_active
        self.ui = UiBridge(broker)
        self.plugins.registry.ui_request = self.ui.request
        self._task: asyncio.Task[None] | None = None
        # Why the proxy is not listening, when it failed to start. The API
        # stays up so the user can fix the listener from the app itself.
        self.start_error: str | None = None
        self._listener_lock = asyncio.Lock()
        self.project_lock = asyncio.Lock()
        # Set by prepare_stop: the process is about to be killed, so nothing
        # may open the proxy or send traffic again.
        self.stopping = False
        # A saved listener overrides the defaults and the environment, since
        # it is the one a user chose deliberately.
        self._apply_saved_listener()
        self.upstream_hops: list[str] = []
        self.upstream_credentials: list[UpstreamCredential | None] = []
        self._upstream_bridge: UpstreamBridge | None = None
        self._apply_saved_upstream()

    def _connection_handler(self, client_id: str) -> ConnectionHandler | None:
        handler = self.replay.handlers.get(client_id)
        if handler is not None:
            return handler
        if self.master is None:
            return None
        return self.master.addons.get("proxyserver").connections.get(client_id)

    def _intercept_forwarded(self, flow: Any) -> bool:
        """Re-check edited requests before Intercept releases them."""
        allowed = self.scope_egress.allows_http(flow) and self.management_guard.allows_http(flow)
        if allowed:
            self.capture.request_updated(flow)
        return allowed

    LISTEN_HOST_SETTING = "listen_host"
    LISTEN_PORT_SETTING = "listen_port"
    LISTENERS_SETTING = "proxy_listeners"
    UPSTREAM_SETTING = "upstream_proxy_url"
    UPSTREAM_HOPS_SETTING = "upstream_proxy_hops"
    UPSTREAM_AUTH_SETTING = "upstream_proxy_auth"

    def _apply_saved_listener(self) -> None:
        """Load the listener collection, migrating the old pair of settings."""
        saved = self.store.get_setting(self.LISTENERS_SETTING)
        listeners: list[ProxyListenerConfig] | None = None
        primary_id: str | None = None
        if saved:
            try:
                payload = json.loads(saved)
                if not isinstance(payload, dict) or payload.get("version") != 1:
                    raise ValueError("unsupported listener settings version")
                raw_listeners = payload.get("listeners")
                if not isinstance(raw_listeners, list):
                    raise ValueError("listeners must be a list")
                listeners = []
                for raw in raw_listeners:
                    if not isinstance(raw, dict):
                        raise ValueError("listener must be an object")
                    listener_id = raw.get("id")
                    host = raw.get("host")
                    port = raw.get("port")
                    if (
                        not isinstance(listener_id, str)
                        or not isinstance(host, str)
                        or not isinstance(port, int)
                        or isinstance(port, bool)
                    ):
                        raise ValueError("listener id, host, or port has the wrong type")
                    listeners.append(ProxyListenerConfig(listener_id, host, port))
                primary_id = payload.get("primary_id")
                if not isinstance(primary_id, str):
                    raise ValueError("primary listener is missing")
                self._validate_listener_set(listeners, primary_id)
            except (ValueError, TypeError, ProxyStartError, json.JSONDecodeError) as exc:
                logger.warning("ignoring saved proxy listeners: %s", exc)
                listeners = None
                primary_id = None

        if listeners is None:
            host = self.store.get_setting(self.LISTEN_HOST_SETTING)
            if host:
                self.settings.proxy_host = host
            port = self.store.get_setting(self.LISTEN_PORT_SETTING)
            if port:
                try:
                    self.settings.proxy_port = int(port)
                except ValueError:
                    logger.warning("ignoring saved listener port %r", port)
            listeners = [
                ProxyListenerConfig("default", self.settings.proxy_host, self.settings.proxy_port)
            ]
            primary_id = "default"

        assert primary_id is not None
        self.listeners = listeners
        self.primary_listener_id = primary_id
        self._sync_primary_settings()
        if not saved:
            self._persist_listeners()

        if self.settings.startup_proxy is not None:
            host, port = self.settings.startup_proxy
            matching = next(
                (listener for listener in self.listeners
                 if (listener.host, listener.port) == (host, port)),
                None,
            )
            if matching is not None:
                self.primary_listener_id = matching.id
            else:
                self.listeners = [
                    ProxyListenerConfig(listener.id, host, port)
                    if listener.id == primary_id else listener
                    for listener in self.listeners
                ]
            self._sync_primary_settings()

    def _primary_listener(self) -> ProxyListenerConfig:
        return next(
            listener
            for listener in self.listeners
            if listener.id == self.primary_listener_id
        )

    def _sync_primary_settings(self) -> None:
        primary = self._primary_listener()
        # Keep the old Settings fields meaningful for browser launch, status,
        # shell integration, and third-party callers during the API transition.
        self.settings.proxy_host = primary.host
        self.settings.proxy_port = primary.port

    def _persist_listeners(self) -> None:
        payload = {
            "version": 1,
            "primary_id": self.primary_listener_id,
            "listeners": [
                {"id": listener.id, "host": listener.host, "port": listener.port}
                for listener in self.listeners
            ],
        }
        primary = self._primary_listener()
        self.store.batch_settings({
            self.LISTENERS_SETTING: json.dumps(payload, separators=(",", ":")),
            # Mirror the primary for older Lanius builds and project exports.
            self.LISTEN_HOST_SETTING: primary.host,
            self.LISTEN_PORT_SETTING: str(primary.port),
        })

    @staticmethod
    def _listeners_overlap(
        left: ProxyListenerConfig, right: ProxyListenerConfig
    ) -> bool:
        if left.port != right.port:
            return False
        if left.host == right.host:
            return True
        wildcards = {"", "0.0.0.0", "::"}
        return left.host in wildcards or right.host in wildcards

    def _validate_listener_set(
        self,
        listeners: list[ProxyListenerConfig],
        primary_id: str,
    ) -> None:
        if not listeners:
            raise ProxyStartError("at least one proxy listener is required")
        if len(listeners) > 16:
            raise ProxyStartError("a project can contain at most 16 proxy listeners")
        ids: set[str] = set()
        for listener in listeners:
            if not listener.id or listener.id in ids:
                raise ProxyStartError("proxy listener ids must be unique")
            ids.add(listener.id)
            if not listener.host.strip():
                raise ProxyStartError("bind address must not be empty")
            if not 1 <= listener.port <= 65535:
                raise ProxyStartError(
                    f"port {listener.port} is out of range (1-65535)"
                )
            if any(
                _upstream_loops_back(hop, listener.host, listener.port)
                for hop in getattr(self, "upstream_hops", [])
            ):
                raise ProxyStartError("upstream proxy points back to a listener")
        if primary_id not in ids:
            raise ProxyStartError("primary proxy listener does not exist")
        for index, listener in enumerate(listeners):
            for other in listeners[index + 1:]:
                if self._listeners_overlap(listener, other):
                    raise ProxyStartError(
                        f"proxy listeners overlap on port {listener.port}"
                    )

    def _apply_saved_upstream(self) -> None:
        saved = self.store.get_setting(self.UPSTREAM_HOPS_SETTING)
        if saved is None:
            legacy = self.store.get_setting(self.UPSTREAM_SETTING)
            saved = json.dumps([legacy]) if legacy else None
        if saved:
            try:
                hops = json.loads(saved)
                if not isinstance(hops, list) or not all(isinstance(hop, str) for hop in hops):
                    raise ValueError("invalid saved upstream chain")
                hops = [normalize_upstream_url(hop) for hop in hops]
                if any(
                    _upstream_loops_back(hop, listener.host, listener.port)
                    for hop in hops
                    for listener in self.listeners
                ):
                    raise ValueError("upstream proxy points back to the listener")
                self.upstream_hops = hops
            except (ValueError, TypeError) as exc:
                logger.warning("ignoring saved upstream proxy: %s", exc)

        self.upstream_credentials = [None] * len(self.upstream_hops)
        saved_auth = self.store.get_setting(self.UPSTREAM_AUTH_SETTING)
        if not saved_auth:
            return
        try:
            payload = json.loads(saved_auth)
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise ValueError("unsupported upstream authentication version")
            entries = payload.get("entries")
            if not isinstance(entries, list) or len(entries) != len(self.upstream_hops):
                raise ValueError("upstream authentication does not match the route")
            credentials: list[UpstreamCredential | None] = []
            for hop, entry in zip(self.upstream_hops, entries, strict=True):
                if entry is None:
                    credentials.append(None)
                    continue
                if not isinstance(entry, dict) or entry.get("url") != hop:
                    raise ValueError("upstream authentication does not match the route")
                credentials.append(
                    _upstream_credential(entry.get("username"), entry.get("password"))
                )
            self.upstream_credentials = credentials
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("ignoring saved upstream proxy authentication: %s", exc)

    def reload_route_settings(self) -> None:
        """Reload project-owned listeners and upstream route after an import.

        The caller stops the engine before replacing its database, so no live
        socket can observe the settings half-applied.
        """
        self._apply_saved_listener()
        self.upstream_hops = []
        self.upstream_credentials = []
        self._apply_saved_upstream()

    def _needs_upstream_bridge(self) -> bool:
        return any(self.upstream_credentials) or len(self.upstream_hops) > 1 or (
            bool(self.upstream_hops) and self.upstream_hops[0].startswith("socks5://")
        )

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _modes(self, extra: list[str] | None = None) -> list[str]:
        """The browser-facing proxy sockets, plus anything configured.

        ``extra`` overrides the saved local-capture setting, so a caller
        switching it off is not handed the old value back.
        """
        upstream = self._upstream_bridge.url if self._upstream_bridge else (
            self.upstream_hops[0] if self.upstream_hops else None
        )
        modes = [self._listener_mode(listener, upstream) for listener in self.listeners]
        modes.extend(self.settings.extra_modes)
        if extra is None:
            if (spec := self.local_capture_spec()) is not None:
                modes.append(f"local:{spec}" if spec else "local")
        else:
            modes.extend(extra)
        return modes

    def _listener_mode(
        self,
        listener: ProxyListenerConfig,
        upstream: str | None = None,
    ) -> str:
        if upstream is None:
            upstream = self._upstream_bridge.url if self._upstream_bridge else (
                self.upstream_hops[0] if self.upstream_hops else None
            )
        prefix = f"upstream:{upstream}" if upstream else "regular"
        return f"{prefix}@{listener.host}:{listener.port}"

    def _build_master(self) -> DumpMaster:
        self.scope_egress.reset_connections()
        opts = options.Options(
            listen_host=self.settings.proxy_host,
            confdir=str(self.settings.confdir),
            # The port goes on the mode rather than in listen_port. A global
            # listen_port is inherited by every mode, including local capture,
            # which binds nothing: mitmproxy then sees two servers on one
            # address and refuses any later change to the mode list. Naming
            # the port here keeps modes switchable at runtime.
            mode=self._modes(),
            tcp_hosts=list(self.settings.tcp_hosts),
        )
        master = DumpMaster(opts, with_termlog=False, with_dumper=False)
        # In eager mode mitmproxy may resolve/connect/TLS-handshake an HTTPS
        # origin before the decrypted path is visible. Strict scope egress
        # therefore uses lazy connections and approves the exact request first.
        master.options.update(
            connection_strategy=(
                "lazy" if self.lockdown.scope_egress_effective else "eager"
            )
        )
        # Applying a TLS option makes mitmproxy probe which versions this
        # OpenSSL supports, which raises rather than returning False here.
        patch_version_probe()
        # The TLS options only exist once the addons are loaded, so they
        # cannot go into Options() above.
        profile = self.store.get_setting(self.TLS_PROFILE_SETTING) or DEFAULT_PROFILE
        custom = self.store.get_setting(self.TLS_CIPHERS_SETTING) or None
        master.options.update(**options_for(profile, custom))
        master.options.update(
            ssl_insecure=self.tls_insecure(),
            ssl_verify_upstream_trusted_ca=upstream_ca_file(
                self.settings.data_dir,
                self.store.get_setting(TRUSTED_CA_SETTING) or "",
            ),
            ssl_verify_upstream_trusted_confdir=linux_ca_dir(),
        )
        if sys.platform == "darwin":
            master.addons.add(MacOSSystemTrustAddon(
                self.store.get_setting(TRUSTED_CA_SETTING) or ""
            ))
        # After every trust addon, so a per-host exception is the last word
        # for exactly those hosts and changes nothing for any other.
        master.addons.add(UpstreamTlsExceptionsAddon(self.tls_exceptions()))
        # Say "Lanius rejected the certificate" instead of a bare 502.
        error_page.install()
        # mitmproxy's errorcheck addon calls sys.exit() on startup errors, which
        # would tear down the host application. We surface errors ourselves.
        if (errorcheck := master.addons.get("errorcheck")) is not None:
            master.addons.remove(errorcheck)
        # Automatic replacements must be visible in Intercept, and capture
        # stays last so it persists the final form of each message.
        master.addons.add(self.scope_egress_early)
        # DNS resolution is itself outbound. Put the early guard before every
        # bundled addon so a DNS flow cannot reach mitmproxy's resolver first.
        master.addons.chain.remove(self.scope_egress_early)
        master.addons.chain.insert(0, self.scope_egress_early)
        # The public IP pin does not depend on the destination; it follows the
        # scope guard and still precedes every bundled addon and resolver.
        master.addons.add(self.egress_pin_guard)
        master.addons.chain.remove(self.egress_pin_guard)
        master.addons.chain.insert(1, self.egress_pin_guard)
        master.addons.add(self.match_replace)
        master.addons.add(self.intercept)
        master.addons.add(self.scope_egress)
        master.addons.add(self.management_guard)
        master.addons.add(self.websockets)
        master.addons.add(self.scanner)
        master.addons.add(self.capture)
        master.addons.add(HttpProtocolAddon(self.store))
        master.addons.add(self.replay)
        # Not via the running hook: it does not fire for every mode set.
        self.replay.attach(master.options)
        self.websockets.attach(master)
        self.plugins.addons = master.addons
        self.plugins.load_enabled()
        self._reorder_capture_last(master)
        return master

    def _reorder_capture_last(self, master: DumpMaster | None = None) -> None:
        """Analyze and persist final traffic content after user plugins.

        mitmproxy runs hooks in chain order. A plugin may edit a frame or
        request, so scanner and persistence hooks must run after it.
        """
        master = master or self.master
        if master is None:
            return
        chain = master.addons.chain
        protocol = master.addons.get("httpprotocoladdon")
        for addon in (protocol, self.scanner, self.websockets, self.capture):
            if addon is not None and addon in chain:
                chain.remove(addon)
                chain.append(addon)

    async def start(self) -> None:
        if self.running or self.stopping:
            return
        try:
            if self.settings.startup_proxy is not None:
                self._validate_listener_set(self.listeners, self.primary_listener_id)
            if self._needs_upstream_bridge():
                bridge = UpstreamBridge(self.upstream_hops, self.upstream_credentials)
                try:
                    await bridge.start()
                except (OSError, RuntimeError) as exc:
                    raise ProxyStartError(f"upstream chain could not start: {exc}") from exc
                self._upstream_bridge = bridge
            self.master = self._build_master()
            self._task = asyncio.create_task(self.master.run(), name="lanius-proxy")
            await self._await_bind()
            await self.plugins.start_runtime()
        except Exception as exc:
            self.start_error = str(exc)
            await self.stop()
            raise
        self.broker.publish(
            "engine.started",
            {
                "host": self.settings.proxy_host,
                "port": self.settings.proxy_port,
                "listeners": len(self.listeners),
            },
        )
        logger.info(
            "proxy listening on %s endpoint(s); primary is %s:%s",
            len([state for state in self._listener_states() if state["running"]]),
            self.settings.proxy_host,
            self.settings.proxy_port,
        )
        self.start_error = None
        self._report_mode_failures()

    def _listener_states(self) -> list[dict[str, Any]]:
        modes = {str(mode["spec"]): mode for mode in self.mode_status()}
        states: list[dict[str, Any]] = []
        for listener in self.listeners:
            mode = modes.get(self._listener_mode(listener))
            running = bool(mode and mode["running"] and mode["listening"])
            error = str(mode["error"]) if mode and mode["error"] else None
            if error is None and not running and listener.id == self.primary_listener_id:
                error = self.start_error
            states.append({
                "id": listener.id,
                "host": listener.host,
                "port": listener.port,
                "running": running,
                "error": error,
                "exposed": not _is_loopback(listener.host),
                "primary": listener.id == self.primary_listener_id,
            })
        return states

    def listeners_state(self) -> dict[str, Any]:
        """All configured browser-facing proxy sockets and their state."""
        return {
            "listeners": self._listener_states(),
            "primary_id": self.primary_listener_id,
            "addresses": _bindable_addresses(),
        }

    def listener_state(self) -> dict[str, Any]:
        """The primary listener, preserving the original API contract."""
        primary = next(
            state for state in self._listener_states() if state["primary"]
        )
        return {**primary, "addresses": _bindable_addresses()}

    def upstream_state(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.upstream_hops),
            "hops": list(self.upstream_hops),
            "url": self.upstream_hops[0] if len(self.upstream_hops) == 1 else None,
            "authentication": [
                None
                if credential is None
                else {"username": credential.username, "password_set": True}
                for credential in self.upstream_credentials
            ],
        }

    def product_route_proxy_url(self) -> str | None:
        """Proxy URL for product traffic that must follow the user route."""
        if self._upstream_bridge is not None:
            return self._upstream_bridge.url
        if self._needs_upstream_bridge():
            raise RuntimeError("upstream proxy route is not ready")
        return self.upstream_hops[0] if self.upstream_hops else None

    async def set_upstream(
        self,
        hops: list[str] | str | None,
        authentication: list[dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Apply an ordered proxy chain to the regular listener."""
        if isinstance(hops, str):
            hops = [hops]
        wanted = [normalize_upstream_url(hop) for hop in hops] if hops is not None else []
        if len(wanted) > 16:
            raise ValueError("an upstream chain can contain at most 16 hops")
        if any(
            _upstream_loops_back(hop, listener.host, listener.port)
            for hop in wanted
            for listener in self.listeners
        ):
            raise ValueError("upstream proxy points back to the listener")

        wanted_credentials: list[UpstreamCredential | None]
        if authentication is None:
            wanted_credentials = (
                list(self.upstream_credentials)
                if wanted == self.upstream_hops
                else [None for _ in wanted]
            )
        else:
            if len(authentication) != len(wanted):
                raise ValueError("authentication must have one entry per upstream hop")
            wanted_credentials = []
            for index, entry in enumerate(authentication):
                if entry is None:
                    wanted_credentials.append(None)
                    continue
                if not isinstance(entry, dict):
                    raise ValueError("authentication entries must be objects or null")
                username = entry.get("username")
                if "password" in entry:
                    wanted_credentials.append(
                        _upstream_credential(username, entry["password"])
                    )
                    continue
                saved_credential = next(
                    (
                        credential
                        for saved_url, credential in zip(
                            self.upstream_hops,
                            self.upstream_credentials,
                            strict=True,
                        )
                        if saved_url == wanted[index]
                        and credential is not None
                        and credential.username == username
                    ),
                    None,
                )
                if saved_credential is None:
                    raise ValueError(
                        "password is required for new upstream proxy credentials"
                    )
                wanted_credentials.append(saved_credential)

        if wanted == self.upstream_hops and wanted_credentials == self.upstream_credentials:
            return self.upstream_state()

        previous_hops = self.upstream_hops
        previous_credentials = self.upstream_credentials
        was_running = self.running
        if was_running:
            await self.stop()
        self.upstream_hops = wanted
        self.upstream_credentials = wanted_credentials
        try:
            if was_running:
                await self.start()
        except Exception:
            self.upstream_hops = previous_hops
            self.upstream_credentials = previous_credentials
            if was_running:
                with contextlib.suppress(Exception):
                    await self.start()
            raise

        delete = [self.UPSTREAM_SETTING]
        values: dict[str, str] = {}
        if not wanted:
            delete.extend((self.UPSTREAM_HOPS_SETTING, self.UPSTREAM_AUTH_SETTING))
        else:
            values[self.UPSTREAM_HOPS_SETTING] = json.dumps(wanted, separators=(",", ":"))
            if any(wanted_credentials):
                values[self.UPSTREAM_AUTH_SETTING] = json.dumps(
                    {
                        "version": 1,
                        "entries": [
                            None
                            if credential is None
                            else {
                                "url": wanted[index],
                                "username": credential.username,
                                "password": credential.password,
                            }
                            for index, credential in enumerate(wanted_credentials)
                        ],
                    },
                    separators=(",", ":"),
                )
            else:
                delete.append(self.UPSTREAM_AUTH_SETTING)
        self.store.batch_settings(values, delete)
        state = self.upstream_state()
        self.broker.publish("engine.upstream_changed", state)
        return state

    async def set_listener(self, host: str, port: int) -> dict[str, Any]:
        """Move the primary listener, preserving the original API."""
        await self.update_listener(self.primary_listener_id, host=host, port=port)
        return self.listener_state()

    async def _replace_listeners(
        self,
        wanted: list[ProxyListenerConfig],
        primary_id: str,
    ) -> dict[str, Any]:
        """Apply and persist a complete listener set, rolling back on failure."""
        self._validate_listener_set(wanted, primary_id)
        previous = self.listeners
        previous_primary = self.primary_listener_id
        was_running = self.running
        if was_running:
            await self.stop()
        self.listeners = wanted
        self.primary_listener_id = primary_id
        self._sync_primary_settings()
        try:
            await self.start()
            failed = [state for state in self._listener_states() if not state["running"]]
            if failed:
                first = failed[0]
                detail = first["error"] or "listener did not start"
                raise ProxyStartError(
                    f"proxy port {first['host']}:{first['port']} is unavailable: {detail}"
                )
        except Exception:
            if self.running:
                await self.stop()
            self.listeners = previous
            self.primary_listener_id = previous_primary
            self._sync_primary_settings()
            if was_running:
                with contextlib.suppress(Exception):
                    await self.start()
            raise

        self._persist_listeners()
        state = self.listeners_state()
        self.broker.publish("engine.listener_changed", state)
        return state

    async def add_listener(self, host: str, port: int) -> dict[str, Any]:
        async with self._listener_lock:
            listener = ProxyListenerConfig(uuid4().hex, host.strip(), port)
            return await self._replace_listeners(
                [*self.listeners, listener], self.primary_listener_id
            )

    async def update_listener(
        self,
        listener_id: str,
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> dict[str, Any]:
        async with self._listener_lock:
            found = False
            wanted: list[ProxyListenerConfig] = []
            for listener in self.listeners:
                if listener.id != listener_id:
                    wanted.append(listener)
                    continue
                found = True
                wanted.append(ProxyListenerConfig(
                    listener.id,
                    listener.host if host is None else host.strip(),
                    listener.port if port is None else port,
                ))
            if not found:
                raise KeyError(listener_id)
            if wanted == self.listeners:
                return self.listeners_state()
            return await self._replace_listeners(wanted, self.primary_listener_id)

    async def delete_listener(self, listener_id: str) -> dict[str, Any]:
        async with self._listener_lock:
            if not any(listener.id == listener_id for listener in self.listeners):
                raise KeyError(listener_id)
            wanted = [listener for listener in self.listeners if listener.id != listener_id]
            primary_id = self.primary_listener_id
            if listener_id == primary_id and wanted:
                primary_id = wanted[0].id
            return await self._replace_listeners(wanted, primary_id)

    async def set_primary_listener(self, listener_id: str) -> dict[str, Any]:
        async with self._listener_lock:
            if not any(listener.id == listener_id for listener in self.listeners):
                raise KeyError(listener_id)
            if self.running:
                target = next(
                    state
                    for state in self._listener_states()
                    if state["id"] == listener_id
                )
                if not target["running"]:
                    raise ProxyStartError("a stopped listener cannot be primary")
            self.primary_listener_id = listener_id
            self._sync_primary_settings()
            self._persist_listeners()
            state = self.listeners_state()
            self.broker.publish("engine.listener_changed", state)
            return state

    CAPTURE_SETTING = "local_capture_spec"
    TLS_PROFILE_SETTING = "tls_profile"
    TLS_CIPHERS_SETTING = "tls_ciphers"

    def http_protocol_state(self) -> dict[str, str]:
        return {"mode": project_mode(self.store)}

    async def set_http_protocol(self, mode: str) -> dict[str, str]:
        async with self.project_lock:
            validate_mode(mode)
            previous = self.store.get_setting(HTTP_MODE_SETTING) or ""
            if mode != project_mode(self.store):
                await self._restart_with_setting(HTTP_MODE_SETTING, mode, previous)
            state = self.http_protocol_state()
            self.broker.publish("engine.http_protocol_changed", state)
            return state

    def tls_state(self) -> dict[str, Any]:
        """The upstream TLS profile in use, and what is available."""
        profile = self.store.get_setting(self.TLS_PROFILE_SETTING) or DEFAULT_PROFILE
        custom = self.store.get_setting(self.TLS_CIPHERS_SETTING) or None
        applied = options_for(profile, custom)
        return {
            "profile": profile,
            "custom_ciphers": custom,
            "ciphers": applied["ciphers_server"],
            "selected_ciphers": list(resolve_ciphers(applied["ciphers_server"])),
            "supported_ciphers": [dict(cipher) for cipher in supported_ciphers()],
            "tls13_ciphers": (
                []
                if applied["tls_version_server_max"] == "TLS1_2"
                else list(tls13_ciphers())
            ),
            "available": [
                {"id": key, "label": value["label"]}
                for key, value in TLS_PROFILES.items()
            ],
        }

    async def set_tls_profile(
        self, profile: str, custom_ciphers: str | None = None
    ) -> dict[str, Any]:
        """Change the TLS profile used for connections to the server.

        mitmproxy terminates TLS, so without this every request carries
        mitmproxy's own handshake and is trivially fingerprinted.
        """
        if profile not in TLS_PROFILES:
            raise ValueError(f"unknown TLS profile: {profile!r}")
        custom = (custom_ciphers or "").strip() or None
        if custom is not None:
            validate_ciphers(custom)

        self.store.set_setting(self.TLS_PROFILE_SETTING, profile)
        if custom is None:
            self.store.delete_setting(self.TLS_CIPHERS_SETTING)
        else:
            self.store.set_setting(self.TLS_CIPHERS_SETTING, custom)

        if self.master is not None:
            self.master.options.update(**options_for(profile, custom))

        state = self.tls_state()
        logger.info("upstream TLS profile set to %s", profile)
        self.broker.publish("engine.tls_changed", state)
        return state

    def tls_trust_state(self) -> dict[str, Any]:
        _, certificates = parse_ca_bundle(self.store.get_setting(TRUSTED_CA_SETTING) or "")
        system_trust = (
            "macos" if sys.platform == "darwin"
            else "windows" if sys.platform == "win32"
            else "linux" if sys.platform.startswith("linux")
            else "certifi"
        )
        return {
            "certificates": certificates,
            "system_trust": system_trust,
        }

    async def set_tls_trust(self, pem: str) -> dict[str, Any]:
        normalized, _ = parse_ca_bundle(pem, check_dates=True)
        previous = self.store.get_setting(TRUSTED_CA_SETTING) or ""
        if normalized == previous:
            return self.tls_trust_state()
        # Prepare the file before changing any setting or active connection.
        upstream_ca_file(self.settings.data_dir, normalized)
        await self._restart_with_setting(TRUSTED_CA_SETTING, normalized, previous)
        state = self.tls_trust_state()
        self.broker.publish("engine.tls_trust_changed", state)
        return state

    def tls_exceptions(self) -> list[str]:
        """Hosts whose upstream certificate is deliberately not verified."""
        return parse_tls_exceptions(self.store.get_setting(TLS_EXCEPTIONS_SETTING))

    def tls_insecure(self) -> bool:
        """Whether this project deliberately skips all upstream TLS checks."""
        return self.store.get_setting(TLS_INSECURE_SETTING) == "1"

    async def set_tls_insecure(self, enabled: bool) -> dict[str, bool]:
        previous = self.tls_insecure()
        if enabled == previous:
            return {"enabled": enabled}
        await self._restart_with_setting(
            TLS_INSECURE_SETTING,
            "1" if enabled else "",
            "1" if previous else "",
        )
        logger.warning(
            "upstream certificate verification for all hosts: %s",
            "disabled" if enabled else "enabled",
        )
        state = {"enabled": enabled}
        self.broker.publish("engine.tls_insecure_changed", state)
        return state

    async def set_tls_exceptions(self, hosts: list[str]) -> dict[str, Any]:
        normalized = normalize_tls_exceptions(hosts)
        previous = self.tls_exceptions()
        if normalized == previous:
            return {"hosts": normalized}
        # A restart also closes pooled upstream connections, so a removed
        # exception cannot live on in a connection that skipped verification.
        await self._restart_with_setting(
            TLS_EXCEPTIONS_SETTING,
            dump_tls_exceptions(normalized) if normalized else "",
            dump_tls_exceptions(previous) if previous else "",
        )
        logger.warning(
            "upstream certificate verification exceptions: %s",
            ", ".join(normalized) or "none",
        )
        state = {"hosts": normalized}
        self.broker.publish("engine.tls_exceptions_changed", state)
        return state

    async def _restart_with_setting(self, key: str, value: str, previous: str) -> None:
        """Save a setting the proxy reads at start, restarting around it.

        Restores the previous value if the proxy cannot start with the new one.
        """
        was_running = self.running
        # Refuse new sends while old connections are being drained.
        self.replay.options = None
        await self.fuzzer.stop_all()
        await self.replay.cancel_active("proxy connection settings change")
        if was_running:
            await self.stop()

        def save(setting: str) -> None:
            if setting:
                self.store.set_setting(key, setting)
            else:
                self.store.delete_setting(key)

        try:
            save(value)
            if was_running:
                await self.start()
        except Exception:
            save(previous)
            if was_running:
                with contextlib.suppress(Exception):
                    await self.start()
            raise

    def local_capture_spec(self) -> str | None:
        """The saved local-capture target.

        ``None`` means off. An empty string means on with no filter, i.e.
        every application, which is distinct from off.
        """
        return self.store.get_setting(self.CAPTURE_SETTING)

    async def set_local_capture(self, spec: str | None) -> dict[str, object]:
        """Turn OS-level capture on or off without a restart.

        ``spec`` is a mitmproxy intercept spec: ``None`` for off, ``""`` for
        every process, ``"curl"`` for one process, ``"!Slack"`` to exclude
        one, and so on.
        Returns the resulting readiness state.
        """
        if spec is not None:
            spec = spec.strip()
            if spec:
                # Reject a bad spec here rather than letting it take the
                # proxy down when mitmproxy reconfigures.
                LocalRedirector.describe_spec(spec)

            readiness = local_capture_state(refresh=True)
            if not readiness["supported"]:
                detail = readiness["detail"] or "not supported on this machine"
                raise ValueError(f"system capture is unavailable: {detail}")

        previous = {
            str(mode["spec"])
            for mode in self.mode_status()
            if str(mode["spec"]).startswith("local")
        }

        if spec is None:
            self.store.delete_setting(self.CAPTURE_SETTING)
        else:
            self.store.set_setting(self.CAPTURE_SETTING, spec)

        wanted = [] if spec is None else [f"local:{spec}" if spec else "local"]
        if self.master is not None:
            # "local" with no spec captures everything; "local:x" filters.
            self.master.options.update(mode=self._modes(wanted))

        # The user may have just approved the extension in response to
        # switching this on, so do not answer from a stale cache.
        state = local_capture_state(refresh=True)
        # Nothing to wait for when the proxy is not running: the modes can
        # never appear, so the poll would burn its whole timeout and report
        # a restart is needed, which is true but already obvious.
        applied = (
            await self._local_mode_applied(wanted)
            if self.master is not None
            else True
        )
        if (
            self.master is not None
            and applied
            and wanted
            and previous != set(wanted)
            and state["approved"]
        ):
            # LocalRedirector.set_intercept() returns before the system helper
            # has necessarily installed the new filter. Do not tell the UI it
            # is ready while the first request can still bypass capture.
            await asyncio.sleep(LOCAL_CAPTURE_SETTLE_SECONDS)
        logger.info(
            "local capture set to %r (approved=%s, applied=%s)",
            spec,
            state["approved"],
            applied,
        )
        result = {"spec": spec, "restart_required": not applied, **state}
        self.broker.publish("engine.local_capture_changed", result)
        return result

    async def _local_mode_applied(
        self, wanted: list[str], timeout: float = 3.0
    ) -> bool:
        """Did mitmproxy actually adopt the new local mode?

        The OS redirector is a process-wide singleton that mitmproxy will
        not respawn, so switching between specs (or switching off) does not
        always take effect on a running engine. That is not an error, but
        the caller has to be told a restart is needed.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        expected = set(wanted)
        while asyncio.get_running_loop().time() < deadline:
            current = {
                str(m["spec"])
                for m in self.mode_status()
                if str(m["spec"]).startswith("local")
            }
            if current == expected:
                return True
            await asyncio.sleep(0.2)
        return False

    def mode_status(self) -> list[dict[str, object]]:
        """Per-mode state, so a mode that did not come up is visible.

        mitmproxy keeps running when one of several modes fails, and we
        remove its ``errorcheck`` addon (it calls ``sys.exit``), so without
        this a failed mode is indistinguishable from a working one.
        """
        if self.master is None:
            return []
        server = self.master.addons.get("proxyserver")
        if server is None:
            return []
        out: list[dict[str, object]] = []
        for spec, instance in server.servers._instances.items():
            error = getattr(instance, "last_exception", None)
            # Listening modes bind an address; local capture does not, so an
            # empty tuple only means failure for the former.
            addrs = tuple(getattr(instance, "listen_addrs", ()) or ())
            out.append(
                {
                    "spec": getattr(spec, "full_spec", str(spec)),
                    "running": bool(instance.is_running),
                    "listening": bool(addrs),
                    "error": str(error) if error else None,
                }
            )
        return out

    def _report_mode_failures(self) -> None:
        for mode in self.mode_status():
            if mode["running"]:
                continue
            logger.error("mode %s did not start: %s", mode["spec"], mode["error"])
            self.broker.publish("engine.mode_failed", mode)
        self._warn_if_local_capture_blocked()

    def _warn_if_local_capture_blocked(self) -> None:
        """Local capture reports itself as running while it waits for the
        user to approve the OS extension, so warn explicitly."""
        if not any(
            str(mode["spec"]).startswith("local") for mode in self.mode_status()
        ):
            return
        state = local_capture_state()
        if state["approved"]:
            return
        logger.warning(
            "local capture is not active yet (%s); traffic will not be "
            "intercepted until the system extension is approved",
            state["detail"],
        )
        self.broker.publish("engine.local_capture_blocked", state)

    async def _await_bind(self) -> None:
        """Wait for every configured listener to either bind or fail.

        A project may reopen while one of several ports is occupied. In that
        case healthy listeners remain usable and the failed row carries the
        bind error. If none can bind, startup still fails as it did when only
        one listener existed.
        """
        deadline = asyncio.get_running_loop().time() + BIND_TIMEOUT_SECONDS
        expected = {self._listener_mode(listener) for listener in self.listeners}
        while asyncio.get_running_loop().time() < deadline:
            if self._task is not None and self._task.done():
                exc = self._task.exception()
                self._task = None
                self.master = None
                raise ProxyStartError(
                    f"proxy failed to start: {exc or 'startup aborted'}"
                )
            modes = {
                str(mode["spec"]): mode
                for mode in self.mode_status()
                if str(mode["spec"]) in expected
            }
            if expected.issubset(modes) and self._addons_ready():
                settled = all(
                    bool(mode["listening"]) or bool(mode["error"])
                    for mode in modes.values()
                )
                if settled:
                    listening = [mode for mode in modes.values() if mode["listening"]]
                    if listening:
                        return
                    errors = [str(mode["error"]) for mode in modes.values() if mode["error"]]
                    detail = errors[0] if errors else "no listener could bind"
                    primary = self._primary_listener()
                    raise ProxyStartError(
                        f"proxy failed to bind {primary.host}:{primary.port}: {detail}"
                    )
            await asyncio.sleep(0.05)
        states = self._listener_states()
        listening = [state for state in states if state["running"]]
        if listening and self._addons_ready():
            return
        primary = self._primary_listener()
        raise ProxyStartError(
            f"proxy did not start listening on {primary.host}:"
            f"{primary.port} within {BIND_TIMEOUT_SECONDS}s"
        )

    def _addons_ready(self) -> bool:
        """Has mitmproxy run the addons' ``running`` hook yet?

        Accepting a connection is not the same as being ready: the hook
        that hands Replay its options runs separately, and with an extra
        mode configured it can land after the port is already open. Callers
        that returned at that moment got a Replay which reported the
        engine as not running, permanently, until the next restart.
        """
        return self.replay.options is not None

    async def stop(self) -> None:
        self.replay.options = None
        if self.scope_egress.active:
            self.intercept.drop_all()
            self.websockets.drop_all()
        else:
            self.intercept.resume_all()
            self.websockets.resume_all()
        await self.plugins.stop_runtime()
        if self.master is not None:
            await self._stop_listeners()
            self.master.shutdown()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception:  # pragma: no cover - defensive
                logger.exception("proxy shutdown error")
        await self.capture.done()
        await self.scanner.done()
        self.plugins.master_stopped()
        self._task = None
        self.master = None
        if self._upstream_bridge is not None:
            await self._upstream_bridge.stop()
            self._upstream_bridge = None
        self.websockets.master = None
        self.broker.publish("engine.stopped", {})

    def _egress_pin_revoked(self) -> None:
        """The pinned public IP is no longer confirmed: close user egress."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.close_for_egress_pin(), name="lanius-egress-pin-close")
        self._pin_closing.add(task)
        task.add_done_callback(self._pin_closing.discard)

    async def close_for_egress_pin(self) -> None:
        """Drop held, standalone and live connections without a restart.

        New connections are already refused by the guard; this ends the ones
        that were opened while the pinned address was still confirmed.
        """
        if self.egress_pin.allowed:
            return
        await self.fuzzer.stop_all()
        await self.replay.cancel_active("the public IP pin")
        self.intercept.drop_all()
        self.websockets.drop_all()
        await self._close_live_connections("public IP pin is not confirmed")

    async def change_scope_rules[T](self, change: Callable[[], T]) -> T:
        async def apply() -> T:
            result = await asyncio.to_thread(change)
            self.broker.publish("scope.changed", self.scope.scope.as_dict())
            if self.lockdown.scope_egress_effective:
                await self.restart_for_scope_egress()
            return result

        async with self.project_lock:
            # A disconnected caller must not leave live sockets on a revoked rule.
            task = asyncio.create_task(apply())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def restart_for_scope_egress(self) -> None:
        """Close all user egress and rebuild mitmproxy with current policy."""
        await self.fuzzer.stop_all()
        await self.replay.cancel_active()
        if not self.running:
            return
        await self.stop()
        await self.start()

    async def prepare_stop(self) -> None:
        """Get ready for a hard stop: end all traffic, then save captures.

        Run before the process is killed. The store keeps every committed
        write through a kill (SQLite WAL), so once nothing new can arrive
        and the capture buffers are saved, nothing captured is lost.

        This is a one-way step towards exit: the proxy stays closed, and
        neither a restart nor a new Replay or Fuzzer send can open it again.
        """
        # Refuse new sends at once, before waiting for the lock: Fuzzer
        # requests also go through Replay, which needs these options.
        self.stopping = True
        self.replay.options = None
        # A listener, protocol or scope change restarts the proxy under this
        # lock; holding it keeps one from reopening it between the steps.
        async with self.project_lock:
            await self.fuzzer.stop_all()
            await self.replay.cancel_active("Lanius shutting down")
            # Closes the listening sockets and the browser's live (keep-alive)
            # connections, so no capture can arrive after the save below.
            await self._stop_listeners()
            # The GOST upstream helper is a separate process that an exit would
            # leave behind (the watchdog exits without a process-group kill).
            if self._upstream_bridge is not None:
                await self._upstream_bridge.stop()
                self._upstream_bridge = None
            await self.capture.persist_pending()

    async def _stop_listeners(self) -> None:
        """Close the listening sockets before shutting the master down.

        ``Master.shutdown()`` only asks the run loop to exit; it does not
        close the servers, and mitmproxy's proxyserver addon has no ``done``
        hook, so the port stays bound after the task has finished. That
        leaks a listener on every restart and makes moving to a new port
        look like it worked while the old one is still accepting.
        """
        if self.master is None:
            return
        proxyserver = self.master.addons.get("proxyserver")
        if proxyserver is None:  # pragma: no cover - always present upstream
            return
        for server in list(getattr(proxyserver, "servers", []) or []):
            try:
                await server.stop()
            except Exception:  # pragma: no cover - already going away
                logger.debug("listener did not stop cleanly", exc_info=True)
        # Stopping listening sockets does not stop mitmproxy's live client
        # handlers. Close both ends before changing protocol/trust/scope policy,
        # otherwise a browser can keep using the old negotiated connection.
        await self._close_live_connections("proxy connection settings changed")

    async def _close_live_connections(self, reason: str) -> None:
        if self.master is None:
            return
        proxyserver = self.master.addons.get("proxyserver")
        if proxyserver is None:  # pragma: no cover - always present upstream
            return
        tasks: set[asyncio.Task[Any]] = set()
        for handler in list(getattr(proxyserver, "connections", {}).values()):
            for transport in list(handler.transports.values()):
                if transport.writer is not None:
                    transport.writer.close()
                if transport.handler is not None and not transport.handler.done():
                    tasks.add(transport.handler)
                    transport.handler.cancel(reason)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
