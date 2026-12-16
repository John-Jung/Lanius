"""Runtime configuration for the Lanius engine."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


def _split_env(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _default_data_dir() -> Path:
    return Path(os.environ.get("LANIUS_DATA_DIR", Path.home() / ".lanius"))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def ensure_private_dir(path: Path) -> None:
    """Create a storage directory and remove group/other access on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        path.chmod(stat.S_IRWXU)


@dataclass(slots=True)
class Settings:
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 8080
    api_host: str = "127.0.0.1"  # local-only binding (codex.md §10)
    api_port: int = 12954
    # Per-shell-session capability used by the desktop UI. Standalone engine
    # runs intentionally remain usable by local CLI clients when this is unset.
    api_token: str | None = None
    data_dir: Path = None  # type: ignore[assignment]
    db_path: Path = None  # type: ignore[assignment]
    confdir: Path = None  # type: ignore[assignment]
    log_level: str = "info"
    # Extra mitmproxy modes, e.g. "reverse:tcp://127.0.0.1:19100@19101" for
    # intercepting a non-HTTP service (codex.md §5, raw TCP).
    extra_modes: list[str] = None  # type: ignore[assignment]
    # Hosts forced through the raw TCP layer instead of HTTP parsing.
    tcp_hosts: list[str] = None  # type: ignore[assignment]
    plugins_dir: Path = None  # type: ignore[assignment]
    disable_plugins: bool = False
    plugin_dev_mode: bool = False
    plugin_trusted_keys: Path = None  # type: ignore[assignment]
    plugin_catalogue_sources: Path = None  # type: ignore[assignment]
    plugin_catalogue_cache: Path = None  # type: ignore[assignment]
    plugin_revocations: Path = None  # type: ignore[assignment]
    startup_proxy: tuple[str, int] | None = None
    disable_mcp: bool = False

    def __post_init__(self) -> None:
        if self.data_dir is None:
            self.data_dir = _default_data_dir()
        self.data_dir = Path(self.data_dir)
        if self.db_path is None:
            self.db_path = self.data_dir / "lanius.sqlite"
        self.db_path = Path(self.db_path)
        if self.confdir is None:
            self.confdir = Path(
                os.environ.get("LANIUS_MITM_CONFDIR", Path.home() / ".mitmproxy")
            )
        self.confdir = Path(self.confdir)
        if self.extra_modes is None:
            self.extra_modes = _split_env("LANIUS_EXTRA_MODES")
        if self.tcp_hosts is None:
            self.tcp_hosts = _split_env("LANIUS_TCP_HOSTS")
        if self.plugins_dir is None:
            self.plugins_dir = Path(
                os.environ.get("LANIUS_PLUGINS_DIR", self.data_dir / "plugins")
            )
        self.plugins_dir = Path(self.plugins_dir)
        if self.plugin_trusted_keys is None:
            self.plugin_trusted_keys = self.data_dir / "plugin-trusted-keys.json"
        self.plugin_trusted_keys = Path(self.plugin_trusted_keys)
        if self.plugin_catalogue_sources is None:
            self.plugin_catalogue_sources = self.data_dir / "plugin-catalogues.json"
        self.plugin_catalogue_sources = Path(self.plugin_catalogue_sources)
        if self.plugin_catalogue_cache is None:
            self.plugin_catalogue_cache = self.data_dir / "plugin-catalogue-cache"
        self.plugin_catalogue_cache = Path(self.plugin_catalogue_cache)
        if self.plugin_revocations is None:
            self.plugin_revocations = self.data_dir / "plugin-revocations.json"
        self.plugin_revocations = Path(self.plugin_revocations)

    @classmethod
    def from_env(cls) -> "Settings":
        startup_host = os.environ.get("LANIUS_STARTUP_PROXY_HOST")
        startup_port = os.environ.get("LANIUS_STARTUP_PROXY_PORT")
        return cls(
            proxy_host=os.environ.get("LANIUS_PROXY_HOST", "127.0.0.1"),
            proxy_port=int(os.environ.get("LANIUS_PROXY_PORT", "8080")),
            startup_proxy=(startup_host, int(startup_port)) if startup_host and startup_port else None,
            api_host=os.environ.get("LANIUS_API_HOST", "127.0.0.1"),
            api_port=int(os.environ.get("LANIUS_API_PORT", "12954")),
            api_token=os.environ.get("LANIUS_API_TOKEN", "").strip() or None,
            disable_mcp=_env_bool("LANIUS_DISABLE_MCP"),
            log_level=os.environ.get("LANIUS_LOG_LEVEL", "info"),
            disable_plugins=_env_bool("LANIUS_DISABLE_PLUGINS"),
            plugin_dev_mode=_env_bool("LANIUS_PLUGIN_DEV_MODE"),
        )

    def ensure_dirs(self) -> None:
        ensure_private_dir(self.data_dir)
        ensure_private_dir(self.plugins_dir)
