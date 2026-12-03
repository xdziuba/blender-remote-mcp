"""Download 3D models, HDRIs and textures into <root>/assets for the worker to import.

The worker has no network access, so downloads happen here. Only public https
URLs are fetched: every hop of a redirect chain is checked against private,
loopback and link-local addresses, and the size is capped.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

ALLOWED_EXTENSIONS = frozenset({
    ".glb", ".gltf", ".fbx", ".obj", ".stl", ".ply", ".usd", ".usda", ".usdc", ".usdz", ".abc", ".dae",
    ".hdr", ".exr", ".png", ".jpg", ".jpeg", ".webp",
})
MAX_REDIRECTS = 5
USER_AGENT = "blender-remote-mcp/1.0"


class AssetError(Exception):
    """The download was refused or failed; the message is safe to show to clients."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None  # surface 3xx as HTTPError so every hop is re-checked


def check_public_https(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise AssetError("only https:// URLs are allowed")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise AssetError(f"cannot resolve host '{parsed.hostname}'") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise AssetError("the URL points to a private, local or reserved address")


def safe_filename(name: str) -> str:
    stem, ext = os.path.splitext(unquote(name))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")[:80] or "asset"
    ext = ext.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise AssetError(f"file type '{ext or '(none)'}' is not allowed; use one of {sorted(ALLOWED_EXTENSIONS)}")
    return stem + ext


def download(url: str, dest_dir: Path, max_bytes: int, filename: str | None = None) -> Path:
    """Blocking download (run it in a thread). Returns the saved path inside dest_dir."""
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(MAX_REDIRECTS + 1):
        check_public_https(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            resp = opener.open(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urljoin(url, e.headers["Location"])
                continue
            raise AssetError(f"download failed: HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise AssetError(f"download failed: {getattr(e, 'reason', e)}") from None
        with resp:
            name = safe_filename(filename or os.path.basename(urlparse(url).path))
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise AssetError(f"file is larger than the {max_bytes // (1024 * 1024)} MB limit")
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = _unique(dest_dir / name)
            tmp = target.with_name(target.name + ".part")
            size = 0
            try:
                with open(tmp, "wb") as f:
                    while chunk := resp.read(1024 * 1024):
                        size += len(chunk)
                        if size > max_bytes:
                            raise AssetError(f"file is larger than the {max_bytes // (1024 * 1024)} MB limit")
                        f.write(chunk)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
            return target
    raise AssetError("too many redirects")


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise AssetError("too many assets with this name")


def list_assets(assets_dir: Path) -> list[dict]:
    if not assets_dir.is_dir():
        return []
    return [
        {"asset": p.name, "bytes": p.stat().st_size}
        for p in sorted(assets_dir.iterdir())
        if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS
    ]
