"""Bounded local settings and owner-only token handling."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
_INSTANCE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
DEFAULT_MIN_FREE_DISK_BYTES = 5 * 1024 * 1024 * 1024


def free_disk_bytes(path: Path) -> int:
    """Free bytes on the filesystem that holds path (or its nearest existing parent)."""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    return int(shutil.disk_usage(target).free)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)



@dataclass(frozen=True)
class Settings:
    """All controller settings are local, bounded and loopback-only."""

    state_dir: Path
    token_file: Path
    database_url: str
    instance_name: str = "clawback"
    host: str = "127.0.0.1"
    port: int = 8765
    attempt_timeout_seconds: float = 120.0
    drill_timeout_seconds: float = 900.0
    cleanup_timeout_seconds: float = 30.0
    command_timeout_seconds: float = 25.0
    probe_timeout_seconds: float = 5.0
    reconstruction_timeout_seconds: float = 120.0
    stale_after_seconds: float = 15.0
    rate_limit_requests: int = 240
    rate_limit_window_seconds: float = 60.0
    artifact_ttl_days: int = 7
    postgres_image: str = "postgres:16-alpine"
    invoice_app_image: str = "clawback-invoice-app:local"
    web_dist_dir: Path | None = None
    project_root: Path = Path(__file__).resolve().parent.parent
    public_hostname: str | None = None
    live_access_code_file: Path | None = None
    live_daily_cap: int = 25
    live_per_ip_hourly: int = 3
    live_timeout_seconds: float = 900.0
    live_min_free_disk_bytes: int = DEFAULT_MIN_FREE_DISK_BYTES
    max_labelled_containers: int = 8
    openclaw_bin: Path | None = None
    openclaw_state_dir: Path | None = None
    live_log_dir: Path | None = None
    otel_traces_endpoint: str | None = None
    otel_headers_file: Path | None = None

    def __post_init__(self) -> None:
        if not _INSTANCE_NAME_RE.fullmatch(self.instance_name):
            raise ValueError("instance name must match ^[a-z][a-z0-9-]{0,30}$")
        if self.host not in LOOPBACK_HOSTS:
            raise ValueError("controller host must be a loopback address")
        if not 1 <= self.port <= 65535:
            raise ValueError("port out of range")
        if not 1 <= self.rate_limit_requests <= 100000:
            raise ValueError("rate limit out of range")
        if self.rate_limit_window_seconds <= 0:
            raise ValueError("rate limit window must be positive")
        if self.attempt_timeout_seconds <= 0 or self.drill_timeout_seconds <= 0:
            raise ValueError("timeouts must be positive")
        if self.probe_timeout_seconds <= 0 or self.reconstruction_timeout_seconds <= 0:
            raise ValueError("probe and reconstruction timeouts must be positive")
        if self.artifact_ttl_days < 1:
            raise ValueError("artifact ttl must be at least one day")
        if self.public_hostname is not None:
            normalized = self.public_hostname.strip().lower()
            if not normalized or len(normalized) > 253 or not _HOSTNAME_RE.match(normalized):
                raise ValueError("public hostname must be a plain DNS hostname without scheme, port or path")
            object.__setattr__(self, "public_hostname", normalized)
        if not 1 <= self.live_daily_cap <= 10000:
            raise ValueError("live daily cap out of range")
        if not 1 <= self.live_per_ip_hourly <= 1000:
            raise ValueError("live per-IP hourly limit out of range")
        if self.live_timeout_seconds <= 0:
            raise ValueError("live timeout must be positive")
        if self.live_min_free_disk_bytes < 0 or self.max_labelled_containers < 0:
            raise ValueError("environment guards must be non-negative")

    @property
    def project_label(self) -> str:
        return f"clawback.project={self.instance_name}"

    @property
    def fixtures_dir(self) -> Path:
        return self.state_dir / "fixtures"

    @property
    def manifests_dir(self) -> Path:
        return self.state_dir / "manifests"

    @property
    def artifacts_dir(self) -> Path:
        return self.state_dir / "artifacts"

    @property
    def challenges_dir(self) -> Path:
        return self.state_dir / "challenges"

    @property
    def resolved_openclaw_bin(self) -> Path:
        if self.openclaw_bin is not None:
            return self.openclaw_bin
        return self.project_root / ".tools" / "openclaw" / "node_modules" / ".bin" / "openclaw"

    @property
    def resolved_openclaw_state_dir(self) -> Path:
        return self.openclaw_state_dir or (self.state_dir / "openclaw-state")

    @property
    def resolved_live_log_dir(self) -> Path:
        return self.live_log_dir or (self.state_dir / "live-logs")

    @property
    def allowed_hostnames(self) -> frozenset[str]:
        names = {self.host, "127.0.0.1", "localhost"}
        if self.public_hostname:
            names.add(self.public_hostname)
        return frozenset(names)

    @property
    def allowed_origins(self) -> frozenset[str]:
        origins = {f"http://{name}:{self.port}" for name in ("127.0.0.1", "localhost")}
        if self.public_hostname:
            origins.add(f"https://{self.public_hostname}")
        return frozenset(origins)

    @property
    def resolved_web_dist(self) -> Path:
        return self.web_dist_dir or self.project_root / "web" / "dist"

    @classmethod
    def from_env(cls) -> Settings:
        state_dir = Path(os.environ.get("CLAWBACK_STATE_DIR", str(Path.home() / ".local/state/clawback"))).expanduser()
        token_file = Path(
            os.environ.get("CLAWBACK_TOKEN_FILE", str(Path.home() / ".config/clawback/agent-token"))
        ).expanduser()
        live_access_code_file = Path(
            os.environ.get(
                "CLAWBACK_LIVE_ACCESS_CODE_FILE",
                str(Path.home() / ".config/clawback/live-access-code"),
            )
        ).expanduser()
        database_url = os.environ.get(
            "CLAWBACK_DATABASE_URL",
            "postgresql://clawback:clawback_local_dev@127.0.0.1:55432/clawback",
        )
        project_root = Path(
            os.environ.get("CLAWBACK_PROJECT_ROOT", str(Path(__file__).resolve().parent.parent))
        ).resolve()
        public_hostname = os.environ.get("CLAWBACK_PUBLIC_HOSTNAME", "").strip() or None
        openclaw_bin_raw = os.environ.get("CLAWBACK_OPENCLAW_BIN", "").strip()
        openclaw_bin = (
            Path(openclaw_bin_raw).expanduser()
            if openclaw_bin_raw
            else project_root / ".tools" / "openclaw" / "node_modules" / ".bin" / "openclaw"
        )
        openclaw_state_raw = os.environ.get("CLAWBACK_OPENCLAW_STATE_DIR", "").strip()
        openclaw_state_dir = (
            Path(openclaw_state_raw).expanduser() if openclaw_state_raw else state_dir / "openclaw-state"
        )
        live_log_raw = os.environ.get("CLAWBACK_LIVE_LOG_DIR", "").strip()
        live_log_dir = Path(live_log_raw).expanduser() if live_log_raw else state_dir / "live-logs"
        otel_headers_raw = os.environ.get("CLAWBACK_OTEL_HEADERS_FILE", "").strip()
        otel_headers_file = Path(otel_headers_raw).expanduser() if otel_headers_raw else None
        return cls(
            state_dir=state_dir,
            token_file=token_file,
            database_url=database_url,
            instance_name=os.environ.get("CLAWBACK_INSTANCE", "").strip() or "clawback",
            host=os.environ.get("CLAWBACK_HOST", "127.0.0.1"),
            port=_env_int("CLAWBACK_PORT", 8765),
            attempt_timeout_seconds=_env_float("CLAWBACK_ATTEMPT_TIMEOUT_SECONDS", 120.0),
            drill_timeout_seconds=_env_float("CLAWBACK_DRILL_TIMEOUT_SECONDS", 900.0),
            cleanup_timeout_seconds=_env_float("CLAWBACK_CLEANUP_TIMEOUT_SECONDS", 30.0),
            command_timeout_seconds=_env_float("CLAWBACK_COMMAND_TIMEOUT_SECONDS", 25.0),
            probe_timeout_seconds=_env_float("CLAWBACK_PROBE_TIMEOUT_SECONDS", 5.0),
            reconstruction_timeout_seconds=_env_float("CLAWBACK_RECONSTRUCTION_TIMEOUT_SECONDS", 120.0),
            stale_after_seconds=_env_float("CLAWBACK_STALE_AFTER_SECONDS", 15.0),
            rate_limit_requests=_env_int("CLAWBACK_RATE_LIMIT_REQUESTS", 240),
            rate_limit_window_seconds=_env_float("CLAWBACK_RATE_LIMIT_WINDOW_SECONDS", 60.0),
            artifact_ttl_days=_env_int("CLAWBACK_ARTIFACT_TTL_DAYS", 7),
            postgres_image=os.environ.get("CLAWBACK_POSTGRES_IMAGE", "postgres:16-alpine"),
            invoice_app_image=os.environ.get("CLAWBACK_INVOICE_APP_IMAGE", "clawback-invoice-app:local"),
            project_root=project_root,
            public_hostname=public_hostname,
            live_access_code_file=live_access_code_file,
            live_daily_cap=_env_int("CLAWBACK_LIVE_DAILY_CAP", 25),
            live_per_ip_hourly=_env_int("CLAWBACK_LIVE_PER_IP_HOURLY", 3),
            live_timeout_seconds=_env_float("CLAWBACK_LIVE_TIMEOUT_SECONDS", 900.0),
            live_min_free_disk_bytes=_env_int("CLAWBACK_LIVE_MIN_FREE_DISK_BYTES", DEFAULT_MIN_FREE_DISK_BYTES),
            max_labelled_containers=_env_int("CLAWBACK_MAX_LABELLED_CONTAINERS", 8),
            openclaw_bin=openclaw_bin,
            openclaw_state_dir=openclaw_state_dir,
            live_log_dir=live_log_dir,
            otel_traces_endpoint=os.environ.get("CLAWBACK_OTEL_TRACES_ENDPOINT", "").strip() or None,
            otel_headers_file=otel_headers_file,
        )


def ensure_state_dirs(settings: Settings) -> None:
    """Create private state directories with owner-only permissions."""
    for path in (
        settings.state_dir,
        settings.fixtures_dir,
        settings.manifests_dir,
        settings.artifacts_dir,
        settings.challenges_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)


def ensure_token_file(path: Path) -> str:
    """Create or load the private agent token, keeping owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if not path.exists():
        token = secrets.token_urlsafe(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, (token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    os.chmod(path, 0o600)
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 24:
        raise RuntimeError("agent token file is too short; regenerate it")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise RuntimeError("agent token file must be owner-only")
    return token


def load_token_if_present(path: Path) -> str | None:
    if not path.exists():
        return None
    return ensure_token_file(path)
