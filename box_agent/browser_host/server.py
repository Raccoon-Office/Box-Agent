"""Loopback HTTP surface for the browser-owned agent loop."""

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from ..schema import Message
from .backend import BrowserBackend
from .execution import PreparedTurn, run_tool
from .model import authenticated, catalog, generate
from .picker import pick_folder
from .workspace import list_files, path_info, paths, preview

MAX_REQUEST = 16 * 1024 * 1024


def required(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise HTTPException(400, f"缺少或无效的 {key}。")
    return value


async def payload(request: Request) -> dict:
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_REQUEST:
            raise HTTPException(413, "请求内容过长。")
        body.extend(part)
    data = json.loads(body)
    if not isinstance(data, dict):
        raise HTTPException(400, "需要 JSON 对象。")
    return data


class OperationResponse(StreamingResponse):
    """Close suspended generators even on a disconnect during a socket write."""

    async def stream_response(self, send: Send) -> None:
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


class BrowserHost:
    def __init__(
        self, *, web_root: Path, workspace: Path, port: int, auth_file: Path | None,
        model: str, bash: Path | None,
    ):
        self.authority = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"
        self.web = web_root.resolve(strict=True)
        self.static = StaticFiles(directory=self.web, html=True)
        self.model = model
        self.auth = auth_file.resolve() if auth_file else None
        self.bash = bash
        self.executor = BrowserBackend(self.auth, self.model, bash, self.web)
        self.running: dict[asyncio.Task, str] = {}
        self.stopped: deque[str] = deque(maxlen=256)
        self.choosing = False
        self.select(workspace)

    def select(self, folder: Path) -> None:
        root = folder.resolve(strict=True)
        if (not root.is_dir() or root.is_relative_to(self.web) or self.web.is_relative_to(root)
                or self.auth and (self.auth.is_relative_to(root) or self.auth.is_relative_to(self.web))):
            raise ValueError("工作区、网页资源和登录文件必须分开。")
        self.root = root

    async def info(self) -> JSONResponse:
        return JSONResponse({
            "workspace": str(self.root), "model": self.model,
            "authenticated": await asyncio.to_thread(authenticated, self.auth),
        })

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await self.executor.close()
            await send({"type": "lifespan.shutdown.complete"})
            return
        request = Request(scope, receive)
        try:
            headers = request.headers
            if headers.getlist("host") != [self.authority]:
                raise HTTPException(403, "本机地址不匹配。")
            if scope["path"].startswith("/api/"):
                if (request.method != "POST"
                        or headers.getlist("origin") != [f"http://{self.authority}"]
                        or headers.getlist("x-box-web") != ["1"]
                        or headers.get("content-type", "").split(";")[0].strip() != "application/json"):
                    raise HTTPException(403, "仅接受同源网页请求。")
                response = await self.api(scope["path"], await payload(request))
            else:
                path = self.static.get_path(scope)
                response = await self.static.get_response(path, scope)
        except HTTPException as exc:
            response = JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        except (ValueError, OSError, RecursionError):
            response = JSONResponse({"error": "请求、测试配置或文件无效。"}, status_code=400)
        except Exception:
            response = JSONResponse({"error": "本机操作失败。"}, status_code=500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        # Only the Python worker needs dynamic code generation.
        scripts = "'self' blob: 'unsafe-eval'" if scope["path"].startswith("/runtime/") else "'self'"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src {scripts}; worker-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        await response(scope, receive, send)

    async def api(self, path: str, data: dict) -> Response:
        if path == "/api/info":
            return await self.info()
        if path == "/api/models":
            return JSONResponse(await catalog(self.auth, self.model))
        if path == "/api/files":
            return JSONResponse({"files": await asyncio.to_thread(list_files, self.root)})
        if path == "/api/preview":
            text = await asyncio.to_thread(preview, self.root, required(data, "path"))
            return JSONResponse({"content": text})
        if path == "/api/paths":
            if self.choosing or data.get("workspace") != str(self.root):
                raise HTTPException(409, "工作区已切换，请重新加载。")
            return JSONResponse({"paths": await asyncio.to_thread(path_info, self.root, data.get("paths"))})
        if path in ("/api/model", "/api/tool", "/api/prepare") and (
            not data.get("sessionId") or "permissionMode" in data
        ):
            raise HTTPException(409, "客户端已更新，请刷新页面。")
        if path in ("/api/choose", "/api/release", "/api/prepare", "/api/finish"):
            if self.running or self.choosing:
                raise HTTPException(409, "请等待当前操作结束。")
            self.choosing = True
            try:
                if path != "/api/choose":
                    sid = required(data, "sessionId")
                    if data.get("workspace") != str(self.root):
                        raise HTTPException(409, "工作区已切换，请重新加载。")
                    if path == "/api/release":
                        await self.executor.release(self.root, sid)
                        return JSONResponse({})
                    turn = required(data, "turnId")
                    if path == "/api/finish":
                        current = self.executor.current
                        if current and (current.session_id, current.turn_id) == (sid, turn):
                            await self.executor.finish()
                        return JSONResponse({})
                    if turn in self.stopped:
                        raise HTTPException(409, "任务已停止。")
                    return JSONResponse(await self.executor.prepare(self.root, data))
                try:
                    chosen = await pick_folder(self.root)
                except OSError:
                    raise HTTPException(503, "无法打开目录选择器，请检查本机 Python 的 tkinter。") from None
                if chosen and Path(chosen).resolve() != self.root:
                    await self.executor.close()
                    self.select(Path(chosen))
                return await self.info()
            finally:
                self.choosing = False

        if path not in ("/api/model", "/api/tool", "/api/cancel"):
            raise HTTPException(404, "未知操作。")
        turn = required(data, "turnId")
        if path == "/api/cancel":
            self.stopped.append(turn)
            for task, owner in self.running.items():
                if owner == turn:
                    task.cancel()
            return JSONResponse({})
        if self.choosing or data.get("workspace") != str(self.root):
            raise HTTPException(409, "工作区已切换，请重新加载。")
        if turn in self.stopped or any(owner != turn for owner in self.running.values()):
            raise HTTPException(409, "任务已停止或其他任务正在运行。")
        prepared = self.executor.resolve(data)
        tools = prepared.tools
        if path == "/api/model":
            if not await asyncio.to_thread(authenticated, self.auth):
                raise HTTPException(401, "尚未登录测试环境。")
            if not isinstance(data.get("messages"), list) or not data["messages"]:
                raise HTTPException(400, "消息列表无效。")
            messages = [Message.model_validate(m) for m in data["messages"]]
            names = data.get("toolNames", list(tools))
            if (not isinstance(names, list) or not all(isinstance(n, str) and n in tools for n in names)
                    or len(set(names)) != len(names)):
                raise HTTPException(400, "请求的工具不可用。")
            source = generate(
                messages, [tools[n] for n in names], prepared.selection["model"], turn,
                self.auth, selection=prepared.selection,
            )
        else:
            name = required(data, "name")
            required(data, "id")
            if name not in tools or not isinstance(data.get("arguments"), dict):
                raise HTTPException(400, "工具或参数无效。")
            if name == "sub_agent":
                raise HTTPException(400, "子任务只能由浏览器调度。")
            targets = await asyncio.to_thread(paths, self.root, data.get("targets", []), canonical=True)
            source = run_tool(tools[name], data, targets, lambda: turn in self.stopped)
        return OperationResponse(self.stream(turn, source, self.root, prepared), media_type="application/x-ndjson")

    async def stream(
        self, turn: str, source: AsyncIterator, root: Path, prepared: PreparedTurn,
    ) -> AsyncIterator[str]:
        task = asyncio.current_task()
        if self.executor.current is not prepared or self.root != root or self.choosing or turn in self.stopped or any(
            owner != turn for owner in self.running.values()
        ):
            yield json.dumps({"error": "当前任务或工作区已变更。"}) + "\n"
            return
        self.running[task] = turn
        try:
            async with aclosing(source):
                async for item in source:
                    yield (json.dumps(item) if isinstance(item, dict) else item.model_dump_json()) + "\n"
        except asyncio.CancelledError:
            if turn not in self.stopped:
                raise
        except Exception:
            # SDK exception strings may contain request URLs, headers or content.
            yield json.dumps({"error": "操作失败，请检查测试环境登录状态及本机连接。"}) + "\n"
        finally:
            self.running.pop(task, None)
