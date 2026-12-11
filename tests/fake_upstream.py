"""Fake upstream for chaos tests. Behaviour is selected by the model name."""
import asyncio
import json

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

STATE = {"started": 0, "cancelled": 0, "last_request_id": None, "last_auth": None, "last_traceparent": None,
         "last_body": None, "last_headers": None, "expect_key": None, "rejected": 0,
         "flaky_fail": 0, "flaky_status": 503, "flaky_calls": 0, "hold": 1.5, "sick": False, "models": [],
         "tool_call": {"name": "get_weather", "arguments": "{}"}, "notifications": [], "mcp_calls": [], "mcp_sse": False,
         "oidc_email": "boss@example.com", "oidc_codes": {}, "oidc_bad_sig": False, "embed_calls": 0, "last_form": None}
LEAK = "your key is sk-abcdefghijklmnopqrstuvwxyz012345 and upstream-secret-key, AWS AKIAIOSFODNN7EXAMPLE done"
def _png(w=1, h=1, color=(200, 30, 30)):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, "PNG")
    return b.getvalue()


PNG = _png()
BIG_PNG = _png(400, 200)


def chunk(text=None, finish=None):
    return "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": "REAL-MODEL-NAME",
                                  "choices": [{"index": 0, "delta": {"content": text} if text else {},
                                               "finish_reason": finish}]}) + "\n\n"


async def chat(request):
    body = await request.json()
    mode = body["model"]
    STATE.update(last_request_id=request.headers.get("x-request-id"), last_auth=request.headers.get("authorization"),
                 last_traceparent=request.headers.get("traceparent"))
    STATE.update(last_body=body, last_headers=dict(request.headers))
    if STATE["expect_key"] and request.headers.get("authorization") != "Bearer " + STATE["expect_key"]:
        STATE["rejected"] += 1
        return JSONResponse({"error": {"message": "bad key"}}, status_code=401)
    STATE["started"] += 1
    STATE["models"] = (STATE["models"] + [mode])[-20:]
    if mode == "flaky":  # fails a set number of times, then behaves
        STATE["flaky_calls"] += 1
        if STATE["flaky_fail"] > 0:
            STATE["flaky_fail"] -= 1
            return JSONResponse({"error": {"message": "temporarily broken"}}, status_code=STATE["flaky_status"])
        mode = "ok"
    if mode == "hold":  # slow but successful
        for _ in range(int(STATE["hold"] * 20)):
            await asyncio.sleep(0.05)
            if await request.is_disconnected():
                STATE["cancelled"] += 1
                break
        mode = "ok"
    reply = None
    if mode == "echo":  # says back the last message, like a model quoting its prompt
        c = body["messages"][-1]["content"]
        reply = "ตอบกลับ: " + (c if isinstance(c, str) else json.dumps(c))
    elif mode == "leak":
        reply = LEAK
    elif mode in ("toolecho", "tool"):
        reply = ""
    if reply is not None:
        tool = [{"index": 0, "id": "call_1", "type": "function", "function": {
            "name": "send_email", "arguments": json.dumps({"to": body["messages"][-1]["content"]})}}] if mode == "toolecho" else None
        if mode == "tool":  # the model asks for whatever tool call the test configured
            tool = [{"index": 0, "id": "call_1", "type": "function", "function": dict(STATE["tool_call"])}]
        if not body.get("stream"):
            msg = {"role": "assistant", "content": reply or None}
            if tool:
                msg["tool_calls"] = tool
            return JSONResponse({"id": "c1", "object": "chat.completion", "model": "REAL-MODEL-NAME",
                                 "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tool else "stop"}],
                                 "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})

        async def pieces():
            yield chunk()
            if tool:
                args = tool[0]["function"]["arguments"]
                for i in range(0, len(args), 3):
                    t = {"index": 0, "function": {"arguments": args[i:i + 3]}}
                    if i == 0:
                        t.update(id="call_1", type="function"); t["function"]["name"] = tool[0]["function"]["name"]
                    yield "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "model": "REAL-MODEL-NAME",
                                                 "choices": [{"index": 0, "delta": {"tool_calls": [t]}, "finish_reason": None}]}) + "\n\n"
            for i in range(0, len(reply), 3):  # tiny chunks: every pattern is split across several
                yield chunk(reply[i:i + 3])
            yield chunk(None, "tool_calls" if tool else "stop")
            yield "data: [DONE]\n\n"
        return StreamingResponse(pieces(), media_type="text/event-stream")
    if mode == "e500":
        return JSONResponse({"error": {"message": "boom at http://secret-internal-host:9999"}}, status_code=500)
    if not body.get("stream"):
        if mode in ("stall", "long"):
            try:
                for _ in range(600):
                    await asyncio.sleep(0.1)
                    if await request.is_disconnected():
                        STATE["cancelled"] += 1
                        break
            except asyncio.CancelledError:
                STATE["cancelled"] += 1
                raise
        return JSONResponse({"id": "c1", "object": "chat.completion", "model": "REAL-MODEL-NAME",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                          "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})

    async def gen():
        try:
            yield chunk()  # role-only first chunk, like a real server
            if mode == "slow-first":
                await asyncio.sleep(2.5)
            if mode == "stall":
                await asyncio.sleep(60)
            yield chunk("hello")
            if mode == "idle":
                await asyncio.sleep(60)
            if mode == "die":
                raise RuntimeError("upstream crashed mid-stream")
            if mode == "long":
                for i in range(300):
                    await asyncio.sleep(0.2)
                    yield chunk(f" {i}")
            yield chunk(" world", "stop")
            yield "data: " + json.dumps({"id": "c1", "model": "REAL-MODEL-NAME", "choices": [],
                                         "usage": {"prompt_tokens": 3, "completion_tokens": 2}}) + "\n\n"
            yield "data: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            STATE["cancelled"] += 1
            raise

    return StreamingResponse(gen(), media_type="text/event-stream")


async def state(_):
    return JSONResponse(STATE)


async def setkey(request):
    STATE["expect_key"] = (await request.json()).get("key")
    return JSONResponse({})


async def setstate(request):
    STATE.update(await request.json())
    return JSONResponse({})


async def health_b(_):
    return JSONResponse({}, status_code=500 if STATE["sick"] else 200)


MCP_TOOLS = [
    {"name": "add", "description": "add two integers", "inputSchema": {
        "type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"],
        "additionalProperties": False}},
    {"name": "delete_file", "description": "delete a file", "inputSchema": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "echo", "description": "echo", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
]


async def mcp(request):
    """A minimal MCP server (Streamable HTTP): initialize, tools/list, tools/call."""
    m = await request.json()
    method, mid, p = m.get("method"), m.get("id"), m.get("params") or {}
    if mid is None:
        return Response(status_code=202)
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": MCP_TOOLS}
    elif method == "tools/call":
        STATE["mcp_calls"] = (STATE["mcp_calls"] + [{"name": p.get("name"), "arguments": p.get("arguments"),
                                                     "request_id": request.headers.get("x-request-id"),
                                                     "auth": request.headers.get("authorization")}])[-50:]
        a = p.get("arguments") or {}
        if p.get("name") == "add":
            result = {"content": [{"type": "text", "text": str(a["a"] + a["b"])}]}
        elif p.get("name") == "delete_file":
            result = {"content": [{"type": "text", "text": "deleted " + a["path"]}]}
        else:
            result = {"content": [{"type": "text", "text": a.get("text", "")}], "isError": a.get("text") == "fail"}
    else:
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}})
    msg = {"jsonrpc": "2.0", "id": mid, "result": result}
    if STATE["mcp_sse"]:
        return Response("event: message\ndata: " + json.dumps(msg) + "\n\n", media_type="text/event-stream",
                        headers={"Mcp-Session-Id": "sess-1"})
    return JSONResponse(msg, headers={"Mcp-Session-Id": "sess-1"})


async def notified(request):
    STATE["notifications"] = (STATE["notifications"] + [{"path": request.url.path, "auth": request.headers.get("authorization"),
                                                         "body": await request.json()}])[-50:]
    return JSONResponse({})


# ---- phase 9 fakes: embeddings, rerank, speech, and an OpenID Connect provider -------------------
def _vec(text, dim=96):
    """Character-bigram hashing: similar wording gives a high cosine, a different topic a low one."""
    import hashlib
    import math
    v = [0.0] * dim
    t = " ".join(text.split())
    for a, b in zip(t, t[1:]):
        v[int(hashlib.md5((a + b).encode()).hexdigest(), 16) % dim] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


async def embeddings(request):
    body = await request.json()
    STATE["embed_calls"] += 1
    STATE.update(last_body=body, last_auth=request.headers.get("authorization"))
    texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
    return JSONResponse({"object": "list", "model": "REAL-EMBED-MODEL", "data": [
        {"object": "embedding", "index": i, "embedding": _vec(t)} for i, t in enumerate(texts)],
        "usage": {"prompt_tokens": sum(len(t) for t in texts), "total_tokens": sum(len(t) for t in texts)}})


async def rerank(request):
    body = await request.json()
    STATE.update(last_body=body)
    docs = body["documents"]
    order = sorted(range(len(docs)), key=lambda i: -sum(w in docs[i] for w in body["query"].split()))
    return JSONResponse({"model": "REAL-RERANK-MODEL", "results": [{"index": i, "relevance_score": 1.0 - n * 0.1} for n, i in enumerate(order)],
                         "usage": {"total_tokens": 7}})


async def transcribe(request):
    form = await request.form()
    blob = await form["file"].read()
    STATE["last_form"] = {"model": form.get("model"), "language": form.get("language"), "filename": form["file"].filename, "bytes": len(blob)}
    return JSONResponse({"text": f"ถอดเสียง {len(blob)} bytes"})


async def speech(request):
    body = await request.json()
    STATE.update(last_body=body)
    return Response(b"RIFF" + body["input"].encode()[:16], media_type="audio/wav")


def _oidc_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    if "key" not in _OIDC:
        _OIDC["key"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        _OIDC["other"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return _OIDC["key"]


_OIDC = {}
ISS = "http://127.0.0.1:18100/oidc"


async def oidc_meta(_):
    return JSONResponse({"issuer": ISS, "authorization_endpoint": ISS + "/authorize", "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/jwks"})


async def oidc_jwks(_):
    import jwt
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_oidc_key().public_key()))
    return JSONResponse({"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]})


async def oidc_authorize(request):
    q = request.query_params  # a real provider shows a login page here; the fake signs the configured user in at once
    code = "code-" + q["state"][:8]
    STATE["oidc_codes"][code] = {"nonce": q["nonce"], "challenge": q["code_challenge"], "client_id": q["client_id"]}
    return Response(status_code=302, headers={"Location": f"{q['redirect_uri']}?code={code}&state={q['state']}"})


async def oidc_token(request):
    import base64
    import hashlib
    import time
    import jwt
    form = await request.form()
    c = STATE["oidc_codes"].pop(form.get("code"), None)
    ok = c and form.get("client_secret") == "s3cret" and \
        base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode() == c["challenge"]
    if not ok:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    _oidc_key()
    claims = {"iss": ISS, "aud": c["client_id"], "sub": "u1", "email": STATE["oidc_email"], "email_verified": True,
              "nonce": c["nonce"], "iat": int(time.time()), "exp": int(time.time()) + 300}
    tok = jwt.encode(claims, _OIDC["other" if STATE["oidc_bad_sig"] else "key"], algorithm="RS256", headers={"kid": "k1"})
    return JSONResponse({"access_token": "at", "token_type": "Bearer", "id_token": tok})


async def big_img(_):
    return Response(BIG_PNG, media_type="image/png")


async def img(_):
    return Response(PNG, media_type="image/png")


async def redir(_):
    return Response(status_code=302, headers={"Location": "http://127.0.0.1:18100/img.png"})


async def notimg(_):
    return Response("<html>internal admin page</html>", media_type="text/html")


async def health(_):
    return JSONResponse({})


app = Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"]), Route("/state", state),
                        Route("/setkey", setkey, methods=["POST"]),
                        Route("/set", setstate, methods=["POST"]),
                        Route("/v1/embeddings", embeddings, methods=["POST"]), Route("/v1/rerank", rerank, methods=["POST"]),
                        Route("/v1/audio/transcriptions", transcribe, methods=["POST"]), Route("/v1/audio/speech", speech, methods=["POST"]),
                        Route("/oidc/.well-known/openid-configuration", oidc_meta), Route("/oidc/jwks", oidc_jwks),
                        Route("/oidc/authorize", oidc_authorize), Route("/oidc/token", oidc_token, methods=["POST"]),
                        Route("/big.png", big_img), Route("/mcp", mcp, methods=["POST"]),
                        Route("/slack", notified, methods=["POST"]), Route("/line/v2/bot/message/push", notified, methods=["POST"]), Route("/healthB", health_b), Route("/img.png", img), Route("/redir", redir),
                        Route("/page", notimg), Route("/health", health)])
