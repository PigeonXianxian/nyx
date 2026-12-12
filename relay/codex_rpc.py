"""Async client for Codex's managed app-server WebSocket."""

import asyncio
import inspect
import itertools
import json
import os
import shutil
import sys

import aiohttp


class CodexError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _log(*args):
    print("[codex]", *args, file=sys.stderr)


async def _invoke(fn, *args):
    result = fn(*args)
    return await result if inspect.isawaitable(result) else result


async def _start_daemon():
    binary = shutil.which("codex") or "/usr/bin/codex"
    # what a login shell would have, and nothing of the relay's own (its secret, its keys): the daemon's commands inherit it
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "SHELL", "TERM", "TMPDIR", "CODEX_HOME") or k.startswith("LC_")}
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "app-server", "daemon", "start",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env,
        )
        if await asyncio.wait_for(proc.wait(), 15):
            _log("daemon start exited with", proc.returncode)
    except (OSError, asyncio.TimeoutError) as exc:
        _log("could not start daemon:", type(exc).__name__)


class CodexRPC:
    def __init__(self, sock=None, name="nyx", title="Nyx", version="1"):
        self.sock = os.path.expanduser(sock or "~/.codex/app-server-control/app-server-control.sock")
        self._client = dict(name=name, title=title, version=version)
        self.server_info = {}
        self._ws = None
        self._ready = asyncio.Event()
        self._closed = False
        self._runner = None
        self._ids = itertools.count(1)
        self._pending = {}
        self._tasks = set()
        self._notifications = []
        self._handlers = {}
        self._connect_hooks = []
        self._events = asyncio.Queue()

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed and not self._closed

    def on_notification(self, fn):
        self._notifications.append(fn)
        return fn

    def on_request(self, method, fn):
        self._handlers[method] = fn
        return fn

    def on_connect(self, fn):
        self._connect_hooks.append(fn)
        return fn

    async def start(self):
        if self._runner is None or self._runner.done():
            self._closed = False
            self._ready.clear()
            self._runner = asyncio.create_task(self._run())

    async def close(self):
        self._closed = True
        self._ready.set()  # Wake callers waiting for their first connection.
        # A hook calling close() must not be cancelled by the runner it awaits.
        self._tasks.discard(asyncio.current_task())
        if self._runner is not None:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)

    async def _socket(self):
        await self._ready.wait()
        if not self.connected:
            raise CodexError(-32000, "Codex connection closed")
        return self._ws

    async def request(self, method, params=None, timeout=60) -> dict:
        async def go():
            return await self._call(await self._socket(), method, params)
        try:
            return await asyncio.wait_for(go(), timeout)
        except asyncio.TimeoutError as exc:
            raise CodexError(-32001, f"{method} timed out") from exc

    async def notify(self, method, params=None):
        await self._send(await self._socket(), dict(method=method, params=params))

    @staticmethod
    async def _send(ws, message):
        if "params" in message and message["params"] is None:
            del message["params"]
        try:
            await ws.send_json(message)
        except (aiohttp.ClientError, OSError, RuntimeError) as exc:
            raise CodexError(-32000, "Codex connection lost") from exc

    async def _call(self, ws, method, params):
        rid = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            await self._send(ws, dict(id=rid, method=method, params=params))
            return await future
        finally:
            self._pending.pop(rid, None)

    def _spawn(self, fn, *args):
        # Hooks may make RPC calls themselves. Never await them in the reader.
        async def run():
            try:
                await _invoke(fn, *args)
            except Exception as exc:
                _log("callback failed:", type(exc).__name__)

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, ws, rid, method, params):
        fn = self._handlers.get(method)
        try:
            if fn is None:
                raise CodexError(-32601, f"Method not found: {method}")
            result = await _invoke(fn, params)
            await self._send(ws, dict(id=rid, result=result))
            return
        except CodexError as exc:
            error = dict(code=exc.code, message=exc.message)
            if exc.data is not None:
                error["data"] = exc.data
        except Exception as exc:
            _log(method, "handler failed:", type(exc).__name__)
            error = dict(code=-32603, message="Internal error")
        await self._send(ws, dict(id=rid, error=error))

    async def _read(self, ws):
        try:
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.ERROR:
                    break
                if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                    continue
                try:
                    msg = json.loads(frame.data)
                except ValueError:
                    _log("skipped a frame that isn't JSON")
                    continue
                if "method" in msg:
                    method, params = msg["method"], msg.get("params", {})
                    if "id" in msg:   # a request (an approval, a question): it may wait on a person, so it runs on its own
                        self._spawn(self._answer, ws, msg["id"], method, params)
                    else:   # notifications are handled one at a time, in the order they came (item started → completed)
                        self._events.put_nowait((method, params))
                    continue
                future = self._pending.get(msg.get("id"))
                if future is None or future.done():  # Late response after timeout.
                    continue
                if "error" in msg:
                    error = msg["error"]
                    future.set_exception(CodexError(error["code"], error["message"], error.get("data")))
                else:
                    future.set_result(msg["result"])
        finally:
            self._ws = None
            if not self._closed:
                self._ready.clear()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(CodexError(-32000, "Codex connection lost"))

    async def _initialize(self, ws):
        self.server_info = await asyncio.wait_for(self._call(ws, "initialize", {
            "clientInfo": self._client,
            "capabilities": {"experimentalApi": True},
        }), 30)
        await self._send(ws, {"method": "initialized"})
        self._ws = ws
        self._ready.set()
        for fn in self._connect_hooks:
            self._spawn(fn)

    async def _dispatch(self):
        while True:
            method, params = await self._events.get()
            for fn in self._notifications:
                try:
                    await _invoke(fn, method, params)
                except Exception as exc:
                    _log(method, "notification handler failed:", type(exc).__name__, exc)

    async def _run(self):
        delay, attempted_start = 1, False
        connector = aiohttp.UnixConnector(path=self.sock)
        async with aiohttp.ClientSession(connector=connector) as session:
            while not self._closed:
                reader = None
                try:
                    async with session.ws_connect("ws://localhost/", heartbeat=30, max_msg_size=0) as ws:
                        self._events = asyncio.Queue()
                        reader = asyncio.create_task(self._read(ws))
                        dispatcher = asyncio.create_task(self._dispatch())
                        self._tasks.add(dispatcher)
                        dispatcher.add_done_callback(self._tasks.discard)
                        try:
                            await self._initialize(ws)
                            delay, attempted_start = 1, False
                            await reader
                            _log("disconnected, reconnecting")
                        finally:
                            tasks = [reader, *self._tasks]
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                except Exception as exc:
                    if delay == 1:
                        _log("connection failed:", type(exc).__name__, exc)
                    if reader is None and not attempted_start:
                        attempted_start = True
                        await _start_daemon()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
