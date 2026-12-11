"""ASGI app: OpenAI-compatible API, admin API and the web console."""
import asyncio
import contextlib
import html
import json
import logging
import os
import re
import secrets
import signal
import ssl
import statistics
import subprocess
import time
import urllib.parse
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from . import anthropic as anthropic_mod
from . import config as config_mod
from . import endpoints as endpoints_mod
from . import modelhub
from . import quota as quota_mod
from . import totp as totp_mod
from .proxy import Gateway, GatewayError, error_body

logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
CONFIG = os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml"))
WEB = Path(__file__).resolve().parent.parent / "web"
COOKIE = "gw_session"
VERSION = "1.0.0"
DRAINING = False  # set when this instance has been told to stop: responses then ask clients not to reuse the connection
PLAYGROUND_KEY = {"id": None, "name": "admin-playground"}

cfg = config_mod.load(CONFIG)
_errs = config_mod.validate(cfg)
if _errs:
    raise SystemExit("config ไม่ถูกต้อง:\n  - " + "\n  - ".join(_errs))
gw = Gateway(cfg)
login_failures: dict[str, list[float]] = {}
bg_tasks: list = []
ROOT = Path(__file__).resolve().parent.parent


def actor(request: Request) -> str:
    return request.scope.get("gw_actor") or "admin"


async def audit(request, action: str, target=None, detail=None, who=None):
    """Record an administrative action (who, from where, what)."""
    ip = request.client.host if request is not None and request.client else None
    try:
        await asyncio.to_thread(gw.store.audit_add, who or (actor(request) if request is not None else "system"), ip, action,
                                None if target is None else str(target), None if detail is None else str(detail)[:500])
    except Exception:  # noqa: BLE001
        logging.getLogger("gateway").exception("audit write failed")


# ---- OpenAI-compatible API ----------------------------------------------------
async def chat_completions(request: Request):
    return await gw.handle(request, "/v1/chat/completions")


async def completions(request: Request):
    return await gw.handle(request, "/v1/completions")


async def anthropic_messages(request: Request):
    return await anthropic_mod.messages(gw, request)


async def anthropic_count_tokens(request: Request):
    return await anthropic_mod.count_tokens(gw, request)


async def api_hello(_):
    return Response(status_code=200)  # Claude Code checks that the gateway is there before it starts


async def list_models(request: Request):
    try:
        key = gw.authenticate(request)
    except GatewayError as e:
        return JSONResponse(error_body(e.message, e.code), status_code=e.status)
    data = [  # a key only sees the models it may use; readable by OpenAI clients and by Anthropic clients (type, display_name, created_at)
        {"id": name, "object": "model", "created": 0, "owned_by": "gateway", "type": "model", "display_name": name,
         "created_at": "1970-01-01T00:00:00Z", **({"description": str(m["description"])} if m.get("description") else {}),
         **({"max_input_tokens": m["context_length"]} if m.get("context_length") else {})}
        for name, m in gw.models.items() if config_mod.allowed(key, name, m) and m.get("status", "active") != "disabled"]
    return JSONResponse({"object": "list", "data": data, "has_more": False,
                         "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None})


async def healthz(_):
    return JSONResponse({"status": "ok", "instance": gw.instance.split(":")[0], "version": VERSION})


def main_upstreams(port) -> list:
    """The gateway's upstreams that point at the main model's own port on this machine."""
    from urllib.parse import urlparse
    out = []
    for n, u in gw.cfg["upstreams"].items():
        url = urlparse(u.get("base_url") or "")
        if port and url.port == port and url.hostname in ("127.0.0.1", "localhost", "::1"):
            out.append(n)
    return out


async def park_main(m: dict, park: bool):
    """The main model taken off its card on purpose rests: its names answer 503 model_resting, with no outage alert.
    Started again, it is an ordinary upstream once more."""
    names = set(main_upstreams(m.get("port")))
    if not names:
        return
    row = await asyncio.to_thread(gw.store.q, "SELECT v FROM kv WHERE k='parked_upstreams'")
    try:
        cur = set(json.loads(row[0]["v"])) if row else set()
    except ValueError:
        cur = set()
    cur = (cur | names) if park else (cur - names)
    await asyncio.to_thread(gw.store.x, "INSERT OR REPLACE INTO kv(k,v) VALUES('parked_upstreams',?)", (json.dumps(sorted(cur)),))
    await asyncio.to_thread(gw.read_parked)
    gw.check_degraded()


async def readyz(_):
    """200 while at least one model can be served; says which models are degraded."""
    gw.check_degraded()
    down = sorted(gw.degraded)
    status = "ready" if not down else "degraded" if len(down) < len(gw.models) - len(gw.resting) else "unavailable"
    return JSONResponse({"status": status, "degraded_models": down, "starting_models": sorted(gw.starting), "resting_models": sorted(gw.resting),
                         "upstreams": {n: gw.available(n) for n in gw.health}},
                        status_code=503 if status == "unavailable" else 200)


def resilience_state():
    return {n: {"breaker": b.state, "failures": b.fails, "retry_after": round(b.retry_after(), 1),
                "healthy": gw.hstate[n]["healthy"], "available": gw.available(n),
                "active": gw.limiters[n].active, "queued": gw.limiters[n].queued,
                "max_concurrent": gw.limiters[n].max_concurrent, "max_queue": gw.limiters[n].max_queue,
                "queue_timeout": gw.queue_timeout[n]} for n, b in gw.breakers.items()}


# ---- admin API ----------------------------------------------------------------
READ_ONLY_OK = {"/admin/api/logout", "/admin/api/playground"}  # what a viewer may POST


def admin(fn):
    async def wrapped(request: Request):
        sess = gw.store.session_get(request.cookies.get(COOKIE, ""))
        if not sess:
            return JSONResponse({"error": "ต้องเข้าสู่ระบบ"}, status_code=401)
        if request.method != "GET" and request.headers.get("x-gw-admin") != "1":
            return JSONResponse({"error": "คำขอไม่ถูกต้อง"}, status_code=403)
        if sess["role"] != "admin" and request.method != "GET" and request.url.path not in READ_ONLY_OK:
            return JSONResponse({"error": "บัญชีนี้มีสิทธิ์ดูอย่างเดียว"}, status_code=403)
        request.scope["gw_actor"], request.scope["gw_role"] = sess["user"], sess["role"]
        return await fn(request)
    return wrapped


USERNAME_RE = r"[a-z0-9][a-z0-9._-]{2,39}"


def no_2fa() -> list:
    """Accounts excused from the second step (config `admin.no_2fa`); empty unless someone decided otherwise."""
    return list((cfg.get("admin") or {}).get("no_2fa") or [])


def totp_setup(two, request: Request) -> dict:
    import segno
    out = two.begin("Glimmer Gateway (" + (request.url.hostname or "gateway") + ")")
    out["qr_svg"] = segno.make(out["uri"], error="m").svg_inline(scale=5, border=4, omitsize=True, dark="#000000", light="#ffffff")  # omitsize: a viewBox, so the page can scale it
    return out


async def login(request: Request):
    """Every administrator signs in with a user name, a password and the six digits from an authenticator app.
    The first sign-in of an account answers with a QR code to scan; the code from the app then finishes it."""
    ip = request.client.host if request.client else "?"
    now = time.time()
    fails = [t for t in login_failures.get(ip, []) if now - t < 300]
    if len(fails) >= 5:
        return JSONResponse({"error": "พยายามเข้าสู่ระบบผิดหลายครั้ง รอ 5 นาทีแล้วลองใหม่"}, status_code=429)
    if gw.sso.enabled and gw.sso.cfg.get("disable_password"):
        return JSONResponse({"error": "ปิดการเข้าด้วยรหัสผ่านแล้ว ใช้ SSO"}, status_code=403)
    try:
        body = await request.json()
        user, password, code = str(body.get("username") or "admin").strip().lower()[:40], str(body.get("password", "")), str(body.get("code") or "").strip()
    except Exception:  # noqa: BLE001
        user, password, code = "admin", "", ""

    async def refuse(message, **extra):
        login_failures[ip] = fails + [now]
        await audit(request, "login_failed", who=user if re.fullmatch(USERNAME_RE, user) else "?", detail=extra.pop("why", None))
        return JSONResponse({"error": message, **extra}, status_code=401)

    if request.headers.get("x-gw-admin") != "1" or not await asyncio.to_thread(gw.store.check_admin, user, password):
        return await refuse("ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
    two, recovery = totp_mod.Totp(gw.store, gw.sealer, user), None
    if await asyncio.to_thread(lambda: two.enabled):
        if not code:
            return JSONResponse({"error": "ใส่รหัส 6 หลักจาก Google Authenticator", "totp_required": True}, status_code=401)
        if not await asyncio.to_thread(two.verify, code):
            return await refuse("รหัสยืนยันไม่ถูกต้องหรือถูกใช้ไปแล้ว รอรหัสใหม่แล้วลองอีกครั้ง", totp_required=True, why="รหัสยืนยันไม่ถูกต้อง")
    elif user not in no_2fa():  # first sign-in of this account: enrol the authenticator before anything else
        if not code:
            return JSONResponse({"error": "ตั้งค่า Google Authenticator ก่อนเข้าใช้งานครั้งแรก", "totp_setup": await asyncio.to_thread(totp_setup, two, request)}, status_code=401)
        recovery = await asyncio.to_thread(two.confirm, code)
        if recovery is None:
            return await refuse("รหัสไม่ถูกต้อง สแกน QR แล้วใส่รหัส 6 หลักที่แอปแสดง", totp_setup=await asyncio.to_thread(totp_setup, two, request), why="รหัสตั้งค่าไม่ถูกต้อง")
        await audit(request, "totp_enable", who=user)
    login_failures.pop(ip, None)
    await asyncio.to_thread(gw.store.x, "UPDATE admins SET last_login=? WHERE username=?", (now, user))
    await audit(request, "login", who=user)
    resp = JSONResponse({"ok": True, "user": user, **({"recovery": recovery} if recovery else {})})
    resp.set_cookie(COOKIE, await asyncio.to_thread(gw.store.new_session, 12 * 3600, user), max_age=12 * 3600, httponly=True, samesite="strict",
                    secure=request.url.scheme == "https")
    return resp


def admin_row(r: dict, me: str) -> dict:
    try:
        t = json.loads(r["totp"]) if r["totp"] else {}
    except ValueError:
        t = {}
    status = "disabled" if r["disabled_at"] else "ready" if t.get("enabled") else "exempt" if r["username"] in no_2fa() else "pending"
    return {"username": r["username"], "status": status, "recovery_left": len(t.get("recovery") or []), "enrolled_at": t.get("since"),
            "created_at": r["created_at"], "created_by": r["created_by"], "last_login": r["last_login"], "disabled_at": r["disabled_at"],
            "you": r["username"] == me}


@admin
async def admins(request: Request):
    """The administrators of this console: list, or add one (a first password is returned once)."""
    if request.method == "POST":
        body = await request.json()
        name = str(body.get("username") or "").strip().lower()
        if not re.fullmatch(USERNAME_RE, name):
            return JSONResponse({"error": "ชื่อผู้ใช้ต้องเป็น a-z 0-9 . _ - ยาว 3-40 ตัว และขึ้นต้นด้วยตัวอักษรหรือตัวเลข"}, status_code=400)
        if any(a["username"] == name for a in await asyncio.to_thread(gw.store.list_admins)):
            return JSONResponse({"error": f"มีผู้ดูแลชื่อ '{name}' อยู่แล้ว"}, status_code=409)
        pw = secrets.token_urlsafe(12)
        await asyncio.to_thread(gw.store.set_admin_password, pw, name, actor(request))
        await audit(request, "admin_create", name)
        return JSONResponse({"username": name, "password": pw})
    rows = await asyncio.to_thread(gw.store.list_admins)
    return JSONResponse({"now": time.time(), "admins": [admin_row(r, actor(request)) for r in rows]})


@admin
async def admin_action(request: Request):
    """reset-2fa (back to "waiting for setup"), password (a new one, returned once), disable, enable."""
    name, step, me = request.path_params["name"], request.path_params["step"], actor(request)
    rows = await asyncio.to_thread(gw.store.list_admins)
    row = next((r for r in rows if r["username"] == name), None)
    if not row:
        return JSONResponse({"error": "ไม่พบผู้ดูแลคนนี้"}, status_code=404)
    out = {"ok": True}
    if step == "reset-2fa":
        await asyncio.to_thread(totp_mod.Totp(gw.store, gw.sealer, name).reset)
        await asyncio.to_thread(gw.store.x, "DELETE FROM sessions WHERE user=?", (name,))
    elif step == "password":
        out["password"] = secrets.token_urlsafe(12)
        await asyncio.to_thread(gw.store.set_admin_password, out["password"], name)
    elif step == "disable":
        if name == me:
            return JSONResponse({"error": "ปิดใช้งานบัญชีของตัวเองไม่ได้"}, status_code=400)
        if not any(r["username"] != name and not r["disabled_at"] for r in rows):
            return JSONResponse({"error": "ต้องเหลือผู้ดูแลที่ใช้งานได้อย่างน้อยหนึ่งคน"}, status_code=400)
        await asyncio.to_thread(gw.store.x, "UPDATE admins SET disabled_at=? WHERE username=?", (time.time(), name))
        await asyncio.to_thread(gw.store.x, "DELETE FROM sessions WHERE user=?", (name,))
    elif step == "enable":
        await asyncio.to_thread(gw.store.x, "UPDATE admins SET disabled_at=NULL WHERE username=?", (name,))
    else:
        return JSONResponse({"error": "ไม่รู้จักคำสั่งนี้"}, status_code=404)
    await audit(request, "admin_" + step.replace("-", "_"), name)
    return JSONResponse(out)


@admin
async def logout(request: Request):
    gw.store.end_session(request.cookies.get(COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE)
    return resp


@admin
async def me(request: Request):
    return JSONResponse({"ok": True, "user": request.scope["gw_actor"], "role": request.scope["gw_role"]})


async def auth_info(_):
    """What the login screen needs to know (public)."""
    return JSONResponse({"sso": gw.sso.enabled, "password": not (gw.sso.enabled and gw.sso.cfg.get("disable_password"))})


async def sso_login(_):
    if not gw.sso.enabled:
        return Response(status_code=404)
    try:
        return RedirectResponse(await asyncio.to_thread(gw.sso.begin), status_code=302)
    except Exception as e:  # noqa: BLE001
        return PlainTextResponse(f"ติดต่อผู้ให้บริการ SSO ไม่ได้: {type(e).__name__}", status_code=502)


async def sso_callback(request: Request):
    if not gw.sso.enabled:
        return Response(status_code=404)
    q = request.query_params
    try:
        if q.get("error"):
            raise ValueError(q.get("error_description") or q["error"])
        email, role = await asyncio.to_thread(gw.sso.finish, q.get("code", ""), q.get("state", ""))
    except Exception as e:  # noqa: BLE001
        await audit(request, "login_failed", "sso", str(e), who="?")
        return RedirectResponse("/#sso-error=" + urllib.parse.quote(str(e)[:200]), status_code=302)
    await audit(request, "sso_login", role, who=email)
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(COOKIE, await asyncio.to_thread(gw.store.new_session, 12 * 3600, email, role), max_age=12 * 3600,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return resp


def pct(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def summarize(rows):
    ok = [r for r in rows if r["status"] == 200]
    ttft = [r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    total = [r["total_ms"] for r in ok if r["total_ms"] is not None]
    speeds = []
    for r in ok:
        gen_ms = (r["total_ms"] or 0) - (r["ttft_ms"] or 0)
        if r["completion_tokens"] and gen_ms > 200:
            speeds.append(r["completion_tokens"] / gen_ms * 1000)
    return {"requests": len(rows),
            "errors": sum(1 for r in rows if r["status"] and r["status"] >= 400 and r["status"] != 499),
            "cancelled": sum(1 for r in rows if r["cancelled"]),
            "ttft_p50": pct(ttft, 50), "ttft_p95": pct(ttft, 95),
            "total_p50": pct(total, 50), "total_p95": pct(total, 95),
            "tok_s": round(statistics.mean(speeds), 1) if speeds else None,
            "prompt_tokens": sum(r["prompt_tokens"] or 0 for r in rows),
            "completion_tokens": sum(r["completion_tokens"] or 0 for r in rows)}


def breakdown(rows, field):
    """Where the time goes, per model or per app: queue wait, TTFT, speed, total."""
    groups = {}
    for r in rows:
        groups.setdefault(r[field] or "–", []).append(r)
    out = []
    for name, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ok = [r for r in rs if r["status"] == 200]
        speeds = [r["completion_tokens"] / ((r["total_ms"] or 0) - (r["ttft_ms"] or 0)) * 1000 for r in ok
                  if r["completion_tokens"] and (r["total_ms"] or 0) - (r["ttft_ms"] or 0) > 200]
        out.append({"name": name, "requests": len(rs),
                    "errors": sum(1 for r in rs if r["status"] and r["status"] >= 500),
                    "queue_p50": pct([r["queue_ms"] for r in rs if r["queue_ms"] is not None], 50),
                    "queue_p95": pct([r["queue_ms"] for r in rs if r["queue_ms"] is not None], 95),
                    "ttft_p50": pct([r["ttft_ms"] for r in ok if r["ttft_ms"] is not None], 50),
                    "ttft_p95": pct([r["ttft_ms"] for r in ok if r["ttft_ms"] is not None], 95),
                    "total_p50": pct([r["total_ms"] for r in ok if r["total_ms"] is not None], 50),
                    "total_p95": pct([r["total_ms"] for r in ok if r["total_ms"] is not None], 95),
                    "tok_s": round(statistics.mean(speeds), 1) if speeds else None,
                    "tokens": sum((r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0) for r in rs)})
    return out[:12]


def build_overview():
    now = time.time()
    rows = gw.store.q("""SELECT ts,status,cancelled,ttft_ms,total_ms,queue_ms,prompt_tokens,completion_tokens,model,key_name
                         FROM requests WHERE ts>? ORDER BY ts""", (now - 86400,))
    hour = [r for r in rows if r["ts"] > now - 3600]
    start = int(now // 60) * 60 - 59 * 60
    buckets = [{"t": start + i * 60, "requests": 0, "errors": 0, "tokens": 0} for i in range(60)]
    for r in hour:
        i = int((r["ts"] - start) // 60)
        if 0 <= i < 60:
            buckets[i]["requests"] += 1
            buckets[i]["tokens"] += r["completion_tokens"] or 0
            if r["status"] and r["status"] >= 400 and r["status"] != 499:
                buckets[i]["errors"] += 1
    recent = gw.store.q("SELECT * FROM requests ORDER BY n DESC LIMIT 8")
    for r in recent:
        r["error_msg"] = gw.sealer.unseal_text(r["error_msg"])
    events = gw.store.q("SELECT ts,kind,upstream,detail FROM events ORDER BY n DESC LIMIT 12")
    alerts = gw.store.q("SELECT * FROM alerts WHERE state='firing' ORDER BY ts DESC LIMIT 20")
    gw.check_degraded()
    return {"now": now, "inflight": gw.inflight, "hour": summarize(hour), "day": summarize(rows),
            "series": buckets, "upstreams": gw.health, "recent": recent, "by_model": breakdown(hour, "model"),
            "by_key": breakdown(hour, "key_name"), "alerts": alerts,
            "resilience": resilience_state(), "degraded_models": sorted(gw.degraded), "starting_models": sorted(gw.starting), "resting_models": sorted(gw.resting), "events": events}


@admin
async def overview(_):
    return JSONResponse(await asyncio.to_thread(build_overview))


@admin
async def live(request: Request):
    """Server-sent events: the dashboard updates itself instead of asking."""
    async def gen():
        while not await request.is_disconnected():
            yield "data: " + json.dumps(await asyncio.to_thread(build_overview), ensure_ascii=False) + "\n\n"
            await asyncio.sleep(2)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def metrics(request: Request):
    """Prometheus scrape endpoint. Open to this machine; from elsewhere it needs an admin session or the token."""
    ip = request.client.host if request.client else ""
    tok = (cfg.get("metrics") or {}).get("token")
    if not (ip in ("127.0.0.1", "::1") or gw.store.session_ok(request.cookies.get(COOKIE, ""))
            or (tok and request.headers.get("authorization") == f"Bearer {tok}")):
        return PlainTextResponse("unauthorized\n", status_code=401)
    return PlainTextResponse(gw.metrics.render(gw, gw.instance), media_type="text/plain; version=0.0.4")


@admin
async def alerts_info(_):
    q = gw.store.q
    return JSONResponse({"now": time.time(), "firing": await asyncio.to_thread(q, "SELECT * FROM alerts WHERE state='firing' ORDER BY ts DESC"),
                         "history": await asyncio.to_thread(q, "SELECT * FROM alerts ORDER BY n DESC LIMIT 80"),
                         "config": gw.alerter.cfg, "channels": gw.notifier.names(), "channel_status": gw.notifier.last})


@admin
async def alerts_test(_):
    res = await gw.notifier.send("ทดสอบการแจ้งเตือน", "ข้อความทดสอบจาก Glimmer Gateway — ถ้าเห็นข้อความนี้แสดงว่าช่องทางใช้งานได้")
    return JSONResponse({"results": res})


def key_perms(body: dict):
    """Validate the permission fields of a key. -> (allowed_models, allowed_tools, classification)"""
    out = []
    for f in ("allowed_models", "allowed_tools"):
        v = body.get(f)
        if v is not None:
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{f} ต้องเป็นรายการชื่อ หรือ null (= ทั้งหมด)")
            v = [x.strip() for x in v if x.strip()][:200]
        out.append(v)
    unknown = [m for m in (out[0] or []) if m not in gw.models]
    if unknown:
        raise ValueError(f"ไม่มีโมเดลชื่อ: {', '.join(unknown)}")
    level = body.get("classification") or None
    if level is not None and level not in gw.levels:
        raise ValueError(f"ระดับความลับต้องเป็นหนึ่งใน: {', '.join(gw.levels)}")
    return out[0], out[1], level


def known_team(name):
    """A key may name a team nobody created yet; list it, so it can be given a quota, renamed or deleted like any other."""
    if name:
        gw.store.x("INSERT OR IGNORE INTO teams(name) VALUES(?)", (name,))


def key_limits(body: dict) -> dict:
    """team / rate limits / monthly quota of a key. Empty or 0 = no limit."""
    out = {"team": (str(body.get("team") or "").strip()[:40] or None)}
    for f, cast in (("rpm", int), ("tpm", int), ("monthly_tokens", int), ("monthly_budget", float)):
        v = body.get(f)
        if v in (None, "", 0):
            out[f] = None
            continue
        try:
            out[f] = cast(v)
        except (TypeError, ValueError):
            raise ValueError(f"{f} ต้องเป็นตัวเลข") from None
        if out[f] < 0:
            raise ValueError(f"{f} ต้องไม่ติดลบ")
    out["collect_dataset"] = 1 if body.get("collect_dataset") else None
    out["log_conversations"] = 1 if body.get("log_conversations") else None
    return out


@admin
async def keys(request: Request):
    if request.method == "POST":
        body = await request.json()
        name = str(body.get("name", "")).strip()[:60]
        if not name:
            return JSONResponse({"error": "ต้องระบุชื่อแอป"}, status_code=400)
        try:
            perms, limits = key_perms(body), key_limits(body)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        kid, key = await asyncio.to_thread(lambda: gw.store.create_key(name, *perms, limits=limits))
        await asyncio.to_thread(known_team, limits["team"])
        await audit(request, "key_create", f"{name} (#{kid})", json.dumps({"models": perms[0], "tools": perms[1], "level": perms[2], **limits}, ensure_ascii=False))
        return JSONResponse({"id": kid, "name": name, "key": key})
    return JSONResponse({"keys": await asyncio.to_thread(gw.store.list_keys), "now": time.time(),
                         "chat_models": [{"name": n, "context_length": m.get("context_length")} for n, m in gw.models.items()
                                         if m.get("kind", "chat") == "chat" and m.get("status", "active") == "active" and not m.get("cascade")],
                         "anthropic_map": (cfg.get("anthropic") or {}).get("model_map") or {},
                         "models": list(gw.models), "levels": gw.levels, "level_default": gw.level_default,
                         "teams": [t["name"] for t in await asyncio.to_thread(gw.store.q, "SELECT name FROM teams ORDER BY name COLLATE NOCASE")]})


@admin
async def revoke_key(request: Request):
    await asyncio.to_thread(gw.store.revoke_key, int(request.path_params["kid"]))
    await audit(request, "key_revoke", f"#{request.path_params['kid']}")
    return JSONResponse({"ok": True})


@admin
async def delete_key(request: Request):
    kid = int(request.path_params["kid"])
    name = await asyncio.to_thread(lambda: (gw.store.q("SELECT name FROM api_keys WHERE id=?", (kid,)) or [{"name": None}])[0]["name"])
    why = await asyncio.to_thread(gw.store.delete_key, kid)
    if why == "missing":
        return JSONResponse({"error": "ไม่พบ key นี้"}, status_code=404)
    if why == "active":
        return JSONResponse({"error": "ลบได้เฉพาะ key ที่ยกเลิกแล้วหรือหมดอายุ — ยกเลิก key นี้ก่อน"}, status_code=409)
    await audit(request, "key_delete", f"{name} (#{kid})")
    return JSONResponse({"ok": True})


@admin
async def update_key(request: Request):
    try:
        body = await request.json()
        perms, limits = key_perms(body), key_limits(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    await asyncio.to_thread(gw.store.update_key, int(request.path_params["kid"]), *perms)
    await asyncio.to_thread(gw.store.set_limits, int(request.path_params["kid"]), limits)
    await asyncio.to_thread(known_team, limits["team"])
    await audit(request, "key_update", f"#{request.path_params['kid']}", json.dumps({"models": perms[0], "tools": perms[1], "level": perms[2], **limits}, ensure_ascii=False))
    return JSONResponse({"ok": True})


@admin
async def rotate_key(request: Request):
    try:
        hours = float((await request.json()).get("grace_hours", 24))
    except Exception:  # noqa: BLE001
        hours = 24
    hours = min(max(hours, 0), 24 * 30)
    res = await asyncio.to_thread(gw.store.rotate_key, int(request.path_params["kid"]), hours * 3600)
    if not res:
        return JSONResponse({"error": "ไม่พบ key หรือถูกยกเลิกแล้ว"}, status_code=404)
    name = next(k["name"] for k in await asyncio.to_thread(gw.store.list_keys) if k["id"] == res[0])
    await audit(request, "key_rotate", f"{name} (#{request.path_params['kid']} -> #{res[0]})", f"grace {hours}h")
    return JSONResponse({"id": res[0], "name": name, "key": res[1], "grace_hours": hours})


def cert_info(path: str):
    """Subject, SANs and expiry of a certificate file (public information only)."""
    try:
        d = ssl._ssl._test_decode_cert(path)  # noqa: SLF001 - stdlib helper, avoids a crypto dependency
        return {"subject": dict(x[0] for x in d.get("subject", ())).get("commonName"),
                "issuer": dict(x[0] for x in d.get("issuer", ())).get("commonName"),
                "not_after": ssl.cert_time_to_seconds(d["notAfter"]),
                "san": [v for _, v in d.get("subjectAltName", ())]}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}


@admin
async def security(_):
    tls = cfg.get("tls") or {}
    ups = {n: {"location": gw.location(n), "tls": u["base_url"].startswith("https://"),
               "verified": bool(u.get("ca_file")) or (u["base_url"].startswith("https://")),
               "secret": gw.secrets.meta.get(n)} for n, u in cfg["upstreams"].items()}
    return JSONResponse({
        "now": time.time(),
        "tls": {"enabled": bool(tls.get("cert_file")), "cert": cert_info(tls["cert_file"]) if tls.get("cert_file") else None,
                "hsts": tls.get("hsts", True), "ca_url": "/ca.crt" if tls.get("ca_file") else None},
        "cors": {"allowed_origins": CORS_ORIGINS, "allowed_headers": CORS_HEADERS},
        "classification": {"levels": gw.levels, "default": gw.level_default, "local_only_from": gw.local_from},
        "upstreams": ups,
        "ssrf": {"remote_media": gw.ssrf.get("remote_media", "fetch"), "schemes": gw.ssrf.get("schemes", ["https"]),
                 "ports": gw.ssrf.get("ports", [80, 443]), "allowed_hosts": gw.ssrf.get("allowed_hosts", []),
                 "max_media_bytes": gw.ssrf.get("max_media_bytes", 10 * 1024 * 1024)},
        "guardrails": {"pii": gw.g_pii, "injection": gw.g_injection,
                       "output": {**gw.g_output, "blocked_terms": len(gw.g_output["blocked_terms"])}},
        "secrets": {"refresh_seconds": (cfg.get("secrets") or {}).get("refresh_seconds", 60),
                    "vault": bool((cfg.get("secrets") or {}).get("vault")),
                    "vault_addr": ((cfg.get("secrets") or {}).get("vault") or {}).get("addr")},
        "events_24h": await asyncio.to_thread(guard_events)})


def guard_events():
    rows = gw.store.q("SELECT error_type, guard FROM requests WHERE ts>? AND (guard IS NOT NULL OR status IN (400,403))",
                      (time.time() - 86400,))
    out = {"pii": 0, "injection": 0, "redacted": 0, "media_fetched": 0, "url_not_allowed": 0, "model_not_allowed": 0,
           "tool_not_allowed": 0, "classification_violation": 0}
    for r in rows:
        g = json.loads(r["guard"]) if r["guard"] else {}
        out["pii"] += 1 if g.get("pii") else 0
        out["injection"] += 1 if g.get("injection") else 0
        out["redacted"] += sum((g.get("redacted") or {}).values())
        out["media_fetched"] += g.get("media_fetched", 0)
        if r["error_type"] in out:
            out[r["error_type"]] += 1
    return out


# ---- phase 9: other endpoints, portal, reports ---------------------------------------------
def simple(endpoint):
    async def view(request: Request):
        return await endpoints_mod.handle(gw, request, endpoint)
    return view


async def version(_):
    api = cfg.get("api") or {}
    return JSONResponse({"gateway": VERSION, "api_versions": {"v1": {"status": "current", **((api.get("versions") or {}).get("v1") or {})}},
                         "base_path": "/v1"})


async def unknown_version(request: Request):
    ver = request.path_params["ver"]
    if not (ver[:1] == "v" and ver[1:].isdigit()):
        return PlainTextResponse("Not Found", status_code=404)
    return JSONResponse(error_body(f"ไม่มี API เวอร์ชัน '{request.path_params['ver']}' — เวอร์ชันที่รองรับ: v1", "unsupported_api_version"),
                        status_code=404)


async def whoami(request: Request):
    """Developer self-service: what this key may do and what it has used. Authenticated by the key itself."""
    try:
        key = gw.authenticate(request)
    except GatewayError as e:
        return api_error(e)

    def build():
        tok, cost = gw.quota.usage("key", key["id"], fresh=True)
        team = None
        if key.get("team"):
            t = gw.store.q("SELECT * FROM teams WHERE name=?", (key["team"],))
            tt, tc = gw.quota.usage("team", key["team"], fresh=True)
            team = {"name": key["team"], "tokens_used": tt, "cost": tc, "monthly_tokens": t[0]["monthly_tokens"] if t else None,
                    "monthly_budget": t[0]["monthly_budget"] if t else None}
        recent = gw.store.q("""SELECT ts,model,endpoint,status,error_type,prompt_tokens,completion_tokens,total_ms,ttft_ms,id
                               FROM requests WHERE key_id=? ORDER BY n DESC LIMIT 20""", (key["id"],))
        day = gw.store.q("SELECT COUNT(*) c, SUM(status=200) ok FROM requests WHERE key_id=? AND ts>?", (key["id"], time.time() - 86400))[0]
        allowed = key.get("allowed_models")
        return {"name": key["name"], "team": key.get("team"), "classification": key.get("classification") or gw.level_default,
                "models": [{"id": n, "kind": m.get("kind", "cascade" if m.get("cascade") else "chat"), "context_length": m.get("context_length"),
                            "max_tokens": m.get("max_tokens_cap"), "status": m.get("status", "active"), "modalities": m.get("modalities")}
                           for n, m in gw.models.items() if (allowed is None or n in allowed) and m.get("status", "active") != "disabled"],
                "allowed_tools": key.get("allowed_tools"),
                "limits": {"requests_per_minute": gw.quota.rate_for(key)[0], "tokens_per_minute": gw.quota.rate_for(key)[1],
                           "monthly_tokens": key.get("monthly_tokens"), "monthly_budget": key.get("monthly_budget")},
                "usage_this_month": {"tokens": tok, "cost": cost, "currency": gw.quota.currency},
                "team_usage": team, "last_24h": {"requests": day["c"], "ok": day["ok"] or 0}, "recent": recent}
    return JSONResponse(await asyncio.to_thread(build), headers={"Cache-Control": "no-store"})


async def portal(_):
    return FileResponse(WEB / "portal.html", headers={"Cache-Control": "no-cache", "Content-Security-Policy": CSP})


def month_range(month: str | None):
    """"YYYY-MM" -> (start, end) timestamps in the billing time zone; default: the current month."""
    import datetime
    import zoneinfo
    tz = zoneinfo.ZoneInfo(gw.quota.tz)
    now = datetime.datetime.now(tz)
    y, m = (int(x) for x in month.split("-")) if month else (now.year, now.month)
    start = datetime.datetime(y, m, 1, tzinfo=tz)
    end = datetime.datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=tz)
    return start.timestamp(), end.timestamp(), f"{y:04d}-{m:02d}"


def team_report(month):
    start, end, label = month_range(month)
    q = gw.store.q
    rows = q("""SELECT COALESCE(team,'(ไม่ระบุทีม)') team, COUNT(*) requests, SUM(status=200) ok, SUM(status>=500) errors,
                COALESCE(SUM(prompt_tokens),0) prompt_tokens, COALESCE(SUM(completion_tokens),0) completion_tokens, COALESCE(SUM(cost),0) cost,
                COUNT(DISTINCT key_id) apps, AVG(CASE WHEN status=200 THEN total_ms END) avg_ms
                FROM requests WHERE ts>=? AND ts<? AND key_id IS NOT NULL GROUP BY COALESCE(team,'(ไม่ระบุทีม)') ORDER BY cost DESC, requests DESC""", (start, end))
    for r in rows:
        r["models"] = q("""SELECT model, COUNT(*) requests, COALESCE(SUM(prompt_tokens),0)+COALESCE(SUM(completion_tokens),0) tokens FROM requests
                           WHERE ts>=? AND ts<? AND COALESCE(team,'(ไม่ระบุทีม)')=? AND model IS NOT NULL GROUP BY model ORDER BY requests DESC LIMIT 5""",
                        (start, end, r["team"]))
        r["apps_list"] = q("""SELECT key_name, COUNT(*) requests, COALESCE(SUM(prompt_tokens),0)+COALESCE(SUM(completion_tokens),0) tokens, COALESCE(SUM(cost),0) cost
                              FROM requests WHERE ts>=? AND ts<? AND COALESCE(team,'(ไม่ระบุทีม)')=? AND key_id IS NOT NULL GROUP BY key_id ORDER BY tokens DESC LIMIT 10""",
                           (start, end, r["team"]))
    months = [r["m"] for r in q("SELECT DISTINCT strftime('%Y-%m', ts, 'unixepoch', 'localtime') m FROM requests ORDER BY m DESC LIMIT 24")]
    return {"month": label, "currency": gw.quota.currency, "teams": rows, "months": sorted(set(months + [label]), reverse=True)}


@admin
async def reports(request: Request):
    rep = await asyncio.to_thread(team_report, request.query_params.get("month"))
    if request.url.path.endswith(".csv"):
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["month", "team", "apps", "requests", "ok", "errors", "prompt_tokens", "completion_tokens", "cost", "currency", "top_models"])
        for t in rep["teams"]:
            w.writerow([rep["month"], t["team"], t["apps"], t["requests"], t["ok"] or 0, t["errors"] or 0, t["prompt_tokens"], t["completion_tokens"],
                        f"{t['cost']:.6f}", rep["currency"], "; ".join(f"{m['model']}={m['requests']}" for m in t["models"])])
        await audit(request, "report_export", rep["month"])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="team-report-{rep["month"]}.csv"'})
    rep["slo"] = await asyncio.to_thread(gw.slo_report)
    return JSONResponse(rep)


@admin
async def extras(request: Request):
    """Policies, cache and SSO state for the console."""
    if request.method == "POST":
        n = await asyncio.to_thread(lambda: gw.store.db.execute("DELETE FROM cache").rowcount)
        gw.cache.index.clear()
        await audit(request, "cache_clear", None, f"{n} entries")
    p = gw.policies
    tests = await asyncio.to_thread(p.run_tests)
    return JSONResponse({"policies": {"path": p.path, "error": p.error, "rules": p.rules,
                                      "tests": [{"name": n, "ok": ok, "detail": d} for n, ok, d in tests]},
                         "cache": await asyncio.to_thread(gw.cache.stats),
                         "sso": {"enabled": gw.sso.enabled, "issuer": gw.sso.cfg.get("issuer"), "admins": gw.sso.cfg.get("admins") or [],
                                 "viewers": gw.sso.cfg.get("viewers") or [], "password_login": not gw.sso.cfg.get("disable_password")},
                         "media": {"max_images": gw.media.get("max_images", 8), "max_image_bytes": gw.media.get("max_image_bytes", 10485760),
                                   "max_side": gw.media.get("max_side", 2048), "allowed_formats": gw.media.get("allowed_formats", ["PNG", "JPEG", "WEBP", "GIF"])},
                         "structured_output": gw.so_invalid,
                         "endpoints": {k: [n for n, m in gw.models.items() if m.get("kind", "chat") == v] for k, v in endpoints_mod.KINDS.items()}})


# ---- phase 6: cost, quota, batch -------------------------------------------------------
def api_error(e: GatewayError):
    return JSONResponse(error_body(e.message, e.code, e.type, e.param), status_code=e.status, headers=e.headers)


async def batches(request: Request):
    try:
        key = gw.authenticate(request)
    except GatewayError as e:
        return api_error(e)
    b, bid = gw.batch, request.path_params.get("bid")
    try:
        if request.method == "POST" and bid is None:
            raw = await gw.read_body(request)
            out = await asyncio.to_thread(b.create, key, json.loads(raw))
        elif request.method == "POST":
            out = await asyncio.to_thread(b.cancel, bid, key["id"])
        elif bid is None:
            rows = await asyncio.to_thread(gw.store.q, "SELECT id FROM batches WHERE key_id=? ORDER BY created_at DESC LIMIT 50", (key["id"],))
            out = {"object": "list", "data": [b.view(r["id"]) for r in rows]}
        elif request.url.path.endswith("/results"):
            res = await asyncio.to_thread(b.results, bid, key["id"])
            out = None if res is None else {"id": bid, "results": res}
        else:
            out = await asyncio.to_thread(b.view, bid, key["id"])
    except GatewayError as e:
        return api_error(e)
    except ValueError as e:
        return JSONResponse(error_body(str(e) or "body ต้องเป็น JSON", "invalid_batch"), status_code=400)
    if out is None:
        return JSONResponse(error_body("ไม่พบ batch นี้", "batch_not_found"), status_code=404)
    return JSONResponse(out)


@admin
async def costs(_):
    def build():
        q, start, now = gw.store.q, quota_mod.month_start(gw.quota.tz), time.time()
        agg = "COUNT(*) requests, COALESCE(SUM(prompt_tokens),0) prompt_tokens, COALESCE(SUM(completion_tokens),0) completion_tokens, COALESCE(SUM(cost),0) cost"
        by_key = q(f"SELECT key_id, key_name, team, {agg} FROM requests WHERE ts>=? AND key_id IS NOT NULL GROUP BY key_id ORDER BY cost DESC, requests DESC", (start,))
        keys = {k["id"]: k for k in gw.store.list_keys()}
        for r in by_key:
            k = keys.get(r["key_id"]) or {}
            r.update(rpm=k.get("rpm"), tpm=k.get("tpm"), monthly_tokens=k.get("monthly_tokens"), monthly_budget=k.get("monthly_budget"),
                     revoked=bool(k.get("revoked_at")))
        teams = {t["name"]: dict(t, requests=0, prompt_tokens=0, completion_tokens=0, cost=0, keys=0) for t in q("SELECT * FROM teams")}
        for k in keys.values():
            if k.get("team") and not k.get("revoked_at"):
                teams.setdefault(k["team"], {"name": k["team"], "monthly_tokens": None, "monthly_budget": None, "note": None,
                                             "requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost": 0, "keys": 0})["keys"] += 1
        for r in q(f"SELECT team, {agg} FROM requests WHERE ts>=? AND team IS NOT NULL GROUP BY team", (start,)):
            if r["team"] in teams:  # a deleted team keeps its history in the monthly report, not in this list
                teams[r["team"]].update(requests=r["requests"], prompt_tokens=r["prompt_tokens"], completion_tokens=r["completion_tokens"], cost=r["cost"])
        by_model = q(f"SELECT model, {agg} FROM requests WHERE ts>=? AND status=200 GROUP BY model ORDER BY requests DESC", (start,))
        batch_rows = q("SELECT * FROM batches ORDER BY created_at DESC LIMIT 30")
        return {"now": now, "month_start": start, "currency": gw.quota.currency, "warn_percent": gw.quota.warn,
                "by_key": by_key, "teams": sorted(teams.values(), key=lambda t: -t.get("cost", 0)), "by_model": by_model,
                "prices": {a: (m.get("price") or {}) for a, m in gw.models.items()}, "precount": gw.precount,
                "batch": {"window": gw.batch.cfg["window"], "timezone": gw.batch.tz, "open_now": gw.batch.open_now(),
                          "max_concurrent": gw.batch.cfg["max_concurrent"], "jobs": batch_rows}}
    return JSONResponse(await asyncio.to_thread(build))


RANGES = {"1h": (300, 12), "4h": (900, 16), "24h": (3600, 24), "7d": (86400, 7), "30d": (86400, 30)}  # bucket seconds, buckets


def build_analytics(rng: str, key_name: str | None):
    """Usage over a chosen window: totals (and the window before, for trends), time buckets, per model, per app."""
    size, n = RANGES[rng]
    now = time.time()
    off = time.localtime(now).tm_gmtoff  # day and hour buckets start on local boundaries
    start = (int((now + off) // size) - (n - 1)) * size - off
    cond, extra = (" AND key_name=?", (key_name,)) if key_name else ("", ())
    agg = """COUNT(*) requests, COALESCE(SUM(CASE WHEN status>=400 AND status!=499 THEN 1 ELSE 0 END),0) errors,
             COALESCE(SUM(cancelled),0) cancelled, COALESCE(SUM(prompt_tokens),0) prompt_tokens,
             COALESCE(SUM(completion_tokens),0) completion_tokens, COALESCE(SUM(cost),0) cost,
             COALESCE(SUM(CASE WHEN cache LIKE 'hit%' THEN 1 ELSE 0 END),0) cache_hits,
             COALESCE(SUM(CASE WHEN cache IS NOT NULL THEN 1 ELSE 0 END),0) cache_lookups"""
    fields = ("requests", "errors", "cancelled", "prompt_tokens", "completion_tokens", "cost", "cache_hits", "cache_lookups")
    rows = gw.store.q(f"""SELECT CAST((ts-?)/? AS INTEGER) b, COALESCE(model,'–') model, COALESCE(key_name,'–') key_name,
                          MAX(upstream) upstream, MAX(ts) last_ts, {agg}
                          FROM requests WHERE ts>=? AND ts<=?{cond} GROUP BY b, model, key_name""", (start, size, start, now, *extra))
    prev = gw.store.q(f"SELECT {agg} FROM requests WHERE ts>=? AND ts<?{cond}", (start - n * size, start, *extra))[0]
    names = [r["key_name"] for r in gw.store.q(
        "SELECT key_name, COUNT(*) c FROM requests WHERE ts>=? AND key_name IS NOT NULL GROUP BY key_name ORDER BY c DESC LIMIT 200", (start,))]
    zero = lambda: dict.fromkeys(fields, 0)  # noqa: E731
    total, models, apps = zero(), {}, {}
    buckets = [dict(zero(), t=start + i * size, by_model={}) for i in range(n)]
    for r in rows:
        b = buckets[min(n - 1, max(0, r["b"]))]
        m = models.setdefault(r["model"], dict(zero(), model=r["model"], upstream=r["upstream"]))
        a = apps.setdefault(r["key_name"], dict(zero(), key_name=r["key_name"], last_ts=0, models={}))
        am = a["models"].setdefault(r["model"], dict(zero(), model=r["model"]))
        bm = b["by_model"].setdefault(r["model"], {"requests": 0, "tokens": 0, "cost": 0})
        for f in fields:
            for tgt in (total, b, m, a, am):
                tgt[f] += r[f]
        m["upstream"] = m["upstream"] or r["upstream"]
        a["last_ts"] = max(a["last_ts"], r["last_ts"])
        bm["requests"] += r["requests"]
        bm["tokens"] += r["prompt_tokens"] + r["completion_tokens"]
        bm["cost"] += r["cost"]
    order = lambda x: (-x["cost"], -x["requests"])  # noqa: E731
    for a in apps.values():
        a["models"] = sorted(a["models"].values(), key=order)
    return {"range": rng, "start": start, "end": now, "bucket_seconds": size, "key": key_name, "keys": names,
            "currency": gw.quota.currency, "totals": total, "previous": prev, "buckets": buckets,
            "models": sorted(models.values(), key=lambda x: -x["requests"]), "apps": sorted(apps.values(), key=order)}


@admin
async def analytics(request: Request):
    rng = request.query_params.get("range", "24h")
    if rng not in RANGES:
        return JSONResponse({"error": "range ต้องเป็น " + " / ".join(RANGES)}, status_code=400)
    return JSONResponse(await asyncio.to_thread(build_analytics, rng, (request.query_params.get("key") or "")[:60] or None))


# ---- model library: models kept on disk, and the ones running on chosen GPUs ----------------------------
def hub() -> modelhub.Hub:
    if getattr(hub, "cfg", None) is not cfg:
        hub.cfg, hub.obj = cfg, modelhub.Hub(cfg)
    return hub.obj


@admin
async def hub_info(_):
    d = await asyncio.to_thread(hub().overview)
    for m in d["models"]:  # the names apps call the main model by: the aliases in config.yaml whose upstream is its port
        port = (m.get("main") or {}).get("port")
        if port:
            ups = {n for n, u in gw.cfg["upstreams"].items() if re.search(rf":{port}/?$", str(u.get("base_url") or ""))}
            m["main"]["aliases"] = sorted(a for a, x in gw.models.items() if x.get("upstream") in ups and not x.get("cascade"))
    for m in d["models"]:  # "ready" means apps can use it: the model answers AND this gateway's health check has seen it answer
        r = m.get("run")
        if r and r["phase"] == "ready":
            up = next((x["upstream"] for x in gw.models.values() if x.get("target") == modelhub.slug(m["name"]) and str(x.get("upstream", "")).startswith("hub-")), None)
            if up is None or up not in gw.hstate or gw.hstate[up]["healthy"] is not True:
                r["phase"] = "loading"
    return JSONResponse(d)


async def hub_top_loop():
    """Keeps the recommended list a day fresh without anyone opening the page: looked at every hour, fetched only when it is older than a day."""
    await asyncio.sleep(30 + secrets.randbelow(270))  # the two instances share one list: not both at the same moment
    while True:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(hub().top)
        await asyncio.sleep(3600)


@admin
async def hub_top(request: Request):
    return JSONResponse(await asyncio.to_thread(hub().top, request.query_params.get("refresh") == "1"))


@admin
async def hub_action(request: Request):
    act, body = request.path_params["act"], await request.json()
    name, h = str(body.get("name") or "")[:120], hub()
    try:
        if act == "inspect":  # what a download would fetch; GGUF repositories list their quants to choose from
            return JSONResponse(await asyncio.to_thread(h.inspect, str(body.get("repo") or "")[:200], str(body.get("token") or "")[:200] or None))
        if act == "download":
            res = await asyncio.to_thread(h.download, str(body.get("repo") or "")[:200], str(body.get("token") or "")[:200] or None, str(body.get("quant") or "")[:60] or None)
            await audit(request, "hub_download", res["name"], f"size={res['size']} license={res['license']}" + (f" quant={res['quant']}" if res.get("quant") else ""))
            return JSONResponse({"ok": True, **res})
        if act == "cancel":
            await asyncio.to_thread(h.cancel, name)
        elif act == "delete":
            await asyncio.to_thread(h.delete, name)
        elif act == "start":
            run = await asyncio.to_thread(h.start, name, body.get("gpus") or [], str(body.get("alias") or ""), body.get("context_length"), body.get("gpu_memory"), str(body.get("extra_args") or "")[:400])
            res = await reload_everywhere("hub")
            if not res["ok"]:  # the gateway refused the new alias: take the model down again rather than leave it half set up
                await asyncio.to_thread(h.stop_unit, await asyncio.to_thread(h.forget, name))
                return JSONResponse({"error": "gateway ไม่รับการตั้งค่าของโมเดลนี้: " + "; ".join(res["errors"])[:300]}, status_code=400)
            await audit(request, "hub_start", name, f"alias={run['alias']} gpus={run['gpus']} port={run['port']}")
            return JSONResponse({"ok": True, **run})
        elif act == "stop":
            run = await asyncio.to_thread(h.forget, name)
            await reload_everywhere("hub")  # apps stop being routed to it first, then the process goes
            await asyncio.to_thread(h.stop_unit, run)
        elif act == "main_stop":   # the model the main service runs comes off its card; the files and the service's settings stay
            await park_main(m := await asyncio.to_thread(h.main_stop, name), True)
            await audit(request, "hub_main_stop", name, f"unit={m['unit']} gpus={m['gpus']}")
            return JSONResponse({"ok": True})
        elif act == "move":  # same model, same name for apps, other cards
            m = await asyncio.to_thread(h.move, name, body.get("gpus") or [], bool(body.get("main")))
            if not m.get("unit") == "glimmer-vllm" and "upstream" in m:
                await reload_everywhere("hub")  # the gateway learns it is loading again on the new card
            await audit(request, "hub_move", name, f"gpus={m['from']}->{m['gpus']}")
            return JSONResponse({"ok": True, "gpus": m["gpus"]})
        elif act == "main_start":
            m = await asyncio.to_thread(h.main_start, name)  # it stays resting while it loads, and is back at its first passing health check
            await audit(request, "hub_main_start", name, f"unit={m['unit']} gpus={m['gpus']}")
            return JSONResponse({"ok": True})
        elif act == "log":
            return JSONResponse({"log": await asyncio.to_thread(h.log, name, "dl" if body.get("kind") == "dl" else "model", 60)})
        else:
            return JSONResponse({"error": "ไม่รู้จักคำสั่งนี้"}, status_code=404)
    except modelhub.HubError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    await audit(request, "hub_" + act, name)
    return JSONResponse({"ok": True})


@admin
async def team_save(request: Request):
    """Create a team, change its quota, or rename it (`rename_from`); `create` refuses a name that is taken."""
    body = await request.json()
    name, old = str(body.get("name") or "").strip()[:40], str(body.get("rename_from") or "").strip()[:40]
    if not name:
        return JSONResponse({"error": "ต้องระบุชื่อทีม"}, status_code=400)
    try:
        tok = int(body["monthly_tokens"]) if body.get("monthly_tokens") else None
        bud = float(body["monthly_budget"]) if body.get("monthly_budget") else None
        assert (tok or 0) >= 0 and (bud or 0) >= 0
    except (TypeError, ValueError, AssertionError):
        return JSONResponse({"error": "โควตาต้องเป็นตัวเลขที่ไม่ติดลบ"}, status_code=400)

    def save():
        q, x = gw.store.q, gw.store.x
        if (body.get("create") or (old and old != name)) and q("SELECT 1 FROM teams WHERE name=?", (name,)):
            return False
        if old and old != name:  # members and this month's usage follow the team to its new name
            x("DELETE FROM teams WHERE name=?", (old,))
            x("UPDATE api_keys SET team=? WHERE team=?", (name, old))
            x("UPDATE requests SET team=? WHERE team=?", (name, old))
        x("INSERT OR REPLACE INTO teams(name,monthly_tokens,monthly_budget,note) VALUES(?,?,?,?)", (name, tok, bud, str(body.get("note") or "")[:200] or None))
        return True
    if not await asyncio.to_thread(save):
        return JSONResponse({"error": f"มีทีมชื่อ “{name}” อยู่แล้ว"}, status_code=409)
    gw.quota.cache.clear()
    if old and old != name:
        await audit(request, "team_rename", name, f"from={old}")
    await audit(request, "team_quota", name, f"tokens={tok} budget={bud}")
    return JSONResponse({"ok": True})


@admin
async def team_delete(request: Request):
    """Remove a team: its keys keep working and simply belong to no team; past requests keep the name for the reports."""
    name = str((await request.json()).get("name") or "").strip()[:40]

    def drop():
        if not gw.store.q("SELECT 1 FROM teams WHERE name=? UNION SELECT 1 FROM api_keys WHERE team=?", (name, name)):
            return None
        n = gw.store.q("SELECT COUNT(*) c FROM api_keys WHERE team=?", (name,))[0]["c"]
        gw.store.x("UPDATE api_keys SET team=NULL WHERE team=?", (name,))
        gw.store.x("DELETE FROM teams WHERE name=?", (name,))
        return n
    n = await asyncio.to_thread(drop)
    if n is None:
        return JSONResponse({"error": "ไม่พบทีมนี้"}, status_code=404)
    gw.quota.cache.clear()
    await audit(request, "team_delete", name, f"keys_unassigned={n}")
    return JSONResponse({"ok": True, "keys_unassigned": n})


@admin
async def default_limits(request: Request):
    """Rate limits applied to every key that has none of its own."""
    if request.method == "GET":
        return JSONResponse(await asyncio.to_thread(gw.quota.defaults, True))
    body = await request.json()
    try:
        rpm, tpm = (int(body[f]) if body.get(f) else None for f in ("rpm", "tpm"))
        if any(v is not None and not 0 < v <= 10_000_000 for v in (rpm, tpm)):
            raise ValueError
    except (TypeError, ValueError):
        return JSONResponse({"error": "ขีดจำกัดต้องเป็นจำนวนเต็มบวก (เว้นว่าง = ไม่จำกัด)"}, status_code=400)
    val = await asyncio.to_thread(gw.quota.set_defaults, rpm, tpm)
    await audit(request, "default_limits", None, json.dumps(val))
    return JSONResponse(val)


# ---- phase 4: agent safety ----------------------------------------------------------
async def mcp_endpoint(request: Request):
    if request.method != "POST":
        return JSONResponse({"error": "MCP gateway รองรับเฉพาะ POST (JSON-RPC)"}, status_code=405, headers={"Allow": "POST"})
    return await gw.mcp.handle(request)


def approval_view(row):
    out = {k: row[k] for k in ("id", "created_at", "expires_at", "key_name", "session_id", "request_id", "source", "tools",
                               "status", "decided_at", "decided_by", "reason")}
    try:
        out["calls"] = json.loads(gw.unseal(row["detail"]))
    except Exception:  # noqa: BLE001
        out["calls"] = []
    return out


@admin
async def agent_info(_):
    q = gw.store.q
    sessions = await asyncio.to_thread(q, "SELECT key_id,session_id,key_name,started_at,last_at,steps,prompt_tokens,"
                                          "completion_tokens,tool_calls,status,stop_reason FROM agent_sessions ORDER BY last_at DESC LIMIT 50")
    appr = await asyncio.to_thread(q, "SELECT * FROM approvals ORDER BY created_at DESC LIMIT 40")
    calls = await asyncio.to_thread(q, "SELECT * FROM tool_calls ORDER BY n DESC LIMIT 60")
    servers = {n: {"url": s["url"], "location": gw.mcp.location(n), "approval_tools": s.get("approval_tools") or [],
                   "tools": sorted(gw.mcp.schemas.get(n, {}))} for n, s in gw.mcp.servers.items()}
    return JSONResponse({"now": time.time(), "sessions": sessions, "approvals": [approval_view(a) for a in appr],
                         "tool_calls": calls, "mcp": servers,
                         "config": {"tool_validation": gw.a_mode, "session": gw.a_session, "loop_max": gw.a_loop,
                                    "approval_tools": gw.a_approval_tools, "approval_wait": gw.a_approval_wait,
                                    "channels": gw.notifier.names(), "channel_status": gw.notifier.last}})


@admin
async def approval_decide(request: Request):
    body = await request.json()
    status = "approved" if body.get("decision") == "approve" else "rejected"
    ok = await asyncio.to_thread(gw.store.approval_decide, request.path_params["tok"], status, "admin-console",
                                 str(body.get("reason") or "")[:200] or None)
    await audit(request, "approval_" + status, request.path_params["tok"][:8], body.get("reason"))
    return JSONResponse({"ok": ok}, status_code=200 if ok else 409)


@admin
async def session_stop(request: Request):
    body = await request.json()
    await asyncio.to_thread(gw.store.session_stop, int(body["key_id"]), str(body["session_id"]), "stopped_by_admin")
    await audit(request, "session_stop", body["session_id"])
    return JSONResponse({"ok": True})


APPROVE_PAGE = """<!doctype html><html lang="th"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ขออนุมัติ - Glimmer Gateway</title><link rel="stylesheet" href="/assets/theme.css"><style>body{{padding:28px 16px}}
.c{{max-width:580px;margin:auto;background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:24px}}.c pre{{margin-bottom:12px}}
.b{{display:flex;align-items:center;gap:10px;font-weight:600;margin:0 auto 18px;max-width:580px}}.b i{{color:var(--accent);font-style:normal;font-size:18px}}
button{{padding:9px 20px;border-radius:999px;border:1px solid var(--line);background:var(--raised);cursor:pointer}}
.ok{{background:var(--accent);color:var(--accent-ink);border-color:var(--accent);font-weight:600}}.no{{color:var(--crit)}}
input[type=text],input:not([type]){{margin:8px 0 14px;background:var(--raised);border:1px solid var(--line);border-radius:10px;padding:8px 11px;width:100%}}.m{{color:var(--ink2)}}</style>
<div class="b"><i>✦</i>Glimmer AI Gateway</div>
<div class="c"><h2 style="margin-top:0">{title}</h2>{body}</div></html>"""


async def approve_page(request: Request):
    """The link sent to LINE/Slack/e-mail. Whoever holds the link can decide, once, until it expires."""
    tok = request.path_params["tok"]
    row = await asyncio.to_thread(gw.store.approval_get, tok)
    if not row:
        return Response(APPROVE_PAGE.format(title="ไม่พบคำขอนี้", body=""), status_code=404, media_type="text/html")
    note = ""
    if request.method == "POST":
        form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
        status = "approved" if form.get("decision", [""])[0] == "approve" else "rejected"
        ip = request.client.host if request.client else "?"
        ok = await asyncio.to_thread(gw.store.approval_decide, tok, status, f"link:{ip}", (form.get("reason", [""])[0])[:200] or None)
        if ok:
            await audit(request, "approval_" + status, tok[:8], form.get("reason", [""])[0], who="link")
        note = "" if ok else '<p class="no">คำขอนี้ถูกตัดสินไปแล้วหรือหมดเวลา</p>'
        row = await asyncio.to_thread(gw.store.approval_get, tok)
    v = approval_view(row)
    calls = "".join(f"<p><b>{html.escape(c['tool'])}</b></p><pre>{html.escape(c['arguments'])}</pre>" for c in v["calls"])
    info = f'<p class="m">แอป: {html.escape(v["key_name"] or "-")}' + (f' · session: {html.escape(v["session_id"])}' if v["session_id"] else "") + "</p>"
    if v["status"] == "pending" and v["expires_at"] > time.time():
        left = int(v["expires_at"] - time.time())
        body = (info + calls + f'<p class="m">เหลือเวลา {left} วินาที</p><form method="post">'
                '<input name="reason" placeholder="เหตุผล (ไม่บังคับ)" maxlength="200">'
                '<button class="ok" name="decision" value="approve">อนุมัติ</button> '
                '<button class="no" name="decision" value="reject">ปฏิเสธ</button></form>')
        title = "ขออนุมัติการเรียก tool"
    else:
        th = {"approved": "อนุมัติแล้ว", "rejected": "ปฏิเสธแล้ว", "expired": "หมดเวลา", "cancelled": "ถูกยกเลิก", "pending": "หมดเวลา"}
        body, title = note + info + calls, th.get(v["status"], v["status"])
    return Response(APPROVE_PAGE.format(title=title, body=body), media_type="text/html",
                    headers={"Cache-Control": "no-store", "Content-Security-Policy": CSP})


@admin
async def reload_secrets(request: Request):
    changed = await asyncio.to_thread(gw.secrets.refresh)
    await audit(request, "secrets_reload", None, f"changed={changed}")
    return JSONResponse({"changed": changed, "secrets": gw.secrets.meta})


def read_hub_aliases() -> list:
    return list((modelhub.read_managed(cfg["database"]).get("models") or {}))


@admin
async def routes_info(request: Request):
    ups = {n: {"base_url": u["base_url"], "key_configured": bool(gw.secrets.get(n)), "location": gw.location(n),
               "health": gw.health.get(n)} for n, u in cfg["upstreams"].items()}
    base, hubs = set(cfg.get("_base_models") or []), set(read_hub_aliases())
    source = {n: "alias" if m.get("alias_of") else "config" if n in base else "library" if n in hubs else "config" for n, m in cfg["models"].items()}
    return JSONResponse({"models": cfg["models"], "source": source, "aliases": cfg.get("_aliases") or {},
                         "can_edit": request.scope.get("gw_role") == "admin", "upstreams": ups, "timeouts": cfg["timeouts"],
                         "limits": cfg["limits"], "pool": cfg.get("pool", {}), "state": resilience_state(),
                         "resilience": {"retry_max": gw.retry_max, "backoff_ms": gw.backoff * 1000,
                                        "backoff_max_ms": gw.backoff_max * 1000,
                                        "breaker_threshold": next(iter(gw.breakers.values())).threshold,
                                        "breaker_open_seconds": next(iter(gw.breakers.values())).open_seconds,
                                        "health": gw.hcfg, "idempotency_ttl": gw.idem["ttl_seconds"]}})


@admin
async def logs(request: Request):
    p = request.query_params
    where, args = [], []
    if p.get("q"):
        where.append("(id LIKE ? OR key_name LIKE ? OR trace_id LIKE ? OR model LIKE ? OR error_type LIKE ? OR session_id LIKE ?)")
        args += [f"%{p['q']}%"] * 6
    if p.get("status") == "ok":
        where.append("status=200")
    elif p.get("status") == "error":
        where.append("status>=400 AND status!=499")
    elif p.get("status") == "cancelled":
        where.append("cancelled=1")
    elif p.get("status") == "guard":
        where.append("(guard IS NOT NULL OR error_type IN ('model_not_allowed','tool_not_allowed',"
                     "'classification_violation','url_not_allowed'))")
    sql = "SELECT * FROM requests" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY n DESC LIMIT ?"
    limit = min(int(p.get("limit", 100)), 500)
    rows = await asyncio.to_thread(gw.store.q, sql, (*args, limit))
    for r in rows:
        r["error_msg"] = gw.sealer.unseal_text(r["error_msg"])
    ids = [r["id"] for r in rows if r.get("id")]
    have = {x["request_id"] for x in await asyncio.to_thread(gw.store.q, f"SELECT request_id FROM conversations WHERE request_id IN ({','.join('?' * len(ids))})", tuple(ids))} if ids else set()
    for r in rows:
        r["has_conversation"] = r.get("id") in have
    return JSONResponse({"logs": rows, "conversations": gw.conv, "can_read": request.scope.get("gw_role") == "admin"})


@admin
async def conversation(request: Request):
    """The text of one request and its answer. Admins only; every read is written to the audit log (who read whose conversation)."""
    if request.scope.get("gw_role") != "admin":
        return JSONResponse({"error": "เฉพาะผู้ดูแลระบบเท่านั้นที่เปิดดูบทสนทนาได้"}, status_code=403)
    rid = request.path_params["rid"][:80]
    rows = await asyncio.to_thread(gw.store.q, "SELECT ts,request_id,key_name,model,status,body FROM conversations WHERE request_id=? ORDER BY n DESC LIMIT 1", (rid,))
    if not rows:
        return JSONResponse({"error": "ไม่มีบทสนทนาของคำขอนี้ (ไม่ได้บันทึกไว้ หรือพ้นระยะเวลาเก็บแล้ว)"}, status_code=404)
    r = rows[0]
    try:
        body = json.loads(gw.unseal(r.pop("body")))
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "ถอดรหัสบทสนทนานี้ไม่ได้ (กุญแจที่ใช้เข้ารหัสไม่อยู่ในระบบแล้ว)"}, status_code=500)
    await audit(request, "conversation_view", rid, f"key={r['key_name']} model={r['model']}")
    return JSONResponse({**r, **body}, headers={"Cache-Control": "no-store"})


@admin
async def playground(request: Request):
    return await gw.handle(request, "/v1/chat/completions", key=PLAYGROUND_KEY)


CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


async def index(_):
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache", "Content-Security-Policy": CSP})


ASSET_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".woff2": "font/woff2"}


async def asset(request: Request):
    """Stylesheet, language script and fonts for the web pages. Only plain file names of known types are served."""
    name = request.path_params["name"]
    kind = ASSET_TYPES.get(Path(name).suffix)
    if not kind or not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9]+", name):
        return Response(status_code=404)
    path = WEB / ("fonts" if kind == "font/woff2" else "") / name
    if not path.is_file():
        return Response(status_code=404)
    cache = "public, max-age=31536000, immutable" if kind == "font/woff2" else "no-cache"
    return FileResponse(path, media_type=kind, headers={"Cache-Control": cache})


async def ca_cert(_):
    path = (cfg.get("tls") or {}).get("ca_file")
    if not path:
        return Response(status_code=404)
    return FileResponse(path, media_type="application/x-x509-ca-cert", filename="glimmer-gateway-ca.crt")


# ---- CORS and response headers ----------------------------------------------------
CORS_ORIGINS, CORS_HEADERS, CORS_MAX_AGE = [], [], 600
EXPOSE = "X-Request-ID, traceparent, X-Data-Classification, X-Guardrail-Flags, Idempotent-Replayed, Retry-After"


def set_cors():
    """(Re)read the CORS allow-list from the active config."""
    global CORS_ORIGINS, CORS_HEADERS, CORS_MAX_AGE
    c = cfg.get("cors") or {}
    CORS_ORIGINS = [o.rstrip("/") for o in c.get("allowed_origins", [])]
    CORS_HEADERS = [h.lower() for h in c.get("allowed_headers", [
        "authorization", "content-type", "x-request-id", "traceparent", "x-data-classification", "idempotency-key", "x-session-id"])]
    CORS_MAX_AGE = c.get("max_age", 600)


set_cors()


class SecurityMiddleware:
    """CORS for /v1 (allow-list only, never '*') and fixed security headers on every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict((k.decode("latin-1"), v.decode("latin-1")) for k, v in scope["headers"])
        origin, path = headers.get("origin"), scope["path"]
        api = path.startswith("/v1/")
        allowed = bool(origin) and api and origin.rstrip("/") in CORS_ORIGINS
        https = scope.get("scheme") == "https"

        def decorate(h: MutableHeaders):
            if DRAINING:
                h["Connection"] = "close"
            h["X-Content-Type-Options"] = "nosniff"
            h["X-Gateway-Version"] = VERSION
            h["X-Frame-Options"] = "DENY"
            h["Referrer-Policy"] = "no-referrer"
            if https and (cfg.get("tls") or {}).get("hsts", True):
                h["Strict-Transport-Security"] = "max-age=31536000"
            if api or path.startswith("/admin/"):
                h["Cache-Control"] = "no-store"
            if api:
                h.add_vary_header("Origin")
            if allowed:
                h["Access-Control-Allow-Origin"] = origin
                h["Access-Control-Expose-Headers"] = EXPOSE

        if api and scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            resp = Response(status_code=204 if allowed else 403)
            decorate(resp.headers)
            if allowed:
                resp.headers["Access-Control-Allow-Methods"] = "GET, POST"
                resp.headers["Access-Control-Allow-Headers"] = ", ".join(CORS_HEADERS)
                resp.headers["Access-Control-Max-Age"] = str(CORS_MAX_AGE)
            return await resp(scope, receive, send)

        async def send_wrapped(message):
            if message["type"] == "http.response.start":
                decorate(MutableHeaders(scope=message))
            await send(message)

        await self.app(scope, receive, send_wrapped)


# ---- phase 7: configuration, audit, retention, privacy ------------------------------------
def start_loops():
    bg_tasks[:] = [asyncio.create_task(gw.health_loop()), asyncio.create_task(gw.secrets_loop()),
                   asyncio.create_task(gw.alerter.loop(gw.instance)), asyncio.create_task(gw.batch.loop(gw.instance))]


async def apply_config(source: str) -> dict:
    """Load config.yaml again and switch to it without dropping a request. A bad file is rejected
    and the running config stays. Requests already in flight finish on the old settings."""
    global gw, cfg
    log = logging.getLogger("gateway")
    try:
        new_cfg = config_mod.load(CONFIG)
        errs = config_mod.validate(new_cfg)
    except Exception as e:  # noqa: BLE001
        errs = [f"อ่านไฟล์ไม่ได้: {e}"]
    if errs:
        log.warning(json.dumps({"event": "config_reload_rejected", "source": source, "errors": errs}, ensure_ascii=False))
        return {"ok": False, "errors": errs}
    restart = [k for k in config_mod.RESTART_KEYS if new_cfg.get(k) != cfg.get(k)]
    try:
        new = await asyncio.to_thread(Gateway, new_cfg, None, gw)
        await new.startup()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "errors": [f"ใช้ config ใหม่ไม่ได้: {getattr(e, 'args', [e])[0]}"]}
    old = gw
    for t in bg_tasks:
        t.cancel()
    gw, cfg = new, new_cfg
    set_cors()
    start_loops()

    async def retire():
        for _ in range(int(old.t["total"]) + 60):  # let in-flight requests finish before closing their connections
            if old.inflight == 0:
                break
            await asyncio.sleep(1)
        await old.close()
    asyncio.create_task(retire())
    log.warning(json.dumps({"event": "config_reloaded", "source": source, "restart_needed": restart}))
    return {"ok": True, "restart_needed": restart, "git": git_info()}


def git_info() -> dict:
    def run(*a):
        try:
            return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:  # noqa: BLE001
            return ""
    if not run("rev-parse", "--git-dir"):
        return {"repo": False}
    return {"repo": True, "commit": run("rev-parse", "--short", "HEAD"), "subject": run("log", "-1", "--format=%s"),
            "date": run("log", "-1", "--format=%cI"), "dirty": [x for x in run("status", "--porcelain", "--", "config.yaml", "policies.yaml").splitlines() if x],
            "commits": run("rev-list", "--count", "HEAD")}


async def config_watch():
    """Another gateway instance reloaded: follow it. (They share the database, so a counter there is the signal.)"""
    seen = (await asyncio.to_thread(gw.store.q, "SELECT v FROM kv WHERE k='config_gen'") or [{"v": "0"}])[0]["v"]
    config_watch.seen = seen
    while True:
        await asyncio.sleep(2)
        try:
            cur = (await asyncio.to_thread(gw.store.q, "SELECT v FROM kv WHERE k='config_gen'") or [{"v": "0"}])[0]["v"]
            if cur != config_watch.seen:
                config_watch.seen = cur
                await apply_config("peer")
        except Exception:  # noqa: BLE001
            logging.getLogger("gateway").exception("config watch failed")


async def reload_everywhere(source: str) -> dict:
    res = await apply_config(source)
    if res["ok"]:
        gen = str(time.time())
        config_watch.seen = gen
        await asyncio.to_thread(gw.store.x, "INSERT OR REPLACE INTO kv(k,v) VALUES('config_gen',?)", (gen,))
    return res


@admin
async def aliases(request: Request):
    """Add or remove an extra name apps may call a model by."""
    body = await request.json()
    act, name, h = body.get("action"), str(body.get("name") or "").strip().lower()[:40], hub()
    try:
        if act == "add":
            a = await asyncio.to_thread(h.add_alias, name, str(body.get("target") or ""), dict(cfg["models"]), request.scope.get("gw_actor"))
        elif act == "delete":
            a = await asyncio.to_thread(h.remove_alias, name)
        else:
            return JSONResponse({"error": "ไม่รู้จักคำสั่งนี้"}, status_code=400)
    except modelhub.HubError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    res = await reload_everywhere("hub")
    if not res["ok"]:  # the gateway refused it: put things back as they were
        await asyncio.to_thread(h.remove_alias, name) if act == "add" else await asyncio.to_thread(h.add_alias, name, a["target"], dict(cfg["models"]))
        return JSONResponse({"error": "gateway ไม่รับชื่อนี้: " + "; ".join(res["errors"])[:300]}, status_code=400)
    await audit(request, "alias_" + act, name, f"→ {a['target']}")
    return JSONResponse({"ok": True, **a})


@admin
async def config_reload(request: Request):
    res = await reload_everywhere("admin")
    await audit(request, "config_reload", (res.get("git") or {}).get("commit"), "ok" if res["ok"] else "; ".join(res["errors"]))
    return JSONResponse(res, status_code=200 if res["ok"] else 400)


async def retention_loop():
    """Once a day (on one instance) delete what is older than its retention period."""
    while True:
        await asyncio.sleep(600)
        try:
            day = time.strftime("%Y-%m-%d")
            last = await asyncio.to_thread(gw.store.q, "SELECT v FROM kv WHERE k='last_purge'")
            if (last and last[0]["v"] == day) or not await asyncio.to_thread(gw.store.lease, "retention", gw.instance, 1800):
                continue
            out = await asyncio.to_thread(gw.store.purge, gw.retention)
            await asyncio.to_thread(gw.store.x, "INSERT OR REPLACE INTO kv(k,v) VALUES('last_purge',?)", (day,))
            await audit(None, "retention_purge", None, json.dumps(out))
        except Exception:  # noqa: BLE001
            logging.getLogger("gateway").exception("retention failed")


@admin
async def flags(request: Request):
    """Feature flags: switch behaviour on or off, for everyone or for some apps, without a restart."""
    if request.method == "POST":
        body = await request.json()
        name = str(body.get("name") or "")
        if not name or len(name) > 60:
            return JSONResponse({"error": "ต้องระบุชื่อ flag"}, status_code=400)
        if body.get("reset"):
            await asyncio.to_thread(gw.store.x, "DELETE FROM kv WHERE k=?", ("flag:" + name,))
        else:
            spec = {"enabled": bool(body.get("enabled"))}
            if body.get("percent") not in (None, ""):
                spec["percent"] = max(0, min(100, int(body["percent"])))
            for f in ("keys", "teams"):
                if body.get(f):
                    spec[f] = [str(x).strip() for x in body[f] if str(x).strip()]
            await asyncio.to_thread(gw.store.x, "INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", ("flag:" + name, json.dumps(spec, ensure_ascii=False)))
        gw._flags_at = -1e9
        await audit(request, "flag_set", name, json.dumps({k: v for k, v in body.items() if k != "name"}, ensure_ascii=False))
    gw._flags_at = -1e9
    return JSONResponse({"flags": await asyncio.to_thread(gw.flag_specs)})


@admin
async def retention_purge(request: Request):
    out = await asyncio.to_thread(gw.store.purge, gw.retention)
    await audit(request, "retention_purge", None, json.dumps(out))
    return JSONResponse({"deleted": out})


@admin
async def audit_log(request: Request):
    limit = min(int(request.query_params.get("limit", 100)), 1000)
    rows = await asyncio.to_thread(gw.store.q, "SELECT n,ts,actor,ip,action,target,detail FROM audit ORDER BY n DESC LIMIT ?", (limit,))
    count, bad = await asyncio.to_thread(gw.store.audit_verify)
    return JSONResponse({"rows": rows, "verified": count, "tampered_at": bad})


@admin
async def privacy_export(request: Request):
    """Data subject access: everything recorded about one app key."""
    kid = int(request.query_params["key_id"])
    q = gw.store.q
    key = [k for k in await asyncio.to_thread(gw.store.list_keys) if k["id"] == kid]
    reqs = await asyncio.to_thread(q, "SELECT * FROM requests WHERE key_id=? ORDER BY ts", (kid,))
    for r in reqs:
        r["error_msg"] = gw.sealer.unseal_text(r["error_msg"])
    out = {"exported_at": time.time(), "key": key[0] if key else None, "requests": reqs,
           "sessions": await asyncio.to_thread(q, "SELECT * FROM agent_sessions WHERE key_id=?", (kid,)),
           "tool_calls": await asyncio.to_thread(q, "SELECT * FROM tool_calls WHERE key_id=?", (kid,)),
           "dataset_samples": [json.loads(gw.unseal(r["sample"])) for r in await asyncio.to_thread(q, "SELECT sample FROM dataset WHERE key_id=?", (kid,))]}
    await audit(request, "privacy_export", f"#{kid}", f"{len(reqs)} requests")
    return JSONResponse(out, headers={"Content-Disposition": f'attachment; filename="key-{kid}-export.json"'})


@admin
async def privacy_erase(request: Request):
    kid = int((await request.json())["key_id"])
    out = await asyncio.to_thread(gw.store.erase_key_data, kid)
    await audit(request, "privacy_erase", f"#{kid}", json.dumps(out))
    return JSONResponse({"deleted": out})


@admin
async def dataset_export(request: Request):
    """JSONL of captured samples (personal data already masked)."""
    kid = request.query_params.get("key_id")
    rows = await asyncio.to_thread(gw.store.q, "SELECT ts,key_name,model,sample FROM dataset" + (" WHERE key_id=?" if kid else "") + " ORDER BY n",
                                   (int(kid),) if kid else ())
    lines = [json.dumps({"ts": r["ts"], "app": r["key_name"], "model": r["model"], **json.loads(gw.unseal(r["sample"]))}, ensure_ascii=False) for r in rows]
    await audit(request, "dataset_export", f"#{kid}" if kid else "all", f"{len(lines)} samples")
    return PlainTextResponse("\n".join(lines) + ("\n" if lines else ""), media_type="application/x-ndjson",
                             headers={"Content-Disposition": 'attachment; filename="dataset.jsonl"'})


@admin
async def system_info(_):
    def build():
        q = gw.store.q
        count, bad = gw.store.audit_verify()
        try:
            backup = json.loads((Path(cfg.get("backup_dir", str(Path(__file__).resolve().parents[1] / "backups"))) / "status.json").read_text())
        except Exception:  # noqa: BLE001
            backup = None
        registry = [{"name": n, "status": m.get("status", "active"), "status_note": m.get("status_note"), "description": m.get("description"),
                     "license": m.get("license"), "context_length": m.get("context_length"), "max_tokens_cap": m.get("max_tokens_cap"),
                     "price": m.get("price"), "modalities": m.get("modalities"), "cascade": m.get("cascade"),
                     "upstream": m.get("upstream"), "target": m.get("target")} for n, m in gw.models.items()]
        return {"now": time.time(), "instance": gw.instance, "version": VERSION, "pools": gw.pools,
                "instances": (cfg.get("server") or {}).get("instances", 1), "git": git_info(), "config_path": CONFIG,
                "retention": gw.retention, "last_purge": (q("SELECT v FROM kv WHERE k='last_purge'") or [{"v": None}])[0]["v"],
                "audit": {"rows": count, "tampered_at": bad}, "encryption": gw.sealer.enabled,
                "dataset": {"enabled": gw.dataset_on, "samples": q("SELECT COUNT(*) c FROM dataset")[0]["c"],
                            "keys": q("SELECT name FROM api_keys WHERE collect_dataset=1 AND revoked_at IS NULL")},
                "conversations": {**gw.conv, "rows": q("SELECT COUNT(*) c FROM conversations")[0]["c"],
                                  "keys": q("SELECT name FROM api_keys WHERE log_conversations=1 AND revoked_at IS NULL")},
                "backup": backup, "registry": registry,
                "sizes": {t: q(f"SELECT COUNT(*) c FROM {t}")[0]["c"] for t in ("requests", "audit", "events", "alerts", "tool_calls", "agent_sessions")}}
    return JSONResponse(await asyncio.to_thread(build))


@contextlib.asynccontextmanager
async def lifespan(_app):
    await gw.startup()  # refuses to start if an "external" upstream points at an internal address
    start_loops()
    extra = [asyncio.create_task(config_watch()), asyncio.create_task(retention_loop()), asyncio.create_task(hub_top_loop())]
    with contextlib.suppress(Exception):  # kill -HUP reloads the config, like the button in the console
        asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, lambda: asyncio.create_task(reload_everywhere("SIGHUP")))
        try:  # models started from the library come back after a reboot
            started = await asyncio.to_thread(hub().ensure)
            if started:
                logging.getLogger("gateway").warning(json.dumps({"event": "hub_restored", "models": started}))
        except Exception:  # noqa: BLE001
            logging.getLogger("gateway").exception("model library restore failed")
    yield
    for task in (*bg_tasks, *extra):
        task.cancel()
    await gw.close()


app = Starlette(lifespan=lifespan, routes=[
    Route("/v1/chat/completions", chat_completions, methods=["POST"]),
    Route("/v1/completions", completions, methods=["POST"]),
    Route("/v1/models", list_models, methods=["GET"]),
    Route("/v1/messages", anthropic_messages, methods=["POST"]),
    Route("/v1/messages/count_tokens", anthropic_count_tokens, methods=["POST"]),
    Route("/api/hello", api_hello, methods=["GET", "HEAD"]),
    Route("/healthz", healthz), Route("/readyz", readyz),
    Route("/admin/api/login", login, methods=["POST"]),
    Route("/admin/api/admins", admins, methods=["GET", "POST"]),
    Route("/admin/api/admins/{name}/{step}", admin_action, methods=["POST"]),
    Route("/admin/api/logout", logout, methods=["POST"]),
    Route("/admin/api/me", me),
    Route("/admin/api/overview", overview),
    Route("/admin/api/keys", keys, methods=["GET", "POST"]),
    Route("/admin/api/keys/{kid:int}/revoke", revoke_key, methods=["POST"]),
    Route("/admin/api/keys/{kid:int}/rotate", rotate_key, methods=["POST"]),
    Route("/admin/api/keys/{kid:int}/delete", delete_key, methods=["POST"]),
    Route("/admin/api/keys/{kid:int}", update_key, methods=["POST"]),
    Route("/admin/api/security", security),
    Route("/admin/api/secrets/reload", reload_secrets, methods=["POST"]),
    Route("/ca.crt", ca_cert),
    Route("/assets/{name}", asset),
    Route("/mcp/{server}", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
    Route("/approve/{tok}", approve_page, methods=["GET", "POST"]),
    Route("/admin/api/agent", agent_info),
    Route("/v1/embeddings", simple("/v1/embeddings"), methods=["POST"]),
    Route("/v1/rerank", simple("/v1/rerank"), methods=["POST"]),
    Route("/v1/audio/transcriptions", simple("/v1/audio/transcriptions"), methods=["POST"]),
    Route("/v1/audio/speech", simple("/v1/audio/speech"), methods=["POST"]),
    Route("/v1/me", whoami),
    Route("/version", version),
    Route("/portal", portal),
    Route("/admin/api/auth-info", auth_info),
    Route("/admin/sso/login", sso_login),
    Route("/admin/sso/callback", sso_callback),
    Route("/admin/api/reports", reports),
    Route("/admin/api/reports/teams.csv", reports),
    Route("/admin/api/extras", extras, methods=["GET", "POST"]),
    Route("/v1/batches", batches, methods=["GET", "POST"]),
    Route("/v1/batches/{bid}", batches, methods=["GET"]),
    Route("/v1/batches/{bid}/results", batches, methods=["GET"]),
    Route("/v1/batches/{bid}/cancel", batches, methods=["POST"]),
    Route("/admin/api/costs", costs),
    Route("/admin/api/analytics", analytics),
    Route("/admin/api/system", system_info),
    Route("/admin/api/flags", flags, methods=["GET", "POST"]),
    Route("/admin/api/config/reload", config_reload, methods=["POST"]),
    Route("/admin/api/audit", audit_log),
    Route("/admin/api/retention/purge", retention_purge, methods=["POST"]),
    Route("/admin/api/privacy/export", privacy_export),
    Route("/admin/api/privacy/erase", privacy_erase, methods=["POST"]),
    Route("/admin/api/dataset/export", dataset_export),
    Route("/admin/api/hub", hub_info),
    Route("/admin/api/hub-top", hub_top),
    Route("/admin/api/hub/{act}", hub_action, methods=["POST"]),
    Route("/admin/api/teams", team_save, methods=["POST"]),
    Route("/admin/api/teams/delete", team_delete, methods=["POST"]),
    Route("/admin/api/default-limits", default_limits, methods=["GET", "POST"]),
    Route("/admin/api/live", live),
    Route("/admin/api/alerts", alerts_info),
    Route("/admin/api/alerts/test", alerts_test, methods=["POST"]),
    Route("/metrics", metrics),
    Route("/admin/api/approvals/{tok}", approval_decide, methods=["POST"]),
    Route("/admin/api/sessions/stop", session_stop, methods=["POST"]),
    Route("/admin/api/routes", routes_info),
    Route("/admin/api/aliases", aliases, methods=["POST"]),
    Route("/admin/api/logs", logs),
    Route("/admin/api/logs/{rid}/conversation", conversation),
    Route("/admin/api/playground", playground, methods=["POST"]),
    Route("/", index),
    Route("/{ver:str}/{rest:path}", unknown_version, methods=["GET", "POST"]),
])
app = SecurityMiddleware(app)
