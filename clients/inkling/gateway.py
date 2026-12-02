"""One GPU, on-demand systemd user services and an OpenAI-compatible endpoint."""
import asyncio
import json
import os
import secrets
import subprocess
from contextlib import suppress
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web


async def systemctl(action, unit):
    proc = await asyncio.create_subprocess_exec("systemctl", "--user", action, unit)
    if await proc.wait():
        raise RuntimeError(f"systemctl {action} {unit} failed")


async def lifecycle(app):
    async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as client:
        app["client"] = client
        worker = asyncio.create_task(expire(app))
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            if app["state"]["active"]:
                await systemctl("stop", app["state"]["active"])


async def expire(app):
    state = app["state"]
    while True:
        await asyncio.sleep(1)
        async with app["lock"]:
            if state["active"] and asyncio.get_running_loop().time() - state["last"] >= 60:
                await systemctl("stop", state["active"])
                state["active"] = None


async def handle(request):
    app = request.app
    if not secrets.compare_digest(request.headers.get("Authorization", "").encode(), app["auth"]):
        raise web.HTTPUnauthorized()
    if request.method == "GET":
        return web.json_response({"object": "list", "data": [
            {"id": model, "object": "model", "owned_by": "local"} for model in app["models"]]})
    body = await request.read()
    try:
        unit, port, headers = app["models"][json.loads(body)["model"]]
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="Unknown or missing model")
    headers = dict(headers)
    if "X-Inkling-Effort" in request.headers:
        headers["X-Inkling-Effort"] = request.headers["X-Inkling-Effort"]
    state = app["state"]
    base = f"http://127.0.0.1:{port}/v1"
    async with app["lock"]:
        try:
            if state["active"] and state["active"] != unit:
                await systemctl("stop", state["active"])
            state["active"] = unit
            await systemctl("start", unit)
            for _ in range(240):
                try:
                    async with app["client"].get(base + "/models", headers=headers, timeout=2) as ready:
                        if ready.status == 200:
                            break
                except (ClientError, TimeoutError):
                    pass
                await asyncio.sleep(.25)
            else:
                raise RuntimeError("Backend readiness timeout")
            async with app["client"].post(base + "/chat/completions", data=body, headers=headers) as upstream:
                response = web.StreamResponse(status=upstream.status, headers={
                    "Content-Type": upstream.headers.get("Content-Type", "application/json")})
                connected = True
                try:
                    await response.prepare(request)
                except (ConnectionError, RuntimeError):
                    connected = False
                async for block in upstream.content.iter_any():
                    if connected:
                        try:
                            await response.write(block)
                        except (ConnectionError, RuntimeError):
                            connected = False
                return response
        except (ClientError, TimeoutError, RuntimeError) as err:
            raise web.HTTPServiceUnavailable(text="Model backend unavailable") from err
        finally:
            state["last"] = asyncio.get_running_loop().time()


def create_app():
    app = web.Application(client_max_size=48 * 1024**2)
    key = (Path.home() / ".config/recipes/inkling.key").read_text().strip()
    if not key:
        raise ValueError("Empty gateway key")
    app["auth"] = ("Bearer " + key).encode()
    app["lock"] = asyncio.Lock()
    app["state"] = {"active": None, "last": 0}
    app["models"] = {"inkling-2-mini-fast": ("recipes-inkling-fast.service", 19390, {"Content-Type": "application/json"})}
    if path := os.environ.get("INKLING_96K_KEY_FILE"):
        token = Path(path).expanduser().read_text().strip()
        app["models"]["inkling-2-mini-96k"] = ("inkling-agent.service", 18181, {
            "Content-Type": "application/json", "Authorization": "Bearer " + token})
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/v1/models", handle, allow_head=False)
    app.router.add_post("/v1/chat/completions", handle)
    return app


if __name__ == "__main__":
    address = subprocess.check_output(["tailscale", "ip", "-4"], text=True).splitlines()[0]
    web.run_app(create_app(), host=address, port=8180)
