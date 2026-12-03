"""End-to-end check through a real MCP client (official SDK), locally or through ngrok.

    BLENDER_MCP_TOKEN=... python smoke_test.py https://<domain>/mcp [--render]

Lists tools, checks status, builds a tiny scene, fetches a preview and, with
--render, runs a small still render job to completion and downloads the PNG.
The token is read from the environment and never printed.
"""

import asyncio
import json
import os
import sys
import time
import urllib.request

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def text_of(result):
    return "".join(getattr(c, "text", "") for c in result.content)


async def call(client, name, args=None):
    started = time.monotonic()
    res = await client.call_tool(name, args or {})
    kinds = [c.type for c in res.content]
    print(f"- {name}: error={res.is_error} content={kinds} ({time.monotonic() - started:.1f}s)")
    if res.is_error:
        raise SystemExit(f"  {text_of(res)}")
    return res


async def main(url, render):
    token = os.environ["BLENDER_MCP_TOKEN"]
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                  timeout=httpx2.Timeout(330, connect=15)) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            tools = await client.list_tools()
            print(f"connected: protocol {client.protocol_version}, {len(tools.tools)} tools")
            status = await call(client, "blender_status")
            print("  ", text_of(status)[:300])
            await call(client, "create_project", {"project": "smoke-test", "preset": "square", "duration_s": 1,
                                                  "overwrite": True})
            await call(client, "add_object", {"project": "smoke-test", "primitive": "monkey", "name": "Suzanne",
                                              "location": [0, 0, 1], "color": "#ff7a18"})
            await call(client, "add_object", {"project": "smoke-test", "primitive": "plane", "name": "Floor",
                                              "size": 20, "color": "#2b2b33"})
            code = await call(client, "execute_blender_code", {
                "project": "smoke-test", "code": "result = sorted(o.name for o in bpy.context.scene.objects)"})
            print("   exec:", text_of(code)[:200])
            preview = await call(client, "render_preview", {"project": "smoke-test", "max_size": 256})
            print("   preview:", text_of(preview)[:200])
            if not render:
                return
            job = json.loads(text_of(await call(client, "render_still", {"project": "smoke-test", "samples": 16,
                                                                          "resolution_percentage": 50})))
            while True:
                st = json.loads(text_of(await client.call_tool("get_job", {"job_id": job["job_id"]})))
                if st["status"] not in ("queued", "running"):
                    break
                await asyncio.sleep(3)
            print(f"   job {job['job_id']}: {st['status']} {st.get('error', '')}")
            if st["status"] != "done":
                raise SystemExit(1)
            result = await call(client, "get_job_result", {"job_id": job["job_id"]})
            info = json.loads(result.content[0].text)
            with urllib.request.urlopen(info["download_url"], timeout=60) as resp:
                body = resp.read()
            print(f"   downloaded {len(body)} bytes, PNG signature ok: {body[:8] == bytes.fromhex('89504e470d0a1a0a')}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], "--render" in sys.argv))
