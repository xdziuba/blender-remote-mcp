"""Unit tests for the parts that guard access: client parsing, bearer auth, link signing, asset URLs.

Run on the server:  cd /opt/blender-mcp/app && ../venv/bin/python -m unittest discover -s ../tests -v
"""

import asyncio
import hashlib
import json
import os
import time
import unittest
from pathlib import Path

from blender_remote_mcp import assets, signing
from blender_remote_mcp.auth import BearerAuthMiddleware, current_client, find_client
from blender_remote_mcp.config import default_blender_bin, load_settings, parse_clients
from blender_remote_mcp.jobs import JobManager, low_disk_message
from blender_remote_mcp.maintenance import purge_stale_previews

TOKEN_A = "a" * 43
TOKEN_B = "b" * 43
HASH_A = hashlib.sha256(TOKEN_A.encode()).hexdigest()
HASH_B = hashlib.sha256(TOKEN_B.encode()).hexdigest()


class ParseClientsTest(unittest.TestCase):
    def test_parses_names_hashes_and_scopes(self):
        clients = parse_clients(f"claude-code:{HASH_A}:exec,webimpact:{HASH_B}:")
        self.assertEqual([c.name for c in clients], ["claude-code", "webimpact"])
        self.assertEqual(clients[0].scopes, frozenset({"exec"}))
        self.assertEqual(clients[1].scopes, frozenset())

    def test_rejects_plaintext_token_and_duplicates_and_empty(self):
        with self.assertRaises(ValueError):
            parse_clients(f"claude-code:{TOKEN_A}:exec")
        with self.assertRaises(ValueError):
            parse_clients(f"x:{HASH_A}:,x:{HASH_B}:")
        with self.assertRaises(ValueError):
            parse_clients(" , ")

    def test_load_settings_requires_strong_signing_key(self):
        env = {"BLENDER_MCP_PUBLIC_URL": "https://x.test", "BLENDER_MCP_CLIENTS": f"a:{HASH_A}:",
               "BLENDER_MCP_SIGNING_KEY": "ab" * 8}
        with self.assertRaises(ValueError):
            load_settings(env)
        env["BLENDER_MCP_SIGNING_KEY"] = "ab" * 32
        self.assertEqual(load_settings(env).public_url, "https://x.test")


class FindClientTest(unittest.TestCase):
    clients = parse_clients(f"claude-code:{HASH_A}:exec,webimpact:{HASH_B}:")

    def test_matches_bearer_token(self):
        self.assertEqual(find_client(f"Bearer {TOKEN_A}", self.clients).name, "claude-code")
        self.assertEqual(find_client(f"bearer {TOKEN_B}", self.clients).name, "webimpact")

    def test_rejects_wrong_missing_or_other_scheme(self):
        for header in (None, "", "Bearer ", f"Basic {TOKEN_A}", f"Bearer {TOKEN_A}x", TOKEN_A):
            self.assertIsNone(find_client(header, self.clients), header)


class MiddlewareTest(unittest.TestCase):
    clients = parse_clients(f"claude-code:{HASH_A}:exec")

    def run_request(self, path, headers=()):
        seen = {}

        async def app(scope, receive, send):
            seen["client"] = current_client.get()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
        asyncio.run(BearerAuthMiddleware(app, self.clients)(scope, receive, send))
        return sent[0]["status"], seen.get("client")

    def test_mcp_requires_token(self):
        self.assertEqual(self.run_request("/mcp")[0], 401)
        self.assertEqual(self.run_request("/mcp", [(b"authorization", b"Bearer nope")])[0], 401)

    def test_valid_token_passes_and_sets_client(self):
        status, client = self.run_request("/mcp", [(b"authorization", f"Bearer {TOKEN_A}".encode())])
        self.assertEqual(status, 200)
        self.assertEqual(client.name, "claude-code")

    def test_public_paths_skip_token(self):
        self.assertEqual(self.run_request("/healthz")[0], 200)
        self.assertEqual(self.run_request("/files/abc/output.mp4")[0], 200)
        self.assertEqual(self.run_request("/filesystem")[0], 401)


class SigningTest(unittest.TestCase):
    key = bytes(range(32))

    def test_roundtrip_expiry_and_tamper(self):
        url, exp = signing.signed_url("https://x.test", self.key, "0123456789abcdef", "output.mp4", 60, now=1000)
        sig = url.split("sig=")[1]
        self.assertTrue(signing.verify(self.key, "0123456789abcdef", "output.mp4", str(exp), sig, now=1000))
        self.assertFalse(signing.verify(self.key, "0123456789abcdef", "output.mp4", str(exp), sig, now=1061))
        self.assertFalse(signing.verify(self.key, "0123456789abcdef", "output.png", str(exp), sig, now=1000))
        self.assertFalse(signing.verify(self.key, "0123456789abcdef", "output.mp4", str(exp + 1), sig, now=1000))
        self.assertFalse(signing.verify(self.key, "0123456789abcdef", "output.mp4", "x", sig, now=1000))


class AssetUrlTest(unittest.TestCase):
    def test_rejects_non_https_and_private_hosts(self):
        for url in ("http://example.com/a.glb", "file:///etc/passwd", "https://127.0.0.1/a.glb",
                    "https://localhost/a.glb", "https://10.1.2.3/a.glb", "https://192.168.1.15/a.glb",
                    "https://[::1]/a.glb", "https://169.254.169.254/latest"):
            with self.assertRaises(assets.AssetError, msg=url):
                assets.check_public_https(url)

    def test_safe_filename(self):
        self.assertEqual(assets.safe_filename("My Chair (v2).GLB"), "My_Chair_v2.glb")
        self.assertEqual(assets.safe_filename("..%2F..%2Fetc.glb"), "etc.glb")
        with self.assertRaises(assets.AssetError):
            assets.safe_filename("evil.py")


class PlatformConfigTest(unittest.TestCase):
    base = {"BLENDER_MCP_PUBLIC_URL": "https://x.test", "BLENDER_MCP_CLIENTS": f"a:{HASH_A}:",
            "BLENDER_MCP_SIGNING_KEY": "ab" * 32}

    def test_env_file_overrides_environment_and_parses_quotes(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write('# comment\nexport BLENDER_MCP_PUBLIC_URL="https://from-file.test"\n\n'
                    "BLENDER_MCP_CYCLES_DEVICE=metal\nBLENDER_MCP_ALLOWED_HOSTS=a.ts.net,b.ngrok-free.dev\n")
        try:
            s = load_settings({**self.base, "BLENDER_MCP_ENV_FILE": f.name})
        finally:
            os.unlink(f.name)
        self.assertEqual(s.public_url, "https://from-file.test")
        self.assertEqual(s.cycles_device, "METAL")
        self.assertEqual(s.allowed_hosts, ("a.ts.net", "b.ngrok-free.dev"))

    def test_blender_path_per_platform_and_device_validation(self):
        self.assertEqual(default_blender_bin("darwin"), "/Applications/Blender.app/Contents/MacOS/Blender")
        self.assertEqual(default_blender_bin("linux"), "/usr/bin/blender")
        self.assertEqual(load_settings(self.base).cycles_device, "CPU")
        with self.assertRaises(ValueError):
            load_settings({**self.base, "BLENDER_MCP_CYCLES_DEVICE": "VULKAN"})

    def test_download_links_follow_the_host_the_client_used(self):
        from blender_remote_mcp.auth import current_host
        from blender_remote_mcp.server import _public_base_url
        s = load_settings({**self.base, "BLENDER_MCP_ALLOWED_HOSTS": "mac.tail1.ts.net,x.ngrok-free.dev"})
        for host, expected in (("mac.tail1.ts.net", "https://mac.tail1.ts.net"),
                               ("X.ngrok-free.dev", "https://x.ngrok-free.dev"),
                               ("evil.example", "https://x.test"), (None, "https://x.test")):
            token = current_host.set(host)
            try:
                self.assertEqual(_public_base_url(s), expected, host)
            finally:
                current_host.reset(token)


class RetentionTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        self.settings = load_settings({
            "BLENDER_MCP_ROOT": str(self.root), "BLENDER_MCP_PUBLIC_URL": "https://x.test",
            "BLENDER_MCP_CLIENTS": f"a:{HASH_A}:", "BLENDER_MCP_SIGNING_KEY": "ab" * 32})

    def tearDown(self):
        self.tmp.cleanup()

    def write_job(self, job_id, status, finished_days_ago):
        now = time.time()
        jdir = self.root / "jobs" / job_id
        jdir.mkdir()
        (jdir / "output.mp4").write_bytes(b"x")
        job = {"id": job_id, "project": "p", "kind": "animation", "client": "a",
               "created_at": now - finished_days_ago * 86400 - 60, "status": status,
               "finished_at": None if status == "running" else now - finished_days_ago * 86400}
        (jdir / "status.json").write_text(json.dumps(job))

    def test_defaults_are_7_and_30_days_and_20_gb(self):
        self.assertEqual(self.settings.job_retention_days, 7)
        self.assertEqual(self.settings.project_retention_days, 30)
        self.assertEqual(self.settings.min_free_gb, 20)

    def test_load_removes_expired_and_orphans_keeps_recent_and_interrupted(self):
        self.write_job("a" * 16, "done", 8)     # past 7 days -> removed
        self.write_job("b" * 16, "done", 6)     # within 7 days -> kept
        self.write_job("c" * 16, "failed", 30)  # past -> removed
        self.write_job("d" * 16, "running", 9)  # interrupted by restart -> failed now, kept 7 more days
        orphan = self.root / "jobs" / ("e" * 16)
        orphan.mkdir()
        os.utime(orphan, (time.time() - 2 * 86400,) * 2)
        jm = JobManager(self.settings, worker=None)
        jm.load()
        self.assertEqual(sorted(jm.jobs), ["b" * 16, "d" * 16])
        self.assertEqual(sorted(p.name for p in (self.root / "jobs").iterdir()), ["b" * 16, "d" * 16])
        self.assertEqual(jm.jobs["d" * 16].status, "failed")
        self.assertIn("deleted_from_server_at", jm.describe(jm.jobs["b" * 16]))

    def test_purge_later_and_delete(self):
        self.write_job("b" * 16, "done", 6)
        self.write_job("f" * 16, "done", 0)
        jm = JobManager(self.settings, worker=None)
        jm.load()
        self.assertEqual(jm.purge_expired(now=time.time() + 2 * 86400), ["b" * 16])
        jm.delete("f" * 16)
        self.assertEqual(list((self.root / "jobs").iterdir()), [])

    def test_low_disk_guard_and_stale_previews(self):
        self.assertIsNone(low_disk_message(self.root, 0))
        self.assertIn("low on disk", low_disk_message(self.root, 1e12))
        tmp = self.root / "run" / "tmp"
        tmp.mkdir(parents=True)
        old, new = tmp / "preview-old.jpg", tmp / "preview-new.jpg"
        old.write_bytes(b"x")
        new.write_bytes(b"x")
        os.utime(old, (time.time() - 7200,) * 2)
        self.assertEqual(purge_stale_previews(tmp), 1)
        self.assertEqual([p.name for p in tmp.iterdir()], ["preview-new.jpg"])


if __name__ == "__main__":
    unittest.main()
