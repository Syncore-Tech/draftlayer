"""The MCP server the agent talks to."""

from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor

from .config import Config
from .mcp import RpcError, Upstream
from .overlay import Overlay, error, result
from .store import LIVE, Store

STATUS_TOOL = {
    "name": "draftlayer_status",
    "description": "List the changes in the current draft that are waiting for a person to approve them.",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
}
_HELD = {
    "create": "Draft mode: this is not saved until a person approves it, unless the answer says it was "
    "saved. Your later reads include it either way.",
    "action": "Draft mode: this does not run until a person approves it.",
}


class Proxy:
    def __init__(self, config: Config, store: Store, out=None):
        self.config = config
        self.store = store
        self.overlay = Overlay(config, store)
        self._out = out or sys.stdout
        self._out_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(16)
        self._ready = threading.Event()  # set once ids are known to be text or numbers
        self._upstream = Upstream(config.command, self._to_client)

    def run(self, lines) -> None:
        try:
            for line in lines:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                self._from_client(message)
        finally:
            self._pool.shutdown(wait=True)
            self._upstream.close()

    def _to_client(self, message: dict) -> None:
        with self._out_lock:
            self._out.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._out.flush()

    def _from_client(self, message) -> None:
        if not isinstance(message, dict):
            # A batch could carry a tool call past us.
            self._to_client(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "batches are not supported"},
                }
            )
            return
        method = message.get("method")
        if method in ("tools/call", "tools/list"):
            if "id" in message:
                self._pool.submit(self._answer, message)
            return  # a call without an id gets no answer, so it must not happen either
        self._upstream.send(message)
        if method == "notifications/cancelled":
            self._upstream.cancelled((message.get("params") or {}).get("requestId"))

    def _answer(self, message: dict) -> None:
        params = message.get("params") or {}
        try:
            if message["method"] == "tools/list":
                res = self._list_tools(params, message["id"])
            else:
                res = self._call_tool(params, message["id"])
            reply = {"result": res}
        except CancelledError:
            return
        except RpcError as e:
            reply = {"error": e.error}
        except Exception as e:  # the agent must hear about it, and nothing may slip through
            print(f"draftlayer: {type(e).__name__}: {e}", file=sys.stderr)
            reply = {"error": {"code": -32603, "message": f"draftlayer: {e}"}}
        self._to_client({"jsonrpc": "2.0", "id": message["id"], **reply})

    def _call_tool(self, params: dict, id) -> dict:
        name, args = params.get("name"), params.get("arguments") or {}
        extra = {k: v for k, v in params.items() if k not in ("name", "arguments")}
        if name == STATUS_TOOL["name"]:
            ops = self.store.ops(statuses=LIVE)
            listed = [{"change": o.id, "tool": o.tool, "arguments": o.args} for o in ops]
            res = result({"waiting": listed}, "None of these has happened yet." if ops else "")
        elif not isinstance(name, str) or not isinstance(args, dict):
            res = error("malformed tool call")
        else:
            self._learn_id_types(extra)
            first = [id]  # the agent's own id, for the one call that stands for its request

            def upstream(tool: str, arguments: dict) -> dict:
                own = first.pop() if first and tool == name else None
                meta = extra if own is not None else {k: v for k, v in extra.items() if k == "_meta"}
                if own is None and "progressToken" in (meta.get("_meta") or {}):
                    meta = {"_meta": {k: v for k, v in meta["_meta"].items() if k != "progressToken"}}
                return self._upstream.request(
                    "tools/call", {"name": tool, "arguments": arguments, **meta}, own
                )

            res = self.overlay.handle(name, args, upstream)
        return self._finish(res, extra)

    def _finish(self, res: dict, extra: dict) -> dict:
        meta = extra.get("_meta") or {}
        if "io.modelcontextprotocol/protocolVersion" in meta and "resultType" not in res:
            return {**res, "resultType": "complete"}
        return res

    def _learn_id_types(self, extra: dict) -> None:
        if self._ready.is_set():
            return
        cursor: dict = {}
        meta = {"_meta": {k: v for k, v in (extra.get("_meta") or {}).items() if k != "progressToken"}}
        while True:
            page = self._upstream.request("tools/list", {**cursor, **(meta if meta["_meta"] else {})})
            self._note_id_types(page["tools"])
            if not page.get("nextCursor"):
                break
            cursor = {"cursor": page["nextCursor"]}
        self._ready.set()

    def _note_id_types(self, tools: list[dict]) -> None:
        for spec in tools:
            tool = self.config.tool(spec["name"])
            if tool.id_arg:
                kind = (spec.get("inputSchema", {}).get("properties", {}).get(tool.id_arg) or {}).get("type")
                if kind in ("integer", "number"):
                    self.overlay.integer_ids.add(tool.resource)

    def _list_tools(self, params: dict, id) -> dict:
        page = self._upstream.request("tools/list", params, id)
        tools = []
        for spec in page["tools"]:
            tool = self.config.tool(spec["name"])
            spec = dict(spec)
            if tool.kind != "read":
                # Drafted records can lack fields that the server promises.
                spec.pop("outputSchema", None)
            if tool.kind in ("create", "update", "delete", "action"):
                note = _HELD["action" if tool.kind == "action" else "create"]
                spec["description"] = f"{spec.get('description', '')}\n\n{note}".strip()
            tools.append(spec)
        if not page.get("nextCursor"):
            tools.append(STATUS_TOOL)
        return {**page, "tools": tools}
