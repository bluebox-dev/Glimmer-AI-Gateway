"""The non-chat endpoints: embeddings, rerank, speech-to-text, text-to-speech.

They go through the same door as chat - key, model permission, classification, rate limit and quota,
breaker and queue per upstream, request log, cost - but need no streaming or guardrail rewriting.
A model serves one of these when its config entry has `kind: embedding | rerank | stt | tts`."""
import asyncio
import json
import secrets
import time
import uuid

import httpx
from starlette.responses import JSONResponse, Response

from . import config as config_mod
from .proxy import BREAKER_FAIL, RETRY_SAME, GatewayError, error_body
from .resilience import ClientGone, QueueFull, QueueTimeout

KINDS = {"/v1/embeddings": "embedding", "/v1/rerank": "rerank", "/v1/audio/transcriptions": "stt", "/v1/audio/speech": "tts"}


async def handle(gw, request, endpoint: str):
    mono0, rid, trace = time.monotonic(), "req_" + uuid.uuid4().hex, secrets.token_hex(16)
    tp = f"00-{trace}-{secrets.token_hex(8)}-01"
    rec = {"id": rid, "trace_id": trace, "ts": time.time(), "endpoint": endpoint, "stream": 0, "heartbeats": 0, "cancelled": 0,
           "tool_calls": 0, "guard": {}, "client_ip": request.client.host if request.client else None}
    try:
        return await _run(gw, request, endpoint, rec, rid, tp, mono0)
    except GatewayError as e:
        rec.update(status=e.status, error_type=e.code, error_msg=e.message[:500])
        await gw.finish(rec, mono0)
        return JSONResponse(error_body(e.message, e.code, e.type, e.param), status_code=e.status,
                            headers={"X-Request-ID": rid, "traceparent": tp, **e.headers})


async def _run(gw, request, endpoint, rec, rid, tp, mono0):
    kind = KINDS[endpoint]
    key = gw.authenticate(request)
    rec.update(key_id=key["id"], key_name=key["name"], team=key.get("team"))
    files = None
    if kind == "stt":  # multipart upload: the audio file plus form fields
        cl = request.headers.get("content-length", "")
        if cl.isdigit() and int(cl) > gw.max_upload:
            raise GatewayError(413, f"ไฟล์ใหญ่เกินกำหนด ({gw.max_upload} bytes)", "request_too_large")
        try:
            form = await request.form(max_part_size=gw.max_upload)
        except Exception:  # noqa: BLE001
            raise GatewayError(400, "body ต้องเป็น multipart/form-data", "invalid_form") from None
        f = form.get("file")
        if f is None or not hasattr(f, "read"):
            raise GatewayError(400, "ต้องแนบไฟล์เสียงในช่อง file", "missing_file", param="file")
        blob = await f.read()
        if len(blob) > gw.max_upload:
            raise GatewayError(413, f"ไฟล์ใหญ่เกินกำหนด ({gw.max_upload} bytes)", "request_too_large")
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        files, size = {"file": (f.filename or "audio", blob, f.content_type or "application/octet-stream")}, len(blob)
    else:
        raw = await gw.read_body(request)
        try:
            payload = json.loads(raw)
            assert isinstance(payload, dict)
        except Exception:  # noqa: BLE001
            raise GatewayError(400, "body ต้องเป็น JSON object", "invalid_json") from None
        size = len(raw)
    alias = payload.get("model")
    route = gw.models.get(alias) if isinstance(alias, str) else None
    if not route or route.get("cascade"):
        raise GatewayError(404, f"ไม่มีโมเดลชื่อ '{alias}'", "model_not_found", param="model")
    if route.get("kind", "chat") != kind:
        raise GatewayError(400, f"โมเดล '{alias}' ใช้กับ endpoint นี้ไม่ได้ (เป็นโมเดลชนิด {route.get('kind', 'chat')})",
                           "model_kind_mismatch", param="model")
    rec.update(model=alias, _price_alias=alias)
    if route.get("status", "active") == "disabled":
        raise GatewayError(410, f"โมเดล '{alias}' ถูกปิดใช้งานแล้ว", "model_disabled", param="model")
    if not config_mod.allowed(key, alias, gw.models.get(alias)):
        raise GatewayError(403, f"key นี้ไม่มีสิทธิ์ใช้โมเดล '{alias}'", "model_not_allowed", "permission_error", "model")
    level = key.get("classification") or gw.level_default
    asked = request.headers.get("x-data-classification", "").strip().lower()
    if asked:
        if asked not in gw.levels:
            raise GatewayError(400, f"X-Data-Classification ต้องเป็นหนึ่งใน: {', '.join(gw.levels)}", "invalid_classification")
        if gw.levels.index(asked) > gw.levels.index(level):
            level = asked
    rec["classification"] = level
    strict = gw.levels.index(level) >= gw.levels.index(gw.local_from)
    cands = [c for c in gw.candidates(alias) if not strict or c["where"] == "local"]
    if not cands:
        raise GatewayError(403, f"ข้อมูลระดับ '{level}' ต้องส่งไปโมเดลในเครื่องเท่านั้น", "classification_violation", "permission_error", "model")
    decision = gw.policies.evaluate({"key": key.get("name"), "team": key.get("team"), "model": alias, "classification": level,
                                     "endpoint": endpoint, "tools": [], "ip": rec["client_ip"]})
    if decision["effect"] == "deny":
        raise GatewayError(403, decision["message"] or f"นโยบาย '{decision['rule']}' ไม่อนุญาตคำขอนี้", "policy_denied",
                           "permission_error", headers={"X-Policy": decision["rule"]})
    verdict = await asyncio.to_thread(gw.quota.check, key, size // 3)
    rl = {}
    if verdict:
        code, message, rl = verdict
        if code:
            raise GatewayError(429, message, code, "insufficient_quota" if code != "rate_limit_exceeded" else "rate_limit_error", headers=rl)
    out_headers = {"X-Request-ID": rid, "traceparent": tp, "X-Data-Classification": level, **rl}
    last_err, attempts = None, 0
    for c in cands:
        up, br = c["upstream"], gw.breakers[c["upstream"]]
        if not gw.available(up):
            continue
        try:
            waited = await gw.limiters[up].acquire(gw.queue_timeout[up], request.is_disconnected)
        except QueueFull:
            last_err = GatewayError(429, "ระบบมีคำขอรอคิวเต็มแล้ว ลองใหม่ภายหลัง", "queue_full", "rate_limit_error", headers={"Retry-After": "2"})
            continue
        except QueueTimeout:
            last_err = GatewayError(503, "รอคิวนานเกินไป ระบบกำลังรับงานเต็มกำลัง", "queue_timeout", "server_error", headers={"Retry-After": "5"})
            continue
        except ClientGone:
            rec.update(status=499, cancelled=1, error_type="client_disconnected")
            await gw.finish(rec, mono0)
            return Response(status_code=499)
        rec["queue_ms"] = round(rec.get("queue_ms", 0) + waited * 1000, 1)
        try:
            for n in range(gw.retry_max):
                if not br.allow():
                    break
                attempts += 1
                rec.update(upstream=up, target=c["target"], attempts=attempts, fallback=int(not c["primary"]))
                h = gw.upstream_headers(up, rid, tp)
                try:
                    try:
                        if files:
                            h.pop("Content-Type")
                            r = await gw.clients[up].post(endpoint, data={**payload, "model": c["target"]}, files=files, headers=h, timeout=gw.t["total"])
                        else:
                            r = await gw.clients[up].post(endpoint, json={**payload, "model": c["target"]}, headers=h, timeout=gw.t["total"])
                    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                        raise GatewayError(502, "ติดต่อ upstream ไม่ได้", "upstream_unavailable", "server_error") from None
                    except httpx.TimeoutException:
                        raise GatewayError(504, f"เกินเวลารวม {gw.t['total']} วินาที", "total_timeout", "server_error") from None
                    except httpx.HTTPError:
                        raise GatewayError(502, "การเชื่อมต่อกับ upstream ขาดระหว่างทาง", "upstream_error", "server_error") from None
                    if r.status_code != 200:
                        raise gw.upstream_error(r.status_code, r.text, c["target"], alias)
                    br.success()
                    ctype = r.headers.get("content-type", "application/json")
                    if ctype.startswith("application/json"):
                        obj = r.json()
                        if isinstance(obj, dict):
                            if "model" in obj:
                                obj["model"] = alias  # the real model name stays hidden here too
                            usage = obj.get("usage") or {}
                            rec.update(prompt_tokens=usage.get("prompt_tokens") or usage.get("total_tokens"), completion_tokens=usage.get("completion_tokens"))
                        rec["status"] = 200
                        await gw.finish(rec, mono0)
                        return JSONResponse(obj, headers=out_headers)
                    rec["status"] = 200  # audio or plain text: passed through as is
                    await gw.finish(rec, mono0)
                    return Response(r.content, media_type=ctype, headers=out_headers)
                except GatewayError as e:
                    last_err = e
                    if e.code in BREAKER_FAIL:
                        br.failure(e.code)
                    elif e.code != "upstream_overloaded":
                        br.success()
                    if e.code not in RETRY_SAME:
                        raise
                    if n + 1 < gw.retry_max:
                        await asyncio.sleep(min(gw.backoff * 2 ** n, gw.backoff_max))
        finally:
            gw.limiters[up].release()
    if last_err is None and gw.loading(alias):
        raise GatewayError(503, f"โมเดล '{alias}' กำลังโหลดขึ้นการ์ดจอ ใช้ได้ในอีกสักครู่", "model_loading", "server_error", headers={"Retry-After": "15"})
    if last_err is None:
        raise GatewayError(503, f"โมเดล '{alias}' ใช้งานไม่ได้ชั่วคราว: ปลายทางทั้งหมดไม่พร้อม", "service_degraded", "server_error",
                           headers={"Retry-After": "10", "X-Gateway-Degraded": "1"})
    raise last_err
