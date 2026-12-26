"""Just enough MCP to sit between a client and a stdio server."""

from __future__ import annotations

import itertools
import json
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import Future

LEGACY = "2025-11-25"
STATELESS = "2026-07-28"
INFO = {"name": "draftlayer", "version": "0.1.0"}


class RpcError(Exception):
    def __init__(self, error: dict):
        super().__init__(error.get("message", "unknown error"))
        self.error = error


class Upstream:
    """The real server, as a child process."""

    def __init__(self, command: list[str], on_message: Callable[[dict], None] | None = None):
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1
        )
        self._waiting: dict[str, Future] = {}
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._closed = False
        self._on_message = on_message or self._decline
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def send(self, message: dict) -> None:
        with self._lock:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()

    def request(self, method: str, params: dict, id=None, timeout: float | None = None) -> dict:
        """Send a request and wait. ``id`` keeps a client's own id, so that it can cancel."""
        id = f"draftlayer-{next(self._ids)}" if id is None else id
        future: Future = Future()
        with self._lock:
            if self._closed:
                raise ConnectionError("the MCP server has stopped")
            self._waiting[json.dumps(id)] = future
        self.send({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
        answer = future.result(timeout)
        if "error" in answer:
            raise RpcError(answer["error"])
        return answer["result"]

    def cancelled(self, id) -> None:
        """The server will not answer a cancelled request, so stop waiting."""
        future = self._waiting.pop(json.dumps(id), None)
        if future:
            future.cancel()

    def _read(self) -> None:
        for line in self._process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue  # not protocol; some servers print to stdout
            if not isinstance(message, dict):
                continue
            future = None
            if "method" not in message:
                future = self._waiting.pop(json.dumps(message.get("id")), None)
            if future:
                future.set_result(message)
            else:
                self._on_message(message)
        with self._lock:
            self._closed = True
            waiting, self._waiting = self._waiting, {}
        for future in waiting.values():
            future.set_exception(ConnectionError("the MCP server stopped before it answered"))

    def _decline(self, message: dict) -> None:
        if "id" in message and "method" in message:
            error = {"code": -32601, "message": "not supported here"}
            self.send({"jsonrpc": "2.0", "id": message["id"], "error": error})

    def close(self) -> None:
        try:
            self._process.stdin.close()
            self._process.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            self._process.kill()
            self._process.wait()


class Client:
    """Our own session with the server, for committing a draft."""

    def __init__(self, command: list[str], timeout: float = 120):
        self._upstream = Upstream(command)
        self._timeout = timeout
        self._meta: dict = {}
        params = {"protocolVersion": LEGACY, "capabilities": {}, "clientInfo": INFO}
        try:
            self._upstream.request("initialize", params, timeout=timeout)
            self._upstream.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except RpcError:
            prefix = "io.modelcontextprotocol/"
            self._meta = {
                "_meta": {
                    prefix + "protocolVersion": STATELESS,
                    prefix + "clientCapabilities": {},
                    prefix + "clientInfo": INFO,
                }
            }
        except BaseException:
            self._upstream.close()
            raise

    def tools(self) -> list[dict]:
        out, cursor = [], {}
        while True:
            page = self._upstream.request("tools/list", {**cursor, **self._meta}, timeout=self._timeout)
            out += page["tools"]
            if not page.get("nextCursor"):
                return out
            cursor = {"cursor": page["nextCursor"]}

    def call(self, name: str, args: dict) -> dict:
        params = {"name": name, "arguments": args, **self._meta}
        res = self._upstream.request("tools/call", params, timeout=self._timeout)
        if res.get("resultType", "complete") != "complete":
            raise RpcError({"message": f"{name} asked for more input, which a commit cannot give"})
        return res

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_) -> None:
        self._upstream.close()
