"""Serve pinned Strata Chat through the portal, with the controller as lease authority."""
from pathlib import Path
import re
import secrets

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

WEB = Path("/app/strata-web")
KEY = Path("/run/secrets/strata")
GATEWAY = "http://strata:8092"


def configure_strata(app, call, cookie, *, service="strata", family="qwen4", max_context=262144):
    prefix = "/" + service
    key_path = Path("/run/secrets") / service
    gateway = "http://polystrata:8093" if service == "polystrata" else GATEWAY
    async def authorized(request: Request):
        try:
            result = await call(request, "platform-builtin-gpu-access", {"id": service}, gateway=True)
            if result.get("ok") is True:
                # The shared gateway also accepts member-visible leases. Strata has no sharing UI.
                queue = await call(request, "platform-gpu-queue", {})
                lease = queue.get("active") or {}
                if (queue.get("ok") is True and lease.get("builtin_key") == service
                        and lease.get("own") is True and lease.get("status") == "ready"):
                    return
        except (PermissionError, OSError, TimeoutError, ValueError):
            pass
        raise HTTPException(403, "Strata GPU 사용권을 확인해 주세요.")

    access = [Depends(authorized)]
    assets = StaticFiles(directory=WEB, check_dir=False)

    @app.get(prefix + "/", dependencies=access)
    async def chat(request: Request):
        csrf = request.cookies.get(cookie, "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", csrf):
            csrf = secrets.token_urlsafe(32)
        html = (WEB / "index.html").read_text().replace("__PORTAL_CSRF__", csrf)
        response = HTMLResponse(html)
        if csrf != request.cookies.get(cookie):
            response.set_cookie(cookie, csrf, secure=True, httponly=True, samesite="strict")
        return response

    @app.get(prefix + "/web/{path:path}", dependencies=access)
    async def asset(request: Request, path: str):
        if Path(path).suffix not in {".css", ".js", ".woff2", ".woff", ".svg", ".json", ".ttf"}:
            raise HTTPException(404)
        return await assets.get_response(path, request.scope)

    @app.get(prefix + "/health", dependencies=access)
    async def health():
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
                result = await client.get(gateway + "/health")
                result.raise_for_status()
                state = result.json()
                models = await client.get(gateway + "/v1/models",
                                          headers={"Authorization": "Bearer " + key_path.read_text().strip()})
                models.raise_for_status()
                model = models.json()["data"][0]["id"]
        except (httpx.HTTPError, ValueError, OSError, KeyError, IndexError, TypeError):
            raise HTTPException(503, "Strata를 준비하고 있습니다.")
        return {"model": model, "family": family, "images": False, "max_context": max_context,
                "loaded": state.get("loaded") is True, "busy": state.get("busy") is True}

    @app.post(prefix + "/v1/chat/completions", dependencies=access)
    async def completions(request: Request):
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4 * 1024**2:
                raise HTTPException(413)
            body.extend(chunk)
        try:
            key = key_path.read_text().strip()
        except OSError:
            key = ""
        if not key:
            raise HTTPException(503, "Strata 연결 설정을 확인해 주세요.")
        client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(600, connect=5))
        upstream = client.build_request("POST", gateway + "/v1/chat/completions", content=bytes(body),
                                        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        try:
            result = await client.send(upstream, stream=True)
        except httpx.HTTPError:
            await client.aclose()
            raise HTTPException(503, "Strata에 연결할 수 없습니다.")
        if result.status_code != 200:
            await result.aclose()
            await client.aclose()
            raise HTTPException(400 if result.status_code == 400 else 503, "Strata 요청을 처리할 수 없습니다.")

        async def chunks():
            try:
                async for data in result.aiter_bytes():
                    yield data
            finally:
                await result.aclose()
                await client.aclose()

        kind = result.headers.get("content-type", "").split(";")[0]
        return StreamingResponse(chunks(), media_type="text/event-stream" if kind == "text/event-stream"
                                 else "application/json", headers={"X-Accel-Buffering": "no"})
