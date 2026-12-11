"""MCP gateway: one controlled door to registered MCP servers (Streamable HTTP, JSON-RPC over POST).

Tools are registered in config.yaml (`mcp.servers`). For every `tools/call` the gateway checks the key's
permission, the data classification, the arguments against the tool's schema, loops and approvals -
and writes what was actually called to the tool-call log. Arguments themselves are not logged, only
their hash and size."""
import asyncio
import fnmatch
import hashlib
import json
import logging
import secrets
import time
import uuid

import httpx
import jsonschema
from starlette.responses import JSONResponse, Response

from . import agent as A
from . import netguard

log = logging.getLogger("gateway")


def rpc_error(mid, code, message, status=200, headers=None):
    return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}},
                        status_code=status, headers=headers)


class Mcp:
    def __init__(self, gw):
        self.gw = gw
        self.servers = (gw.cfg.get("mcp") or {}).get("servers") or {}
        self.clients, self.schemas, self.schemas_at = {}, {}, {}
        for name, s in self.servers.items():
            self.clients[name] = httpx.AsyncClient(timeout=s.get("timeout", 60), trust_env=False, follow_redirects=False,
                                                   verify=gw.tls_context(s.get("ca_file")))
            if isinstance(s.get("auth"), dict):
                gw.secrets.register(f"mcp.{name}", s["auth"])

    def location(self, name):
        return "local" if self.servers[name].get("location") == "local" else "external"

    async def startup(self):
        for name, s in self.servers.items():
            if self.location(name) == "external":
                await netguard.check_upstream(f"mcp:{name}", s["url"], self.gw.ssrf)

    async def close(self):
        for c in self.clients.values():
            await c.aclose()

    def allowed(self, key, server, tool) -> bool:
        allow = key.get("allowed_tools")
        if allow is None:
            return True
        return any(fnmatch.fnmatchcase(tool, p) or fnmatch.fnmatchcase(f"{server}.{tool}", p) for p in allow)

    async def forward(self, name, body, request, rid, tp):
        """Send one JSON-RPC message to the server. -> (http status, parsed message or None, response headers)"""
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "X-Request-Id": rid, "traceparent": tp}
        for k in ("mcp-session-id", "mcp-protocol-version"):
            if request is not None and request.headers.get(k):
                h[k] = request.headers[k]
        if f"mcp.{name}" in self.gw.secrets.specs:
            h["Authorization"] = f"Bearer {self.gw.secrets.get(f'mcp.{name}')}"
        r = await self.clients[name].post(self.servers[name]["url"], json=body, headers=h)
        out = {k: r.headers[k] for k in ("mcp-session-id",) if k in r.headers}
        if r.status_code == 202 or not r.content:
            return r.status_code, None, out
        if "text/event-stream" in r.headers.get("content-type", ""):
            msg = None
            for line in r.text.splitlines():  # the reply is the message carrying our id
                if line.startswith("data:"):
                    try:
                        m = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(m, dict) and m.get("id") == body.get("id"):
                        msg = m
            return r.status_code, msg, out
        try:
            return r.status_code, r.json(), out
        except ValueError:
            return r.status_code, None, out

    async def tool_schemas(self, name, request, rid, tp):
        if name not in self.schemas or time.time() - self.schemas_at[name] > 300:
            _, msg, _ = await self.forward(name, {"jsonrpc": "2.0", "id": "gw-" + uuid.uuid4().hex[:8], "method": "tools/list"},
                                           request, rid, tp)
            tools = ((msg or {}).get("result") or {}).get("tools") or []
            self.schemas[name] = {t["name"]: t.get("inputSchema") or {} for t in tools if isinstance(t, dict) and "name" in t}
            self.schemas_at[name] = time.time()
        return self.schemas[name]

    async def handle(self, request):
        gw, name = self.gw, request.path_params["server"]
        rid = "req_" + uuid.uuid4().hex
        trace = secrets.token_hex(16)
        tp = f"00-{trace}-{secrets.token_hex(8)}-01"
        hdr = {"X-Request-ID": rid}
        if name not in self.servers:
            return rpc_error(None, -32601, f"ไม่มี MCP server ชื่อ '{name}'", 404, hdr)
        try:
            key = gw.authenticate(request)
        except Exception as e:  # GatewayError
            return rpc_error(None, -32001, getattr(e, "message", "unauthorized"), getattr(e, "status", 401), hdr)
        raw = await request.body()
        if len(raw) > gw.max_body:
            return rpc_error(None, -32600, "body ใหญ่เกินกำหนด", 413, hdr)
        try:
            body = json.loads(raw)
        except ValueError:
            return rpc_error(None, -32700, "body ต้องเป็น JSON", 400, hdr)
        if not isinstance(body, dict):
            return rpc_error(None, -32600, "ไม่รองรับ JSON-RPC แบบ batch", 400, hdr)
        mid, method, params = body.get("id"), body.get("method"), body.get("params") or {}
        sid = request.headers.get("x-session-id")
        kid = key.get("id") or 0

        # classification: confidential data may only reach tools hosted inside
        level = key.get("classification") or gw.level_default
        asked = request.headers.get("x-data-classification", "").strip().lower()
        if asked in gw.levels and gw.levels.index(asked) > gw.levels.index(level):
            level = asked
        strict = gw.levels.index(level) >= gw.levels.index(gw.local_from)

        if method != "tools/call":
            try:
                status, msg, out = await self.forward(name, body, request, rid, tp)
            except httpx.HTTPError:
                return rpc_error(mid, -32002, "ติดต่อ MCP server ไม่ได้", 502, hdr)
            if method == "tools/list" and msg and isinstance(msg.get("result"), dict):
                tools = msg["result"].get("tools") or []
                self.schemas[name] = {t["name"]: t.get("inputSchema") or {} for t in tools if "name" in t}
                self.schemas_at[name] = time.time()
                # a key only sees the tools it may call
                msg["result"]["tools"] = [t for t in tools if self.allowed(key, name, t.get("name", ""))]
            if msg is None:
                return Response(status_code=status if status in (200, 202, 204) else 502, headers={**hdr, **out})
            return JSONResponse(msg, status_code=200 if status < 400 else status, headers={**hdr, **out})

        tool, args = str(params.get("name") or ""), params.get("arguments")
        args = args if isinstance(args, dict) else {}
        args_json = json.dumps(args, ensure_ascii=False, sort_keys=True)
        row = {"ts": time.time(), "request_id": rid, "trace_id": trace, "key_id": key.get("id"), "key_name": key.get("name"),
               "session_id": sid, "server": name, "tool": tool, "args_hash": hashlib.sha256(args_json.encode()).hexdigest()[:16],
               "args_bytes": len(args_json.encode())}
        t0 = time.monotonic()

        async def done(status, error=None, resp=None, result_bytes=None):
            row.update(status=status, error=error, duration_ms=round((time.monotonic() - t0) * 1000, 1), result_bytes=result_bytes)
            log.info(json.dumps({"mcp": True, **{k: v for k, v in row.items() if v is not None}}, ensure_ascii=False))
            await asyncio.to_thread(gw.store.log_tool_call, row)
            return resp

        def refuse(text):  # a refusal the agent can read and react to, rather than a transport error
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text": text}]}},
                                headers=hdr)

        if not self.allowed(key, name, tool):
            return await done("denied", "tool_not_allowed", rpc_error(mid, -32001, f"key นี้ไม่มีสิทธิ์ใช้ tool '{name}.{tool}'", 403, hdr))
        if strict and self.location(name) != "local":
            return await done("denied", "classification_violation",
                              rpc_error(mid, -32001, f"ข้อมูลระดับ '{level}' ห้ามส่งไป MCP server ภายนอก", 403, hdr))
        try:
            schemas = await self.tool_schemas(name, request, rid, tp)
        except httpx.HTTPError:
            return await done("error", "mcp_unavailable", rpc_error(mid, -32002, "ติดต่อ MCP server ไม่ได้", 502, hdr))
        if tool not in schemas:
            return await done("invalid", "unknown_tool", rpc_error(mid, -32602, f"ไม่มี tool ชื่อ '{tool}' ใน server '{name}'", 200, hdr))
        if gw.a_mode != "off" and schemas[tool]:
            v = jsonschema.Draft202012Validator(schemas[tool])
            errs = list(v.iter_errors(args))
            if errs:
                fixed, changed = A.coerce(args, schemas[tool])
                if changed and not list(v.iter_errors(fixed)):
                    args = body["params"]["arguments"] = fixed
                else:
                    e = errs[0]
                    return await done("invalid", "schema", rpc_error(
                        mid, -32602, f"arguments ไม่ตรง schema: {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"[:300], 200, hdr))
        if sid:
            why = await asyncio.to_thread(gw.store.session_step, kid, key.get("name"), sid, gw.a_session["max_steps"],
                                          gw.a_session["max_total_tokens"], gw.a_session["max_seconds"])
            if not why and gw.a_loop and await asyncio.to_thread(gw.store.session_tools, kid, sid,
                                                                 [A.signature(f"{name}.{tool}", args_json)], gw.a_loop):
                why = "loop"
            if why:
                return await done("loop" if why == "loop" else "denied", why, refuse(
                    f"session นี้ถูกหยุด ({'agent วนเรียก tool เดิมซ้ำ' if why == 'loop' else why})"))
        pats = (self.servers[name].get("approval_tools") or []) + gw.a_approval_tools
        if any(fnmatch.fnmatchcase(tool, p) or fnmatch.fnmatchcase(f"{name}.{tool}", p) for p in pats):
            try:
                status, reason = await gw.await_approval(key, sid, rid, f"mcp:{name}",
                                                         [{"name": f"{name}.{tool}", "arguments": args_json}], request.is_disconnected)
            except Exception:  # the caller left while waiting
                return await done("cancelled", "client_disconnected", Response(status_code=499))
            if status != "approved":
                why = {"rejected": "ผู้อนุมัติปฏิเสธ", "expired": "หมดเวลารออนุมัติ"}.get(status, status)
                return await done("rejected", status, refuse(f"ไม่ได้เรียก tool {name}.{tool}: {why}" + (f" ({reason})" if reason else "")))
        try:
            status, msg, out = await self.forward(name, body, request, rid, tp)
        except httpx.HTTPError as e:
            return await done("error", type(e).__name__, rpc_error(mid, -32002, "ติดต่อ MCP server ไม่ได้", 502, hdr))
        if msg is None:
            return await done("error", f"http_{status}", rpc_error(mid, -32002, f"MCP server ตอบผิดรูปแบบ (HTTP {status})", 502, hdr))
        size = len(json.dumps(msg.get("result", ""), ensure_ascii=False).encode())
        if "error" in msg:
            st, err = "error", str((msg["error"] or {}).get("code"))
        elif (msg.get("result") or {}).get("isError"):
            st, err = "tool_error", None
        else:
            st, err = "ok", None
        return await done(st, err, JSONResponse(msg, headers={**hdr, **out}), size)
