"""The Anthropic Messages API (POST /v1/messages), for Claude Code, Claude Desktop and the Anthropic SDKs.

The models behind the gateway speak the OpenAI chat format, so a request is translated on the way in and the
answer on the way out. In between it goes through exactly the same pipeline as /v1/chat/completions - key,
model permission, classification, policies, guardrails, rate limit and quota, request log, conversation log -
so nothing can be reached through this door that is closed at the other one."""
import asyncio
import fnmatch
import json
import uuid

from starlette.responses import JSONResponse, Response, StreamingResponse

from . import config as config_mod
from .proxy import GatewayError

CHAT = "/v1/chat/completions"
ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error",
               409: "invalid_request_error", 410: "not_found_error", 413: "request_too_large", 422: "invalid_request_error",
               429: "rate_limit_error", 503: "overloaded_error", 529: "overloaded_error"}
STOP = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "function_call": "tool_use",
        "content_filter": "refusal"}


class Bad(Exception):
    """The request is not a valid Messages API request."""


def resolve_model(gw, name):
    """Apps built for Claude ask for Claude model names; anthropic.model_map says which local model answers.
    A name the gateway serves is always used as it is."""
    if not isinstance(name, str) or name in gw.models:
        return name
    rules = ((gw.cfg.get("anthropic") or {}).get("model_map") or {}).items()
    for pattern, alias in sorted(rules, key=lambda kv: -len(str(kv[0]))):  # the most specific pattern wins
        if fnmatch.fnmatchcase(name.lower(), str(pattern).lower()):
            return alias
    return name


def _text(content) -> str:
    """The text of a content value: a string, or a list of blocks."""
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            out.append(b["text"])
    return "\n".join(out)


def _image(block):
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    if src.get("type") == "base64" and isinstance(src.get("data"), str):
        return {"type": "image_url", "image_url": {"url": f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"}}
    if src.get("type") == "url" and isinstance(src.get("url"), str):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    raise Bad("รูปภาพต้องมี source แบบ base64 หรือ url")


def _document(block) -> str:
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    if src.get("type") == "text" and isinstance(src.get("data"), str):
        return src["data"]
    if src.get("type") == "content":
        return _text(src.get("content"))
    raise Bad("รองรับเอกสารแนบเฉพาะแบบข้อความ (source.type = text) ยังไม่รองรับ PDF")


def to_chat(body: dict, alias: str, cap: int | None = None) -> dict:
    """An Anthropic Messages request as an OpenAI chat completion request."""
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        raise Bad("ต้องมี messages อย่างน้อย 1 ข้อความ")
    out = []
    system = body.get("system")
    if isinstance(system, list):  # Claude Code puts a billing line first: it means nothing to a local model
        system = "\n\n".join(b["text"] for b in system if isinstance(b, dict) and isinstance(b.get("text"), str)
                             and not b["text"].startswith("x-anthropic-billing-header"))
    if isinstance(system, str) and system.strip():
        out.append({"role": "system", "content": system})
    for m in body["messages"]:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "system", "developer"):
            raise Bad(f"messages[].role ต้องเป็น user, assistant หรือ system (ได้รับ '{m.get('role') if isinstance(m, dict) else m}')")
        role, content = m["role"], m.get("content")
        if role in ("system", "developer"):
            # Claude Code puts instructions between turns as system messages. A local model's chat template
            # takes one system prompt, at the start: before any turn it joins that prompt, later it is a marked user turn.
            text = _text(content).strip()
            if not text:
                continue
            if all(x["role"] == "system" for x in out):
                if out:
                    out[0]["content"] += "\n\n" + text
                else:
                    out.append({"role": "system", "content": text})
            else:
                out.append({"role": "user", "content": f"<system>\n{text}\n</system>"})
            continue
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            raise Bad("messages[].content ต้องเป็นข้อความหรือรายการ content block")
        parts, calls, results, extra = [], [], [], []
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                if b.get("text"):
                    parts.append({"type": "text", "text": str(b["text"])})
            elif t == "image":
                parts.append(_image(b))
            elif t == "document":
                parts.append({"type": "text", "text": _document(b)})
            elif t == "tool_use" and role == "assistant":
                calls.append({"id": str(b.get("id") or "toolu_" + uuid.uuid4().hex[:24]), "type": "function",
                              "function": {"name": str(b.get("name") or ""),
                                           "arguments": json.dumps(b.get("input") if b.get("input") is not None else {}, ensure_ascii=False)}})
            elif t == "tool_result" and role == "user":
                c = b.get("content")
                text = _text(c)
                for x in c if isinstance(c, list) else []:
                    if isinstance(x, dict) and x.get("type") == "image":  # a tool message carries text only
                        extra.append(_image(x))
                if b.get("is_error"):
                    text = "[tool error] " + text
                results.append({"role": "tool", "tool_call_id": str(b.get("tool_use_id") or ""), "content": text or "(ไม่มีผลลัพธ์)"})
            # thinking, redacted_thinking, server tool blocks: nothing a local model can use
        if role == "assistant":
            msg = {"role": "assistant", "content": "".join(p["text"] for p in parts if p["type"] == "text") or None}
            if calls:
                msg["tool_calls"] = calls
            if msg["content"] is not None or calls:
                out.append(msg)
            continue
        out += results  # tool results must come straight after the assistant turn that asked for them
        parts = extra + parts
        if parts:
            only_text = all(p["type"] == "text" for p in parts)
            out.append({"role": "user", "content": "\n".join(p["text"] for p in parts) if only_text else parts})
    merged = []  # templates expect turns to alternate: neighbouring user turns become one
    for x in out:
        prev = merged[-1] if merged else None
        if prev and prev["role"] == x["role"] == "user":
            a, b = ([{"type": "text", "text": c}] if isinstance(c, str) else c for c in (prev["content"], x["content"]))
            both = a + b
            prev["content"] = "\n\n".join(p["text"] for p in both) if all(p["type"] == "text" for p in both) else both
        else:
            merged.append(x)
    out = merged
    payload = {"model": alias, "messages": out}

    mt = body.get("max_tokens")
    if mt is not None:
        if not isinstance(mt, int) or isinstance(mt, bool) or mt < 1:
            raise Bad("max_tokens ต้องเป็นจำนวนเต็มบวก")
        # Apps built for Claude ask for Claude-sized answers; the local model gives as much as it is allowed to.
        payload["max_tokens"] = min(mt, cap) if cap else mt
    for src, dst in (("temperature", "temperature"), ("top_p", "top_p"), ("stop_sequences", "stop")):
        if body.get(src) is not None:
            payload[dst] = body[src]
    if body.get("stream"):
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}

    tools = []
    for tl in body.get("tools") or []:
        if isinstance(tl, dict) and isinstance(tl.get("name"), str) and isinstance(tl.get("input_schema"), dict):
            fn = {"name": tl["name"], "parameters": tl["input_schema"]}
            if tl.get("description"):
                fn["description"] = str(tl["description"])
            tools.append({"type": "function", "function": fn})
        # server tools (web search, code execution...) run at Anthropic: there is nothing here to run them
    choice = body.get("tool_choice") if isinstance(body.get("tool_choice"), dict) else {}
    if tools and choice.get("type") != "none":
        payload["tools"] = tools
        if choice.get("type") == "any":
            payload["tool_choice"] = "required"
        elif choice.get("type") == "tool" and choice.get("name"):
            payload["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
        if choice.get("disable_parallel_tool_use"):
            payload["parallel_tool_calls"] = False
    fmt = ((body.get("output_config") or {}).get("format") if isinstance(body.get("output_config"), dict) else None) \
        or body.get("output_format")
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema" and isinstance(fmt.get("schema"), dict):
        payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "output", "schema": fmt["schema"]}}
    return payload


def wants_thinking(body: dict) -> bool:
    """Thinking is shown only to an app that asked for it, as with Claude: `content[0].text` keeps working otherwise."""
    th = body.get("thinking")
    return isinstance(th, dict) and th.get("type") in ("enabled", "adaptive")


def _usage(u) -> dict:
    u = u if isinstance(u, dict) else {}
    return {"input_tokens": u.get("prompt_tokens") or 0, "output_tokens": u.get("completion_tokens") or 0,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def _tool_input(arguments):
    try:
        v = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except ValueError:
        return {"_raw": arguments}
    return v if isinstance(v, dict) else {"value": v}


def _stop(choice: dict, has_tools: bool):
    """-> (stop_reason, stop_sequence)"""
    fin = choice.get("finish_reason")
    if has_tools and fin in ("stop", "tool_calls", None):
        return "tool_use", None
    if fin == "stop" and isinstance(choice.get("stop_reason"), str):
        return "stop_sequence", choice["stop_reason"]
    return STOP.get(fin, "end_turn"), None


def from_chat(obj: dict, model: str, think: bool) -> dict:
    """An OpenAI chat completion as an Anthropic message."""
    choice = (obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = []
    reasoning = msg.get("reasoning") or msg.get("reasoning_content")
    if think and reasoning:
        content.append({"type": "thinking", "thinking": reasoning, "signature": ""})
    calls = msg.get("tool_calls") or []
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    elif reasoning and not think and not calls and choice.get("finish_reason") == "stop":
        # A reasoning model sometimes writes its whole answer as thinking: better shown than an empty reply.
        content.append({"type": "text", "text": reasoning})
    for tc in calls:
        fn = tc.get("function") or {}
        content.append({"type": "tool_use", "id": tc.get("id") or "toolu_" + uuid.uuid4().hex[:24], "name": fn.get("name") or "",
                        "input": _tool_input(fn.get("arguments"))})
    stop, seq = _stop(choice, bool(calls))
    return {"id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "stop_sequence": seq, "usage": _usage(obj.get("usage"))}


def error_obj(status: int, err, rid: str | None = None) -> dict:
    err = err if isinstance(err, dict) else {"message": str(err)}
    typ = ERROR_TYPES.get(status, "api_error")
    if err.get("type") == "insufficient_quota":
        typ = "billing_error"
    out = {"type": "error", "error": {"type": typ, "message": str(err.get("message") or ""), "code": err.get("code")}}
    if rid:
        out["request_id"] = rid
    return out


def _event(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class StreamTranslator:
    """Turns the gateway's OpenAI chunk stream into Anthropic stream events, one block at a time."""

    def __init__(self, model: str, think: bool):
        self.model, self.think = model, think
        self.buf = b""
        self.index = -1          # index of the last content block opened
        self.open = None         # what the open block is: "thinking" | "text" | ("tool", n)
        self.tools = {}          # tool call index in the chunk stream -> block index
        self.choice = {}
        self.usage = None
        self.done = False
        self.held = []           # thinking the app did not ask to see
        self.said = False        # whether any answer text went out

    def start(self) -> bytes:
        return _event("message_start", {"type": "message_start", "message": {
            "id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant", "model": self.model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": _usage(None)}})

    def _close(self) -> bytes:
        if self.open is None:
            return b""
        self.open = None
        return _event("content_block_stop", {"type": "content_block_stop", "index": self.index})

    def _block(self, kind, block: dict) -> bytes:
        out = self._close()
        self.index += 1
        self.open = kind
        return out + _event("content_block_start", {"type": "content_block_start", "index": self.index, "content_block": block})

    def _delta(self, delta: dict) -> bytes:
        return _event("content_block_delta", {"type": "content_block_delta", "index": self.index, "delta": delta})

    def feed(self, chunk: bytes) -> bytes:
        self.buf += chunk
        out = b""
        while b"\n\n" in self.buf and not self.done:
            raw, self.buf = self.buf.split(b"\n\n", 1)
            out += self._one(raw.decode("utf-8", "replace"))
        return out

    def _one(self, raw: str) -> bytes:
        if raw.startswith(":"):
            return _event("ping", {"type": "ping"})
        data = "\n".join(ln[5:].strip() for ln in raw.split("\n") if ln.startswith("data:"))
        if not data:
            return b""
        if data == "[DONE]":
            return self.finish()
        try:
            obj = json.loads(data)
        except ValueError:
            return b""
        if obj.get("error"):
            self.done = True
            err = obj["error"] if isinstance(obj["error"], dict) else {"message": str(obj["error"])}
            return self._close() + _event("error", {"type": "error", "error": {
                "type": "overloaded_error" if "timeout" in str(err.get("code")) else "api_error",
                "message": str(err.get("message") or ""), "code": err.get("code")}})
        if obj.get("usage"):
            self.usage = obj["usage"]
        out = b""
        for c in obj.get("choices") or []:
            if c.get("index", 0) != 0:
                continue
            d = c.get("delta") or {}
            reasoning = d.get("reasoning") or d.get("reasoning_content")
            if reasoning and self.think:
                if self.open != "thinking":
                    out += self._block("thinking", {"type": "thinking", "thinking": "", "signature": ""})
                out += self._delta({"type": "thinking_delta", "thinking": reasoning})
            elif reasoning:
                self.held.append(reasoning)
            if d.get("content"):
                self.said = True
                if self.open != "text":
                    out += self._block("text", {"type": "text", "text": ""})
                out += self._delta({"type": "text_delta", "text": d["content"]})
            for tc in d.get("tool_calls") or []:
                n, fn = tc.get("index", 0), tc.get("function") or {}
                if n not in self.tools:
                    out += self._block(("tool", n), {"type": "tool_use", "id": tc.get("id") or "toolu_" + uuid.uuid4().hex[:24],
                                                     "name": fn.get("name") or "", "input": {}})
                    self.tools[n] = self.index
                if fn.get("arguments") and self.open == ("tool", n):
                    out += self._delta({"type": "input_json_delta", "partial_json": fn["arguments"]})
            if c.get("finish_reason"):
                self.choice = c
        return out

    def finish(self) -> bytes:
        if self.done:
            return b""
        self.done = True
        stop, seq = _stop(self.choice, bool(self.tools))
        rescue = b""
        if self.held and not self.said and not self.tools and self.choice.get("finish_reason") == "stop":
            # the whole answer was written as thinking: better shown than an empty reply
            rescue = self._block("text", {"type": "text", "text": ""}) + self._delta({"type": "text_delta", "text": "".join(self.held)})
        return rescue + self._close() + _event("message_delta", {
            "type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": seq}, "usage": _usage(self.usage)}) \
            + _event("message_stop", {"type": "message_stop"})


def _headers(resp, rid=None) -> dict:
    h = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-length", "content-type")}
    rid = rid or h.get("x-request-id")
    if rid:
        h["request-id"] = rid
    return h


def _fail(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(error_obj(status, {"message": message, "code": code}), status_code=status)


async def _read(gw, request):
    """-> (key, body dict, the name asked for, the gateway model that answers) or raises GatewayError / Bad."""
    key = gw.authenticate(request)
    raw = await gw.read_body(request)
    try:
        body = json.loads(raw)
        assert isinstance(body, dict)
    except Exception:  # noqa: BLE001
        raise GatewayError(400, "body ต้องเป็น JSON object", "invalid_json") from None
    asked = body.get("model")
    return key, body, asked, resolve_model(gw, asked)


async def messages(gw, request):
    try:
        key, body, asked, alias = await _read(gw, request)
        route = gw.models.get(alias) if isinstance(alias, str) else None
        payload = to_chat(body, alias, (route or {}).get("max_tokens_cap"))
    except GatewayError as e:
        return JSONResponse(error_obj(e.status, {"message": e.message, "code": e.code, "type": e.type}), status_code=e.status,
                            headers=e.headers)
    except Bad as e:
        return _fail(400, str(e), "invalid_request")
    think = wants_thinking(body)
    shown = asked if isinstance(asked, str) else str(alias)
    resp = await gw.handle(request, CHAT, key, pre=(payload, json.dumps(payload, ensure_ascii=False).encode()), label="/v1/messages")
    headers = _headers(resp)
    is_sse = (resp.media_type or "").startswith("text/event-stream")

    if resp.status_code != 200:
        try:
            err = json.loads(resp.body).get("error")
        except Exception:  # noqa: BLE001
            err = {"message": "gateway error"}
        return JSONResponse(error_obj(resp.status_code, err, headers.get("request-id")), status_code=resp.status_code, headers=headers)

    if isinstance(resp, StreamingResponse):
        tr = StreamTranslator(shown, think)

        async def events():
            yield tr.start()
            async for chunk in resp.body_iterator:
                out = tr.feed(chunk if isinstance(chunk, bytes) else chunk.encode())
                if out:
                    yield out
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers, background=resp.background)

    if is_sse:  # an answer that already existed (cache, idempotent replay), delivered in stream form
        tr = StreamTranslator(shown, think)
        return Response(tr.start() + tr.feed(resp.body) + tr.finish(), media_type="text/event-stream", headers=headers)
    try:
        obj = json.loads(resp.body)
    except ValueError:
        return _fail(502, "คำตอบจาก upstream ไม่ใช่ JSON", "upstream_error")
    return JSONResponse(from_chat(obj, shown, think), headers=headers)


async def count_tokens(gw, request):
    """POST /v1/messages/count_tokens: how big a request would be, counted by the model's own tokenizer."""
    try:
        key, body, asked, alias = await _read(gw, request)
        route = gw.models.get(alias) if isinstance(alias, str) else None
        if not route or route.get("kind", "chat") != "chat":
            raise GatewayError(404, f"ไม่มีโมเดลชื่อ '{asked}'", "model_not_found")
        if not config_mod.allowed(key, alias, route):
            raise GatewayError(403, f"key นี้ไม่มีสิทธิ์ใช้โมเดล '{alias}'", "model_not_allowed", "permission_error")
        payload = to_chat(body, alias)
    except GatewayError as e:
        return JSONResponse(error_obj(e.status, {"message": e.message, "code": e.code, "type": e.type}), status_code=e.status,
                            headers=e.headers)
    except Bad as e:
        return _fail(400, str(e), "invalid_request")
    count = None
    cand = next((c for c in gw.candidates(alias, f"{key.get('id')}|count") if gw.available(c["upstream"])), None)
    if cand:
        tk = {"model": cand["target"], "messages": payload["messages"]}
        if payload.get("tools"):
            tk["tools"] = payload["tools"]
        try:
            r = await gw.clients[cand["upstream"]].post("/tokenize", json=tk, timeout=30,
                                                        headers=gw.upstream_headers(cand["upstream"], "req_" + uuid.uuid4().hex, ""))
            count = r.json().get("count") if r.status_code == 200 else None
        except (Exception, asyncio.CancelledError):  # noqa: BLE001
            count = None
    if not isinstance(count, int):  # no tokenizer reachable: a cautious estimate from the size
        count = len(json.dumps(payload, ensure_ascii=False).encode()) // 3
    return JSONResponse({"input_tokens": count})
