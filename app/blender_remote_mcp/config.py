"""Settings for the blender-remote MCP server, read from environment variables.

Secrets (client token hashes, the download signing key) come from the systemd
EnvironmentFile /etc/blender-mcp/server.env and are never logged.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_CLIENT_RE = re.compile(r"^([a-z0-9][a-z0-9_-]{0,31}):([0-9a-f]{64}):([a-z+]*)$")
CYCLES_DEVICES = frozenset({"CPU", "METAL", "CUDA", "OPTIX", "HIP", "ONEAPI"})
DARWIN_BLENDER = "/Applications/Blender.app/Contents/MacOS/Blender"


def default_blender_bin(platform: str = sys.platform) -> str:
    return DARWIN_BLENDER if platform == "darwin" else "/usr/bin/blender"


def read_env_file(path: str) -> dict[str, str]:
    """KEY=VALUE lines (comments, blank lines and an optional `export ` are skipped).

    launchd (macOS) cannot load an environment file the way systemd does, and plists are
    world-readable, so the server reads its secrets from the file named in BLENDER_MCP_ENV_FILE.
    """
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    return values


@dataclass(frozen=True)
class Client:
    name: str
    token_sha256: str
    scopes: frozenset[str]


@dataclass(frozen=True)
class Settings:
    root: Path
    worker_socket: Path
    app_dir: Path
    blender_bin: str
    cycles_device: str
    public_url: str
    allowed_hosts: tuple[str, ...]
    signing_key: bytes
    clients: tuple[Client, ...]
    host: str
    port: int
    download_ttl_s: int
    job_retention_days: int
    project_retention_days: int
    min_free_gb: float
    cleanup_interval_s: int
    max_pending_jobs: int
    max_render_seconds: int
    max_asset_bytes: int


def parse_clients(raw: str) -> tuple[Client, ...]:
    """Parse `name:sha256hex:scope+scope,name2:...` (scopes may be empty)."""
    clients = []
    for i, entry in enumerate(e.strip() for e in raw.split(",")):
        if not entry:
            continue
        m = _CLIENT_RE.match(entry)
        if not m:
            raise ValueError(f"BLENDER_MCP_CLIENTS entry #{i + 1} is not name:sha256hex:scopes")
        name, digest, scopes = m.groups()
        clients.append(Client(name, digest, frozenset(s for s in scopes.split("+") if s)))
    if not clients:
        raise ValueError("BLENDER_MCP_CLIENTS is empty, so no client could ever connect")
    names = [c.name for c in clients]
    if len(set(names)) != len(names):
        raise ValueError("BLENDER_MCP_CLIENTS has duplicate client names")
    return tuple(clients)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    if env.get("BLENDER_MCP_ENV_FILE"):
        env.update(read_env_file(env["BLENDER_MCP_ENV_FILE"]))

    def required(key: str) -> str:
        value = env.get(key, "").strip()
        if not value:
            raise ValueError(f"{key} is not set")
        return value

    key = bytes.fromhex(required("BLENDER_MCP_SIGNING_KEY"))
    if len(key) < 32:
        raise ValueError("BLENDER_MCP_SIGNING_KEY must be at least 32 bytes of hex")
    root = Path(env.get("BLENDER_MCP_ROOT", "/srv/blender-mcp"))
    cycles_device = env.get("BLENDER_MCP_CYCLES_DEVICE", "CPU").strip().upper() or "CPU"
    if cycles_device not in CYCLES_DEVICES:
        raise ValueError(f"BLENDER_MCP_CYCLES_DEVICE must be one of {sorted(CYCLES_DEVICES)}")
    return Settings(
        root=root,
        worker_socket=Path(env.get("BLENDER_MCP_WORKER_SOCKET", str(root / "run" / "worker.sock"))),
        app_dir=Path(env.get("BLENDER_MCP_APP_DIR", str(Path(__file__).resolve().parent.parent))),
        blender_bin=env.get("BLENDER_MCP_BLENDER_BIN") or default_blender_bin(),
        # Cycles render device; GPU types fall back to CPU inside Blender when none is found.
        cycles_device=cycles_device,
        public_url=required("BLENDER_MCP_PUBLIC_URL").rstrip("/"),
        allowed_hosts=tuple(h.strip() for h in env.get("BLENDER_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()),
        signing_key=key,
        clients=parse_clients(required("BLENDER_MCP_CLIENTS")),
        host=env.get("BLENDER_MCP_HOST", "127.0.0.1"),
        port=int(env.get("BLENDER_MCP_PORT", "8000")),
        download_ttl_s=int(env.get("BLENDER_MCP_DOWNLOAD_TTL_S", str(24 * 3600))),
        # Finished render results are deleted after this many days.
        job_retention_days=int(env.get("BLENDER_MCP_JOB_RETENTION_DAYS", "7")),
        # Projects not used (opened or changed) for this many days are deleted.
        project_retention_days=int(env.get("BLENDER_MCP_PROJECT_RETENTION_DAYS", "30")),
        # Below this much free disk, new renders and downloads are refused (the data shares
        # the root filesystem with the OS, Docker and CasaOS).
        min_free_gb=float(env.get("BLENDER_MCP_MIN_FREE_GB", "20")),
        cleanup_interval_s=int(env.get("BLENDER_MCP_CLEANUP_INTERVAL_S", "3600")),
        max_pending_jobs=int(env.get("BLENDER_MCP_MAX_PENDING_JOBS", "20")),
        max_render_seconds=int(env.get("BLENDER_MCP_MAX_RENDER_SECONDS", str(8 * 3600))),
        max_asset_bytes=int(env.get("BLENDER_MCP_MAX_ASSET_BYTES", str(300 * 1024 * 1024))),
    )
