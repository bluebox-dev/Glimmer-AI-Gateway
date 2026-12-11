"""Core proxy: auth, permissions, classification routing, validation, SSRF guard,
guardrails, pooled upstream calls, timeouts, stream heartbeat, cancel-on-disconnect,
request IDs and logging."""
import asyncio
import copy
import fnmatch
import hashlib
import json
import logging
import math
import os
import random
import re
import secrets
import ssl
import time
import uuid

import anyio
import httpx
import jsonschema
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from . import config as config_mod
from . import agent as A
from . import guardrails as G
from . import netguard
from .alerts import Alerter
from .cache import SemanticCache
from .crypto import Sealer
from .metrics import Metrics
from .notify import Notifier
from .policy import Policies
from .quota import Quota
from .resilience import Breaker, ClientGone, Limiter, QueueFull, QueueTimeout
from .secretstore import Secrets
from .store import Store

log = logging.getLogger("gateway")
REQ_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{8,64}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
IDEM_RE = re.compile(r"^[\x21-\x7e]{1,255}$")
RETRY_SAME = {"upstream_unavailable", "upstream_error", "upstream_overloaded"}   # worth another try on the same upstream
FAILOVER = RETRY_SAME | {"first_token_timeout"}                                  # worth trying the next upstream
BREAKER_FAIL = {"upstream_unavailable", "upstream_error", "first_token_timeout", "total_timeout"}
TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")


class GatewayError(Exception):
    def __init__(self, status, message, code, type_="invalid_request_error", param=None, headers=None):
        self.status, self.message, self.code, self.type, self.param = status, message, code, type_, param
        self.headers = headers or {}


def error_body(message, code, type_="invalid_request_error", param=None):
    return {"error": {"message": message, "type": type_, "param": param, "code": code}}


class StructuredRetry(GatewayError):
    """The model's answer did not match the requested JSON schema; ask it once more with the error."""

    def __init__(self, content, why, usage):
        super().__init__(502, f"คำตอบของโมเดลไม่ตรงรูปแบบที่ขอ ({why})", "structured_output_invalid", "server_error")
        self.content, self.why, self.usage = content, why, usage


class Gateway:
    def __init__(self, cfg: dict, store=None, old=None):
        """old = the Gateway being replaced on a config reload: its store, counters and health state carry over."""
        self.cfg = cfg
        self.store = store or (old.store if old else Store(cfg["database"]))
        self.t = cfg["timeouts"]
        self.max_body = cfg["limits"]["max_body_bytes"]
        self.models = cfg["models"]
        self.inflight = 0
        self.clients, self.health = {}, {}
        self.secrets = Secrets(cfg.get("secrets"))
        pool = cfg.get("pool", {})
        for name, u in cfg["upstreams"].items():
            verify = self.tls_context(u.get("ca_file"))
            # One pooled client per upstream: connections are kept alive and reused.
            self.clients[name] = httpx.AsyncClient(
                base_url=u["base_url"], verify=verify, trust_env=False,
                limits=httpx.Limits(max_connections=pool.get("max_connections", 256),
                                    max_keepalive_connections=pool.get("max_keepalive", 64),
                                    keepalive_expiry=60),
                timeout=httpx.Timeout(30, connect=self.t["connect"]))
            spec = u.get("api_key") or {"source": "env", "name": u.get("api_key_env", "")}
            self.secrets.register(name, spec)
            self.health[name] = {"ok": None, "checked_at": None, "latency_ms": None, "detail": "ยังไม่ได้ตรวจ"}

        # ---- phase 7: encryption at rest, dataset capture, retention ------------------
        enc = cfg.get("encryption") or {}
        if isinstance(enc.get("key"), dict):
            self.secrets.register("log-key", enc["key"])
        for i, spec in enumerate(enc.get("old_keys") or []):
            self.secrets.register(f"log-key-old{i}", spec)
        self.sealer = Sealer(lambda: self.secrets.get("log-key"),
                             lambda: [self.secrets.get(n) for n in self.secrets.specs if n.startswith("log-key-old")])
        self.dataset_on = bool((cfg.get("dataset") or {}).get("enabled"))
        cv = cfg.get("conversations") or {}
        self.conv = {"enabled": bool(cv.get("enabled")), "keys": cv.get("keys", "all"), "playground": cv.get("playground", True)}
        self.retention = {"requests": 90, "audit": 730, "events": 180, "alerts": 180, "tool_calls": 90, "dataset": 365, "conversations": 90,
                          "sessions": 90, "approvals": 180, "batches": 30, **(cfg.get("retention") or {})}

        # ---- phase 2: security policy ---------------------------------------
        c = cfg.get("classification") or {}
        self.levels = c.get("levels", ["public", "internal", "confidential", "secret"])
        self.level_default = c.get("default", "internal")
        self.local_from = c.get("local_only_from", "confidential")
        self.ssrf = cfg.get("ssrf") or {}
        g = cfg.get("guardrails") or {}
        self.g_pii = {"local": "detect", "external": "mask", "restore": True, **(g.get("pii") or {})}
        self.g_injection = (g.get("injection") or {}).get("mode", "flag")
        self.g_output = {"secrets": True, "pii": "off", "blocked_terms": [], **(g.get("output") or {})}
        # ---- phase 3: resilience ----------------------------------------------
        r = cfg.get("resilience") or {}
        rt, cb, bp = r.get("retry") or {}, r.get("circuit_breaker") or {}, r.get("backpressure") or {}
        self.retry_max = max(1, rt.get("max_attempts", 2))
        self.backoff, self.backoff_max = rt.get("backoff_ms", 200) / 1000, rt.get("max_backoff_ms", 2000) / 1000
        self.hcfg = {"interval": 10, "unhealthy_after": 2, "healthy_after": 1, **(r.get("health") or {})}
        self.idem = {"ttl_seconds": 86400, "max_stream_bytes": 4 * 1024 * 1024, **(r.get("idempotency") or {})}
        self.breakers, self.limiters, self.queue_timeout, self.hstate = {}, {}, {}, {}
        self.pools = cfg.get("pools") or {}
        self._flags, self._flags_at = {}, -1e9
        for name, u in cfg["upstreams"].items():
            self.breakers[name] = Breaker(name, cb.get("failure_threshold", 5), cb.get("open_seconds", 30), self.event)
            # Counted per gateway process: connections are not spread evenly between the processes, so dividing
            # the limit between them would waste capacity. With N processes the worst case upstream load is N x this.
            self.limiters[name] = Limiter(u.get("max_concurrent", bp.get("max_concurrent", 64)),
                                          u.get("max_queue", bp.get("max_queue", 128)))
            self.queue_timeout[name] = u.get("queue_timeout", bp.get("queue_timeout", 30))
            self.hstate[name] = {"fails": 0, "oks": 0, "healthy": None}
        self.degraded = set()  # model aliases with no usable upstream right now
        self.starting = set()  # model aliases whose upstream was just started and is still loading: not an outage
        self.parked = set()    # upstreams an administrator stopped on purpose (the main model taken off its card): resting, not down
        self.resting = set()   # model aliases whose every upstream is parked

        # ---- phase 4: agent safety ----------------------------------------------
        a = cfg.get("agent") or {}
        self.a_mode = (a.get("tool_validation") or {}).get("mode", "repair")   # off | repair | reject
        self.a_session = {"max_steps": 1000, "max_total_tokens": 50_000_000, "max_seconds": 28800, **(a.get("session") or {})}
        self.a_loop = (a.get("loop") or {}).get("max_repeats", 3)
        ap = a.get("approval") or {}
        self.a_approval_tools, self.a_approval_wait = ap.get("tools") or [], ap.get("wait_seconds", 300)
        self.notifier = Notifier(cfg.get("notify"), self.secrets)
        from .mcp import Mcp
        self.mcp = Mcp(self)

        # ---- phase 5: observability ---------------------------------------------
        self.metrics = old.metrics if old else Metrics()
        self.alerter = Alerter(self)
        self.instance = old.instance if old else os.environ.get("GATEWAY_INSTANCE", "main") + ":" + uuid.uuid4().hex[:6]
        if old:  # a reload must not forget which upstreams are down
            for name, u in cfg["upstreams"].items():
                if name in old.breakers and old.cfg["upstreams"][name].get("base_url") == u.get("base_url"):
                    for f in ("state", "fails", "opened_at"):
                        setattr(self.breakers[name], f, getattr(old.breakers[name], f))
                    self.hstate[name], self.health[name] = old.hstate[name], old.health[name]
                    if u.get("warmup_until") != old.cfg["upstreams"][name].get("warmup_until"):  # started again (moved): loading anew
                        self.hstate[name] = {**self.hstate[name], "healthy": None, "oks": 0, "fails": 0}
            self.degraded = set(old.degraded) & set(self.models)
            self.starting = set(old.starting) & set(self.models)
            self.parked = set(old.parked) & set(cfg["upstreams"])
            self.resting = set(old.resting) & set(self.models)

        # ---- phase 6: cost and quota ---------------------------------------------
        self.precount = (cfg.get("tokens") or {}).get("precount", "always")   # always | auto (only when near the limit)
        self.quota = Quota(self)
        self.alerter.extra_rules.append(self.quota.budget_alerts)
        from .batch import Batch
        self.batch = Batch(self)

        # ---- phase 9: extras ---------------------------------------------------------
        from .sso import Sso
        self.max_upload = cfg["limits"].get("max_upload_bytes", 25 * 1024 * 1024)
        self.media = cfg.get("media") or {}
        self.so_invalid = (cfg.get("structured_output") or {}).get("on_invalid", "flag")   # flag | reject
        default_policy = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policies.yaml")
        self.policies = Policies(cfg.get("policy_file", default_policy), cfg.get("timezone", "Asia/Bangkok"))
        self.cache = SemanticCache(self)
        self.sso = Sso(self)
        self.slo = {"window_days": 30, "availability": 99.5, "ttft_ms": 2000, "ttft_percent": 95, **(cfg.get("slo") or {})}
        self.alerter.extra_rules.append(self.slo_alerts)
        self.media_client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                              limits=httpx.Limits(max_connections=32))

    @staticmethod
    def tls_context(ca_file):
        return ssl.create_default_context(cafile=ca_file) if ca_file else True

    def location(self, upstream: str) -> str:
        # Anything not explicitly declared local is treated as leaving the building.
        return "local" if self.cfg["upstreams"][upstream].get("location") == "local" else "external"

    def event(self, kind: str, upstream: str | None, detail: str = ""):
        """State changes an operator must be able to see later: logged and kept in the database."""
        log.warning(json.dumps({"event": kind, "upstream": upstream, "detail": detail}, ensure_ascii=False))
        try:
            asyncio.get_running_loop().run_in_executor(None, self.store.add_event, kind, upstream, detail)
        except RuntimeError:
            self.store.add_event(kind, upstream, detail)

    def available(self, upstream: str) -> bool:
        return upstream not in self.parked and self.hstate[upstream]["healthy"] is not False and not self.warming(upstream) and self.breakers[upstream].available()

    def warming(self, upstream: str) -> bool:
        """Just started (from the model library) and not yet answered a health check: it is loading, not broken.
        Bounded by warmup_until, so a model that never comes up is reported as down after all."""
        u = self.cfg["upstreams"].get(upstream) or {}
        return self.hstate[upstream]["healthy"] is not True and time.time() < float(u.get("warmup_until") or 0)

    def is_resting(self, alias: str) -> bool:
        """Every route of this model is an upstream an administrator stopped on purpose."""
        return alias in self.models and not self.models[alias].get("cascade") and bool(self.parked) \
            and all(c["upstream"] in self.parked for c in self.candidates(alias))

    def read_parked(self):
        """Which upstreams are parked: kept in the database, so every instance agrees."""
        try:
            row = self.store.q("SELECT v FROM kv WHERE k='parked_upstreams'")
            self.parked = set(json.loads(row[0]["v"]) if row else []) & set(self.cfg["upstreams"])
        except Exception:  # noqa: BLE001
            log.exception("reading parked upstreams failed")

    def unpark(self, name: str):
        row = self.store.q("SELECT v FROM kv WHERE k='parked_upstreams'")
        cur = set(json.loads(row[0]["v"])) if row else set()
        cur.discard(name)
        self.store.x("INSERT OR REPLACE INTO kv(k,v) VALUES('parked_upstreams',?)", (json.dumps(sorted(cur)),))
        self.parked.discard(name)
        self.event("upstream_up", name, "กลับมาให้บริการหลังพักไว้")

    def loading(self, alias: str) -> bool:
        """Every route of this model is an upstream that is still loading."""
        return alias in self.models and not self.models[alias].get("cascade") and all(self.warming(c["upstream"]) for c in self.candidates(alias))

    def expand(self, upstream: str, target: str, aff, primary: bool):
        """One upstream, or the members of a pool in the order they should be tried."""
        pool = self.pools.get(upstream)
        if not pool:
            return [{"upstream": upstream, "target": target, "where": self.location(upstream), "primary": primary}]
        members = list(pool["members"])
        load = {m: self.limiters[m].active + self.limiters[m].queued for m in members}
        # least outstanding requests first; members known to be down go last
        order = sorted(members, key=lambda m: (not self.available(m), load[m], members.index(m)))
        up = [m for m in members if self.available(m)]
        if aff and up and pool.get("prefix_affinity", True):
            # The same conversation keeps going to the same instance, whose KV cache already holds its prefix.
            # Rendezvous hashing: when an instance leaves, only its conversations move.
            pref = max(up, key=lambda m: hashlib.sha256(f"{m}|{aff}".encode()).digest())
            avg = sum(load[m] for m in up) / len(up)
            if load[pref] <= avg * pool.get("max_load_factor", 1.5) + 1:  # ...unless that instance is overloaded
                order.remove(pref)
                order.insert(0, pref)
        return [{"upstream": m, "target": target, "where": self.location(m), "primary": primary} for m in order]

    def candidates(self, alias: str, aff=None):
        route = self.models[alias]
        out = self.expand(route["upstream"], route["target"], aff, True)
        for f in route.get("fallbacks") or []:
            out += self.expand(f["upstream"], f.get("target", route["target"]), aff, False)
        return out

    # ---- feature flags (54) -------------------------------------------------------
    FLAGS = {"tool_validation": (True, "ตรวจและซ่อม tool call"), "token_precount": (True, "นับ token ก่อนส่งทุกคำขอ"),
             "dataset_capture": (True, "เก็บ dataset สำหรับ key ที่เปิดไว้"), "semantic_cache": (False, "ตอบจาก cache เมื่อคำถามคล้ายเดิม"),
             "structured_output_check": (True, "ตรวจคำตอบตาม JSON schema ที่ขอ")}

    def flag_specs(self) -> dict:
        """defaults <- config.yaml `features` <- overrides set in the console (shared by all instances)."""
        now = time.monotonic()
        if now - self._flags_at > 5:
            specs = {n: {"enabled": d, "description": desc, "source": "default"} for n, (d, desc) in self.FLAGS.items()}
            for n, v in (self.cfg.get("features") or {}).items():
                specs[n] = {**specs.get(n, {"description": ""}), **(v if isinstance(v, dict) else {"enabled": bool(v)}), "source": "config"}
            for r in self.store.q("SELECT k,v FROM kv WHERE k LIKE 'flag:%'"):
                n = r["k"][5:]
                specs[n] = {**specs.get(n, {"description": ""}), **json.loads(r["v"]), "source": "console"}
            self._flags, self._flags_at = specs, now
        return self._flags

    def flag(self, name: str, key: dict | None = None) -> bool:
        f = self.flag_specs().get(name)
        if not f or not f.get("enabled"):
            return False
        keys, teams, pct = f.get("keys"), f.get("teams"), f.get("percent")
        if not keys and not teams and pct in (None, 100):
            return True  # on for everyone
        k = key or {}
        if (keys and k.get("name") in keys) or (teams and k.get("team") in teams):
            return True
        if pct is not None:  # gradual rollout: the same app always lands on the same side
            return int(hashlib.sha256(f"{name}|{k.get('name')}".encode()).hexdigest(), 16) % 100 < pct
        return False

    def upstream_headers(self, upstream: str, rid: str, tp: str) -> dict:
        # Built from scratch: no header sent by the app is ever forwarded upstream.
        return {"Authorization": f"Bearer {self.secrets.get(upstream)}",
                "Content-Type": "application/json", "X-Request-Id": rid, "traceparent": tp}

    async def startup(self):
        for name, u in self.cfg["upstreams"].items():
            if self.location(name) == "external":
                await netguard.check_upstream(name, u["base_url"], self.ssrf)
        await self.mcp.startup()

    async def secrets_loop(self):
        every = (self.cfg.get("secrets") or {}).get("refresh_seconds", 60)
        while True:
            await asyncio.sleep(5 if self.secrets.failing else every)  # retry quickly while a backend is down
            if await asyncio.to_thread(self.secrets.refresh):
                log.info(json.dumps({"event": "secret_rotated"}))

    async def close(self):
        for c in (*self.clients.values(), self.media_client):
            await c.aclose()
        await self.notifier.close()
        await self.mcp.close()

    # ---- upstream health (background) ---------------------------------------
    async def health_loop(self):
        while True:
            await asyncio.to_thread(self.read_parked)
            for name, u in self.cfg["upstreams"].items():
                path = u.get("health_path", "/health")
                if not path:
                    continue  # health checking switched off for this upstream
                if name in self.parked:  # stopped on purpose: no outage, no alert; back in service at its first passing check
                    try:
                        back = (await self.clients[name].get(path, timeout=5)).status_code == 200
                    except Exception:  # noqa: BLE001
                        back = False
                    if not back:
                        self.hstate[name] = {"fails": 0, "oks": 0, "healthy": None}
                        self.health[name] = {"ok": False, "checked_at": time.time(), "latency_ms": None, "detail": "พักไว้โดยผู้ดูแล", "parked": True, "healthy": None}
                        continue
                    await asyncio.to_thread(self.unpark, name)
                h = {"ok": False, "checked_at": time.time(), "latency_ms": None, "detail": ""}
                t0 = time.monotonic()
                try:
                    r = await self.clients[name].get(path, timeout=5)
                    h["latency_ms"] = round((time.monotonic() - t0) * 1000, 1)
                    h["ok"] = r.status_code == 200
                    h["detail"] = f"HTTP {r.status_code}"
                    if h["ok"] and u.get("metrics_path"):
                        m = await self.clients[name].get(u["metrics_path"], timeout=5)
                        for line in m.text.splitlines():
                            for key, out in (("vllm:num_requests_running{", "running"),
                                             ("vllm:num_requests_waiting{", "waiting"),
                                             ("vllm:kv_cache_usage_perc{", "kv_cache_usage"),
                                             ("llamacpp:requests_processing ", "running"),   # a GGUF model served by llama.cpp
                                             ("llamacpp:requests_deferred ", "waiting")):
                                if line.startswith(key):
                                    h[out] = float(line.rsplit(" ", 1)[1])
                except Exception as e:  # noqa: BLE001
                    h["detail"] = type(e).__name__
                # One bad probe is not an outage: the state only flips after N in a row.
                st = self.hstate[name]
                st["oks"], st["fails"] = (st["oks"] + 1, 0) if h["ok"] else (0, st["fails"] + 1)
                if h["ok"] and st["healthy"] is not True and st["oks"] >= self.hcfg["healthy_after"]:
                    if st["healthy"] is False:
                        self.event("upstream_up", name, "health check กลับมาผ่าน")
                    st["healthy"] = True
                elif not h["ok"] and st["healthy"] is not False and st["fails"] >= self.hcfg["unhealthy_after"] and not self.warming(name):  # still loading: not down yet
                    st["healthy"] = False
                    self.event("upstream_down", name, f"health check ไม่ผ่าน {st['fails']} ครั้งติดกัน ({h['detail']})")
                h["healthy"] = st["healthy"]
                self.health[name] = h
            self.check_degraded()
            await asyncio.sleep(self.hcfg["interval"])

    def check_degraded(self):
        real = {a for a, m in self.models.items() if not m.get("cascade")}
        rest = {a for a in real if self.is_resting(a)}
        for a in sorted(rest - self.resting):
            self.event("model_resting", None, f"โมเดล '{a}' ถูกผู้ดูแลพักไว้")
        self.resting = rest
        now = {a for a in real - rest if not any(self.available(c["upstream"]) for c in self.candidates(a))}
        # a cascade is down only when every model in it is down
        warm = {a for a in now if self.loading(a)}
        now -= warm
        now |= {a for a, m in self.models.items() if m.get("cascade") and all(x in now or x in warm or x not in real for x in m["cascade"]) and not all(x in warm for x in m["cascade"] if x in real)}
        for a in sorted(warm - self.starting):
            self.event("model_starting", None, f"โมเดล '{a}' กำลังโหลดขึ้นการ์ดจอ")
        self.starting = warm
        for a in sorted(now - self.degraded):
            self.event("degraded_on", None, f"โมเดล '{a}' ไม่มีปลายทางที่ใช้งานได้")
        for a in sorted(self.degraded - now):
            self.event("degraded_off", None, f"โมเดล '{a}' กลับมาใช้งานได้")
        self.degraded = now

    async def idem_end(self, rec: dict, body: bytes | None = None, media_type: str | None = None):
        """Close an idempotency claim: keep the result if there is one, otherwise free the key for a retry."""
        claim = rec.pop("_idem", None)
        if not claim:
            return
        try:
            if body is None:
                await asyncio.to_thread(self.store.idem_release, *claim)
            else:
                await asyncio.to_thread(self.store.idem_finish, *claim, media_type, self.seal(body))
        except Exception:  # noqa: BLE001
            log.exception("idempotency store failed")

    # ---- request log ---------------------------------------------------------
    async def finish(self, rec: dict, mono0: float):
        rec["total_ms"] = round((time.monotonic() - mono0) * 1000, 1)
        rec.pop("_idem", None)
        rec.pop("_rl", None)
        if rec.get("status") == 200 and rec.get("model") and not rec.get("idem") == "replay":
            rec["cost"] = self.quota.cost(rec.pop("_price_alias", None) or rec["model"], rec.get("prompt_tokens"), rec.get("completion_tokens"))
            if rec.get("key_id") and rec.get("completion_tokens"):
                try:
                    await asyncio.to_thread(self.store.rl_add_tokens, rec["key_id"], rec["completion_tokens"])
                except Exception:  # noqa: BLE001
                    log.exception("rate-limit token update failed")
        rec.pop("_price_alias", None)
        ag = rec.pop("_agent", None)
        if ag and ag.get("session"):
            try:
                await asyncio.to_thread(self.store.session_usage, ag["key_id"], ag["session"], rec.get("prompt_tokens"),
                                        rec.get("completion_tokens"), rec.get("tool_calls"))
            except Exception:  # noqa: BLE001
                log.exception("session usage update failed")
        of = rec.pop("_of", None)
        if of is not None and of.redactions:
            rec["guard"]["redacted"] = dict(of.redactions)
        self.metrics.observe(rec)
        conv = rec.pop("_conv", None)
        if conv is not None:
            conv.pop("_think", None)
            await self.conv_add(rec, conv)
        rec.pop("_ds", None), rec.pop("_hdr", None), rec.pop("_cache", None), rec.pop("_so", None)
        rec.pop("_so_prompt", None), rec.pop("_so_tried", None)
        hide = ("error_msg",) if self.sealer.enabled else ()  # may quote what a user or upstream wrote
        log.info(json.dumps({k: v for k, v in rec.items() if v not in (None, {}) and k not in hide}, ensure_ascii=False))
        row = dict(rec, guard=json.dumps(rec["guard"], ensure_ascii=False) if rec.get("guard") else None,
                   error_msg=self.sealer.seal_text(rec.get("error_msg")))
        try:
            await asyncio.to_thread(self.store.log_request, row)
        except Exception:  # noqa: BLE001
            log.exception("failed to write request log")

    # ---- entry point ---------------------------------------------------------
    async def handle(self, request: Request, endpoint: str, key: dict | None = None, pre=None, label=None):
        """pre = (payload, body) when the request was translated from another API format (see anthropic.py);
        label = the endpoint the app really called, for the request log."""
        mono0 = time.monotonic()
        rid = request.headers.get("x-request-id", "")
        if not REQ_ID_RE.match(rid):
            rid = "req_" + uuid.uuid4().hex
        tp = request.headers.get("traceparent", "")
        m = TRACEPARENT_RE.match(tp)
        if m:
            trace_id = m.group(1)
        else:
            trace_id = secrets.token_hex(16)
            tp = f"00-{trace_id}-{secrets.token_hex(8)}-01"
        rec = {"id": rid, "trace_id": trace_id, "ts": time.time(), "endpoint": label or endpoint,
               "client_ip": request.client.host if request.client else None,
               "stream": 0, "heartbeats": 0, "cancelled": 0, "tool_calls": 0, "guard": {}}
        try:
            return await self._handle(request, endpoint, key, rec, rid, tp, mono0, pre=pre)
        except GatewayError as e:
            rec.update(status=e.status, error_type=e.code, error_msg=e.message[:500])
            await self.idem_end(rec)
            await self.finish(rec, mono0)
            return JSONResponse(error_body(e.message, e.code, e.type, e.param), status_code=e.status,
                                headers={"X-Request-ID": rid, "traceparent": tp, **e.headers})

    def authenticate(self, request: Request) -> dict:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        token = token or request.headers.get("x-api-key", "").strip()  # how the Anthropic SDKs send a key
        if not token:
            raise GatewayError(401, "ไม่พบ API key: ใส่ header 'Authorization: Bearer <key>' หรือ 'x-api-key: <key>'", "missing_api_key")
        key = self.store.find_key(token)
        if not key:
            raise GatewayError(401, "API key ไม่ถูกต้องหรือถูกยกเลิกแล้ว", "invalid_api_key")
        return key

    async def read_body(self, request) -> bytes:
        cl = request.headers.get("content-length", "")
        if cl.isdigit() and int(cl) > self.max_body:
            raise GatewayError(413, f"body ใหญ่เกินกำหนด ({self.max_body} bytes)", "request_too_large")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > self.max_body:
                raise GatewayError(413, f"body ใหญ่เกินกำหนด ({self.max_body} bytes)", "request_too_large")
        return bytes(body)

    def upstream_error(self, status: int, text: str, target: str, alias: str) -> GatewayError:
        """Map an upstream failure to what the app sees, without leaking the real endpoint."""
        if status in (400, 404, 413, 422):
            msg, code = f"upstream ปฏิเสธคำขอ (HTTP {status})", "upstream_rejected"
            try:
                e = json.loads(text)
                e = e.get("error", e)
                msg = str(e.get("message", msg)).replace(target, alias)
                code = e.get("code") or code
            except Exception:  # noqa: BLE001
                pass
            return GatewayError(400 if status == 422 else status, msg, str(code))
        if status == 429:
            return GatewayError(429, "upstream รับงานไม่ไหวชั่วคราว ลองใหม่ภายหลัง", "upstream_overloaded", "server_error")
        return GatewayError(502, f"upstream ทำงานผิดพลาด (HTTP {status})", "upstream_error", "server_error")

    async def _handle(self, request, endpoint, key, rec, rid, tp, mono0, pre=None, step=0, shown=None):
        """pre/step/shown are set when the gateway itself issues the request (cascade steps, batch items):
        pre = (payload, body) already parsed, shown = the model name the caller asked for."""
        if key is None:
            key = self.authenticate(request)
        rec.update(key_id=key["id"], key_name=key["name"], team=key.get("team"))

        # ---- body size -------------------------------------------------------
        if pre is not None:
            payload, body = pre
        else:
            body = await self.read_body(request)
            try:
                payload = json.loads(bytes(body))
                assert isinstance(payload, dict)
            except Exception:  # noqa: BLE001
                raise GatewayError(400, "body ต้องเป็น JSON object", "invalid_json") from None

        # ---- routing ---------------------------------------------------------
        alias = payload.get("model")
        route = self.models.get(alias) if isinstance(alias, str) else None
        if not route:
            raise GatewayError(404, f"ไม่มีโมเดลชื่อ '{alias}'", "model_not_found", param="model")
        guard = rec["guard"]
        rec["model"] = shown or alias

        # ---- permissions: which models and tools this key may use -------------
        if shown is None and not config_mod.allowed(key, alias, route):
            raise GatewayError(403, f"key นี้ไม่มีสิทธิ์ใช้โมเดล '{alias}'", "model_not_allowed",
                               "permission_error", "model")
        if key.get("allowed_tools") is not None:
            names = []
            for tl in (payload.get("tools") or []) + (payload.get("functions") or []):
                fn = tl.get("function", tl) if isinstance(tl, dict) else {}
                names.append(str(fn.get("name") if isinstance(fn, dict) else None))
            denied = sorted(set(n for n in names if n not in key["allowed_tools"]))
            if denied:
                raise GatewayError(403, f"key นี้ไม่มีสิทธิ์ใช้ tool: {', '.join(denied)}", "tool_not_allowed",
                                   "permission_error", "tools")

        if route.get("kind", "chat") != "chat":
            raise GatewayError(400, f"โมเดล '{alias}' ใช้กับ endpoint นี้ไม่ได้ (เป็นโมเดลชนิด {route['kind']})",
                               "model_kind_mismatch", param="model")
        rf = payload.get("response_format") if isinstance(payload.get("response_format"), dict) else {}
        if rf.get("type") == "json_schema":
            rec["_so"] = ((rf.get("json_schema") or {}).get("schema")) or True
        elif rf.get("type") == "json_object":
            rec["_so"] = True
        if rec.get("_so") is not None and route.get("structured_output") == "prompt" and isinstance(payload.get("messages"), list):
            # This upstream does not constrain decoding itself, so the requirement is put into the prompt
            # (and the answer is checked, repaired, and if needed asked for again - see check_structured).
            hint = "\n\nตอบกลับเป็น JSON object ที่ถูกต้องเพียงอย่างเดียว ห้ามมีคำอธิบาย ข้อความอื่น หรือ markdown"
            if isinstance(rec["_so"], dict):
                hint += "\nJSON ต้องตรงกับ JSON Schema นี้:\n" + json.dumps(rec["_so"], ensure_ascii=False)
            for msg in reversed(payload["messages"]):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    if isinstance(msg.get("content"), str):
                        msg["content"] += hint
                    elif isinstance(msg.get("content"), list):
                        msg["content"].append({"type": "text", "text": hint})
                    break
            rec["_so_prompt"] = True
        # ---- model registry: lifecycle status -------------------------------------
        status = route.get("status", "active")
        if status == "disabled":
            raise GatewayError(410, f"โมเดล '{alias}' ถูกปิดใช้งานแล้ว" + (f": {route['status_note']}" if route.get("status_note") else ""),
                               "model_disabled", param="model")
        if status == "deprecated":
            rec["_hdr"] = {"Deprecation": "true", "X-Model-Deprecated": str(route.get("status_note") or "this model is deprecated")
                           .encode("ascii", "replace").decode()}
        if route.get("cascade"):  # a virtual model: try the cheap model first, escalate when its answer is not good enough
            return await self._cascade(request, endpoint, key, rec, rid, tp, mono0, payload, alias, route)
        target, upstream = route["target"], route["upstream"]
        rec.update(upstream=upstream, target=target)

        # ---- data classification: sensitive data only goes to local models ----
        level = key.get("classification") or self.level_default
        if level not in self.levels:
            level = self.level_default
        asked = request.headers.get("x-data-classification", "").strip().lower()
        if asked:
            if asked not in self.levels:
                raise GatewayError(400, f"X-Data-Classification ต้องเป็นหนึ่งใน: {', '.join(self.levels)}",
                                   "invalid_classification")
            if self.levels.index(asked) > self.levels.index(level):  # a request can raise its level, never lower it
                level = asked
        rec["classification"] = level
        strict = self.levels.index(level) >= self.levels.index(self.local_from)
        aff = request.headers.get("x-session-id")
        if not aff:  # no session ID: the start of the conversation identifies it
            first = payload.get("messages")[:2] if isinstance(payload.get("messages"), list) else payload.get("prompt")
            aff = json.dumps(first, ensure_ascii=False, sort_keys=True, default=str)[:600]
        cands = self.candidates(alias, f"{key.get('id')}|{aff}")
        eligible = [c for c in cands if not strict or c["where"] == "local"]  # fallbacks obey the same rule
        if not eligible:
            raise GatewayError(403, f"ข้อมูลระดับ '{level}' ต้องส่งไปโมเดลในเครื่องเท่านั้น แต่ '{alias}' เป็นปลายทางภายนอก",
                               "classification_violation", "permission_error", "model")

        # ---- policy as code (policies.yaml) ---------------------------------------
        decision = self.policies.evaluate({
            "key": key.get("name"), "team": key.get("team"), "model": shown or alias, "classification": level,
            "endpoint": endpoint, "tools": list(A.tool_schemas(payload) or {}), "ip": rec.get("client_ip")})
        if decision["applied"]:
            guard["policy"] = decision["applied"]
        if decision["effect"] == "deny":
            raise GatewayError(403, decision["message"] or f"นโยบาย '{decision['rule']}' ไม่อนุญาตคำขอนี้", "policy_denied",
                               "permission_error", headers={"X-Policy": decision["rule"].encode("ascii", "replace").decode()})

        # ---- max_tokens ceiling ---------------------------------------------
        mt_field = "max_completion_tokens" if payload.get("max_completion_tokens") is not None else "max_tokens"
        mt = payload.get(mt_field)
        if mt is None:
            mt = route.get("default_max_tokens", route["max_tokens_cap"])
            payload["max_tokens"] = mt
        elif not isinstance(mt, int) or isinstance(mt, bool) or mt < 1:
            raise GatewayError(400, f"{mt_field} ต้องเป็นจำนวนเต็มบวก", "invalid_max_tokens", param=mt_field)
        elif mt > route["max_tokens_cap"]:
            raise GatewayError(400, f"{mt_field}={mt} เกินเพดาน {route['max_tokens_cap']} ของโมเดล '{alias}'",
                               "max_tokens_exceeded", param=mt_field)
        if decision["max_tokens"] and mt > decision["max_tokens"]:  # a policy caps this request lower than the model does
            mt = decision["max_tokens"]
            payload.pop("max_completion_tokens", None)
            payload["max_tokens"] = mt
        rec["max_tokens"] = mt
        rec["_price_alias"] = alias

        # ---- agent session: one ID ties every step of a task together ----------
        sid = request.headers.get("x-session-id")
        if sid is not None and not SESSION_RE.match(sid):
            raise GatewayError(400, "X-Session-ID ต้องเป็น A-Z a-z 0-9 . _ : - ยาว 1-128 ตัว", "invalid_session_id")
        kid = key.get("id") or 0
        rec["session_id"] = sid
        rec["_agent"] = {"session": sid, "key_id": kid, "key": key, "rid": rid, "request": request,
                         "schemas": A.tool_schemas(payload), "approval_extra": decision["approval_tools"]}
        if sid and step == 0:  # limits on steps, tokens and wall time per task
            why = await asyncio.to_thread(self.store.session_step, kid, key.get("name"), sid, self.a_session["max_steps"],
                                          self.a_session["max_total_tokens"], self.a_session["max_seconds"])
            if why == "loop":
                raise GatewayError(409, "session นี้ถูกหยุดเพราะ agent วนเรียก tool เดิมซ้ำ", "agent_loop_detected",
                                   headers={"X-Session-Stopped": "loop"})
            if why:
                # 403, not 429: retrying cannot help, so apps must not retry and should show this message
                raise GatewayError(403, f"session นี้ถูกหยุดเพราะเกินขีดจำกัดต่อ 1 งาน ({why}) เริ่มงานใหม่ (session ใหม่) "
                                        "เพื่อทำต่อ หรือให้ผู้ดูแลเพิ่มขีดจำกัด", "session_limit_exceeded",
                                   "permission_error", headers={"X-Session-Stopped": why.split(":")[0]})
        # Loop detection also works without a session ID: the conversation itself shows the repeats.
        hist = A.history_signatures(payload)
        if self.a_loop and hist and A.tail_run([sg for _, sg in hist]) >= self.a_loop:
            guard["loop"] = hist[-1][0]
            if sid:
                await asyncio.to_thread(self.store.session_stop, kid, sid, "loop")
            raise GatewayError(409, f"ตรวจพบ agent วนซ้ำ: tool '{hist[-1][0]}' ถูกเรียกด้วย arguments เดิม "
                                    f"{self.a_loop} ครั้งติดกัน", "agent_loop_detected", headers={"X-Session-Stopped": "loop"})

        chat = endpoint.endswith("/chat/completions")

        # ---- SSRF: media URLs are fetched here, never by the model server -----
        if chat:
            try:
                m = await netguard.guard_media(payload, self.media_client, self.ssrf, self.media)
            except netguard.SSRFError as e:
                guard["ssrf_blocked"] = 1
                raise GatewayError(400, f"ปฏิเสธ URL ในคำขอ: {e}", "url_not_allowed", param="messages") from None
            except netguard.MediaError as e:
                raise GatewayError(400, f"รูปในคำขอใช้ไม่ได้: {e}", "invalid_image", param="messages") from None
            if m["fetched"]:
                guard["media_fetched"] = m["fetched"]
            if m["images"]:
                guard["images"] = m["images"]
                if m["resized"]:
                    guard["images_resized"] = m["resized"]
                if route.get("modalities") and "image" not in route["modalities"]:
                    raise GatewayError(400, f"โมเดล '{alias}' ไม่รับรูปภาพ", "model_not_multimodal", param="messages")

        # ---- guardrails on the way in -----------------------------------------
        if self.g_injection != "off":
            hits = set()
            G.map_texts(payload, endpoint,
                        lambda text, role: hits.update(G.find_injection(text)) if role in ("user", "tool") else None)
            if hits:
                guard["injection"] = sorted(hits)
                if self.g_injection == "block":
                    raise GatewayError(400, "คำขอมีข้อความที่เข้าข่าย prompt injection", "prompt_injection_detected",
                                       param="messages")

        # ---- idempotency: the same key + same request never runs twice ---------
        idem_key = request.headers.get("idempotency-key")
        if idem_key is not None and shown is None:
            if not IDEM_RE.match(idem_key):
                raise GatewayError(400, "Idempotency-Key ต้องเป็นตัวอักษร ASCII ยาว 1-255 ตัว", "invalid_idempotency_key")
            claim = (key["id"] or 0, idem_key)
            digest = hashlib.sha256(endpoint.encode() + b"\n" + bytes(body)).hexdigest()
            state, row = await asyncio.to_thread(self.store.idem_begin, *claim, digest, self.idem["ttl_seconds"],
                                                 self.t["total"] + 60)
            if state == "mismatch":
                raise GatewayError(422, "Idempotency-Key นี้เคยใช้กับคำขอที่เนื้อหาต่างกัน", "idempotency_key_reused")
            if state == "in_progress":
                raise GatewayError(409, "คำขอที่ใช้ Idempotency-Key นี้กำลังทำงานอยู่ ลองใหม่อีกครั้ง",
                                   "idempotency_in_progress", headers={"Retry-After": "1"})
            if state == "replay":  # answer from the stored result: no upstream work at all
                rec.update(status=200, idem="replay", stream=int(row["media_type"] == "text/event-stream"))
                await self.finish(rec, mono0)
                return Response(self.sealer.unseal_bytes(row["body"]), media_type=row["media_type"], headers={
                    "X-Request-ID": rid, "traceparent": tp, "X-Data-Classification": level, "Idempotent-Replayed": "true"})
            rec["_idem"], rec["idem"] = claim, "new"

        stream = bool(payload.get("stream"))
        rec["stream"] = int(stream)
        wants_usage = False
        if stream:
            so = payload.get("stream_options") if isinstance(payload.get("stream_options"), dict) else {}
            wants_usage = bool(so.get("include_usage"))
            so["include_usage"] = True  # always collect usage for the log
            payload["stream_options"] = so

        # PII handling depends on where the data is going, so it is prepared per location.
        prepared = {}

        def prepare(where):
            if where not in prepared:
                mode, masker, p = self.g_pii.get(where, "detect"), G.Masker(), payload
                if mode == "mask":
                    p = copy.deepcopy(payload)
                    G.map_texts(p, endpoint, lambda text, role: masker.mask(text))
                elif mode in ("detect", "block"):
                    G.map_texts(payload, endpoint, lambda text, role: masker.scan(text))
                prepared[where] = (p, masker, mode)
            return prepared[where]

        # ---- context length --------------------------------------------------
        # Tokens never outnumber bytes, so small bodies pass without a tokenizer call.
        ctx = route["context_length"]
        tk_c = next((c for c in eligible if self.available(c["upstream"])), None)
        est = None
        if (len(body) + 512 + mt > ctx or (self.precount == "always" and len(body) < 262144 and self.flag("token_precount", key))) and tk_c:
            tk = {"model": tk_c["target"]}
            if chat:
                tk["messages"] = payload.get("messages")
                if payload.get("tools"):
                    tk["tools"] = payload["tools"]
            else:
                tk["prompt"] = payload.get("prompt")
            try:
                r = await self.clients[tk_c["upstream"]].post(
                    "/tokenize", json=tk, headers=self.upstream_headers(tk_c["upstream"], rid, tp), timeout=30)
                count = r.json().get("count") if r.status_code == 200 else None
            except Exception:  # noqa: BLE001
                count = None  # let the upstream do the final check
            if count is not None:
                rec["prompt_tokens"] = est = count
                if count + mt > ctx:
                    raise GatewayError(
                        400, f"context ยาวเกิน: prompt {count} tokens + {mt_field} {mt} > {ctx} tokens ของโมเดล '{alias}'",
                        "context_length_exceeded", param="messages")

        if self.conv_on(key):  # evidence of use: what was asked and answered, exactly as sent, encrypted at rest
            rec["_conv"] = {"request": {k: payload[k] for k in ("messages", "prompt", "tools") if k in payload}, "response": None}
        if self.dataset_on and key.get("collect_dataset") and not strict and self.flag("dataset_capture", key):  # never for confidential data
            rec["_ds"] = {"payload": {k: payload[k] for k in ("messages", "prompt", "tools") if k in payload}, "endpoint": endpoint}

        # ---- semantic cache: the same question in the same context is answered without the GPU ----
        if chat and shown is None and not strict and not guard.get("injection") and self.flag("semantic_cache", key) \
                and not prepare(eligible[0]["where"])[1].counts:
            hit, sim, cstate = await self.cache.lookup(key, alias, payload)
            if hit is not None:
                rec.update(status=200, cache=f"hit:{sim:.3f}", prompt_tokens=0, completion_tokens=0, finish_reason="stop")
                if rec.get("_conv"):
                    rec["_conv"]["response"] = ((hit.get("choices") or [{}])[0].get("message") or {}) or None
                await self.idem_end(rec)
                await self.finish(rec, mono0)
                hit = {**hit, "id": "chatcmpl-cache-" + uuid.uuid4().hex[:16], "created": int(time.time()), "model": alias}
                hdr = {"X-Request-ID": rid, "traceparent": tp, "X-Data-Classification": level, "X-Cache": "hit",
                       "X-Cache-Similarity": f"{sim:.3f}"}
                return self.as_sse(hit, alias, wants_usage, hdr) if stream else JSONResponse(hit, headers=hdr)
            if cstate is not None:
                rec["_cache"], rec["cache"] = cstate, "miss"
                rec["_hdr"] = {**rec.get("_hdr", {}), "X-Cache": "miss"}

        # ---- rate limit and quota (per key, per team, per month) -------------------
        if est is None:
            est = len(body) // 3  # no tokenizer reachable: a cautious estimate from the size
        verdict = await asyncio.to_thread(self.quota.check, key, est)
        if verdict:
            code, message, rl_headers = verdict
            if code:
                raise GatewayError(429, message, code, "insufficient_quota" if code != "rate_limit_exceeded" else "rate_limit_error",
                                   headers=rl_headers)
            rec["_rl"] = rl_headers

        try:
            return await self._dispatch(request, endpoint, key, rec, rid, tp, mono0, payload, alias, shown, eligible, prepare,
                                        stream, wants_usage, level, guard)
        except StructuredRetry as e:
            if rec.get("_so_tried") or not rec.get("_so_prompt"):
                raise
            # one more round: show the model its answer and what was wrong with it
            rec.update(status=200, prompt_tokens=e.usage.get("prompt_tokens"), completion_tokens=e.usage.get("completion_tokens"),
                       finish_reason="stop")
            guard["structured"] = f"retry: {e.why}"
            await self.idem_end(rec)
            await self.finish(rec, mono0)
            p2 = copy.deepcopy(payload)
            p2["messages"] += [{"role": "assistant", "content": e.content},
                               {"role": "user", "content": f"คำตอบก่อนหน้าใช้ไม่ได้: {e.why} ตอบใหม่ให้ถูกต้อง"}]
            rec2 = {"id": rid + ".r", "trace_id": rec["trace_id"], "ts": time.time(), "endpoint": endpoint, "client_ip": rec.get("client_ip"),
                    "stream": 0, "heartbeats": 0, "cancelled": 0, "tool_calls": 0, "guard": {}, "_so_tried": True}
            resp = await self._handle(request, endpoint, key, rec2, rid, tp, time.monotonic(),
                                      pre=(p2, json.dumps(p2, ensure_ascii=False).encode()), step=1, shown=shown or alias)
            resp.headers["X-Structured-Retry"] = "1"
            return resp

    async def _dispatch(self, request, endpoint, key, rec, rid, tp, mono0, payload, alias, shown, eligible, prepare,
                        stream, wants_usage, level, guard):
        # ---- send: primary first, then fallbacks; retry, breaker and queue per upstream ----
        deadline = mono0 + self.t["total"]
        last_err, blocked, attempts = None, None, 0
        for c in eligible:
            up, br = c["upstream"], self.breakers[c["upstream"]]
            if not self.available(up):
                continue  # known to be down: do not waste the caller's time on it
            p, masker, pii_mode = prepare(c["where"])
            if masker.counts and pii_mode == "block":
                kinds = ", ".join(G.PII_LABEL[k] for k in masker.counts)
                blocked = GatewayError(400, f"คำขอมีข้อมูลส่วนบุคคล ({kinds}) ซึ่งไม่อนุญาตให้ส่ง", "pii_detected",
                                       param="messages")
                continue
            try:  # backpressure: wait for a slot, but never in an unbounded queue
                waited = await self.limiters[up].acquire(self.queue_timeout[up], request.is_disconnected)
            except QueueFull:
                last_err = GatewayError(429, "ระบบมีคำขอรอคิวเต็มแล้ว ลองใหม่ภายหลัง", "queue_full", "rate_limit_error",
                                        headers={"Retry-After": "2"})
                continue
            except QueueTimeout:
                rec["queue_ms"] = round(rec.get("queue_ms", 0) + self.queue_timeout[up] * 1000, 1)
                last_err = GatewayError(503, f"รอคิวเกิน {self.queue_timeout[up]} วินาที ระบบกำลังรับงานเต็มกำลัง",
                                        "queue_timeout", "server_error", headers={"Retry-After": "5"})
                continue
            except ClientGone:
                rec.update(status=499, cancelled=1, error_type="client_disconnected")
                await self.idem_end(rec)
                await self.finish(rec, mono0)
                return Response(status_code=499)
            rec["queue_ms"] = round(rec.get("queue_ms", 0) + waited * 1000, 1)
            held = True
            try:
                data = json.dumps({**p, "model": c["target"]}, ensure_ascii=False).encode()
                of = G.OutputFilter(masker if pii_mode == "mask" else None, restore=self.g_pii.get("restore", True),
                                    secrets=self.g_output["secrets"], pii=self.g_output["pii"] == "mask",
                                    literals=list(self.secrets.values.values()),
                                    blocked_terms=self.g_output["blocked_terms"])
                rec["_of"] = of
                guard.pop("pii", None), guard.pop("pii_action", None)
                if masker.counts:
                    guard.update(pii=dict(masker.counts), pii_action=pii_mode)
                out_headers = {"X-Request-ID": rid, "traceparent": tp, "X-Data-Classification": level, **rec.get("_rl", {}), **rec.get("_hdr", {})}
                flags = [f for f, on in (("pii_masked", masker.counts and pii_mode == "mask"),
                                         ("pii_detected", masker.counts and pii_mode != "mask"),
                                         ("injection_suspected", guard.get("injection"))) if on]
                if flags:
                    out_headers["X-Guardrail-Flags"] = ",".join(flags)
                client = self.clients[up]
                for n in range(self.retry_max):
                    if not br.allow():
                        break
                    attempts += 1
                    rec.update(upstream=up, target=c["target"], attempts=attempts, fallback=int(not c["primary"]))
                    headers = self.upstream_headers(up, rid, tp)
                    try:
                        if stream:
                            resp = await self._stream(request, client, endpoint, data, headers, out_headers, rec, mono0,
                                                      shown or alias, c["target"], wants_usage, of, up, rid, tp,
                                                      self.limiters[up].release, br)
                            br.success()
                            held = False  # the stream owns the slot now and frees it when it ends
                            return resp
                        r = await self._post(request, client, endpoint, data, headers, rec, mono0,
                                             watch_disconnect="_idem" not in rec)
                        if isinstance(r, Response):
                            br.neutral()
                            return r  # the app disconnected
                        # 401 from upstream usually means its key was rotated: re-read the secret and try once more.
                        if r.status_code == 401 and await asyncio.to_thread(self.secrets.refresh, up):
                            r = await self._post(request, client, endpoint, data, self.upstream_headers(up, rid, tp),
                                                 rec, mono0, watch_disconnect="_idem" not in rec)
                            if isinstance(r, Response):
                                br.neutral()
                                return r
                        if r.status_code != 200:
                            raise self.upstream_error(r.status_code, r.text, c["target"], shown or alias)
                        br.success()
                        self.limiters[up].release()  # the upstream is done: do not hold its slot while post-processing
                        held = False
                        return await self._json_response(r, rec, mono0, shown or alias, of, out_headers)
                    except GatewayError as e:
                        last_err = e
                        if e.code in BREAKER_FAIL:
                            br.failure(e.code)
                        elif e.code == "upstream_overloaded":
                            br.neutral()
                        else:
                            br.success()  # it answered, even if it refused this request
                        if e.code not in FAILOVER:
                            raise
                        if e.code not in RETRY_SAME or n + 1 >= self.retry_max:
                            break
                        delay = min(self.backoff * 2 ** n, self.backoff_max) * (0.5 + random.random() / 2)  # jitter
                        if time.monotonic() + delay >= deadline:
                            break
                        await asyncio.sleep(delay)
            finally:
                if held:
                    self.limiters[up].release()

        # ---- nothing worked: say so clearly (never fail silently) ---------------
        if last_err is None and blocked is not None:
            raise blocked
        if last_err is None and self.is_resting(alias):
            raise GatewayError(503, f"โมเดล '{alias}' ถูกผู้ดูแลพักไว้ชั่วคราว ใช้โมเดลอื่นแทน หรือติดต่อผู้ดูแล", "model_resting", "server_error")
        if last_err is None and self.loading(alias):
            raise GatewayError(503, f"โมเดล '{alias}' กำลังโหลดขึ้นการ์ดจอ ใช้ได้ในอีกสักครู่", "model_loading", "server_error",
                               headers={"Retry-After": "15"})
        if last_err is None:  # every upstream is marked down or its breaker is open
            wait = [self.breakers[c["upstream"]].retry_after() for c in eligible]
            retry = max(1, math.ceil(min(w for w in wait if w > 0) if any(w > 0 for w in wait) else self.hcfg["interval"]))
            raise GatewayError(503, f"โมเดล '{alias}' ใช้งานไม่ได้ชั่วคราว: ปลายทางทั้งหมดไม่พร้อม ลองใหม่ใน {retry} วินาที",
                               "service_degraded", "server_error",
                               headers={"Retry-After": str(retry), "X-Gateway-Degraded": "1"})
        if last_err.status in (429, 502, 503, 504):
            last_err.headers.setdefault("Retry-After", "5")
        raise last_err

    async def _json_response(self, r, rec, mono0, alias, of, out_headers):
        obj = r.json()
        obj["model"] = alias  # hide the real model name
        self.check_structured(rec, obj, out_headers)
        if of.active:  # guardrails on the way out
            for ch in obj.get("choices") or []:
                msg = ch.get("message") if isinstance(ch.get("message"), dict) else ch
                for f in ("content", "reasoning", "reasoning_content", "text"):
                    if isinstance(msg.get(f), str):
                        msg[f] = of.apply(msg[f])
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    if isinstance(fn.get("arguments"), str):
                        fn["arguments"] = of.apply(fn["arguments"])
        usage = obj.get("usage") or {}
        choice = (obj.get("choices") or [{}])[0]
        rec.update(prompt_tokens=usage.get("prompt_tokens", rec.get("prompt_tokens")),
                   completion_tokens=usage.get("completion_tokens"))
        for ch in obj.get("choices") or []:  # agent safety on the tool calls the model wants to make
            msg = ch.get("message") or {}
            if msg.get("tool_calls"):
                calls = [{"id": tc.get("id"), "name": (tc.get("function") or {}).get("name") or "",
                          "arguments": (tc.get("function") or {}).get("arguments") or ""} for tc in msg["tool_calls"]]
                rec["tool_calls"] = len(calls)
                text = await self.agent_post(rec, calls)
                if text:  # not approved: the model's request is replaced by an explanation
                    msg.pop("tool_calls")
                    msg["content"], ch["finish_reason"] = text, "stop"
                else:
                    for tc, c in zip(msg["tool_calls"], calls):
                        tc.setdefault("function", {})["arguments"] = c["arguments"]
        g = rec["guard"]
        for name, on in (("X-Tool-Calls-Repaired", g.get("tool_repaired")), ("X-Tool-Calls-Invalid", len(g.get("tool_invalid") or [])),
                         ("X-Approval", g.get("approval"))):
            if on:
                out_headers[name] = str(on)
        rec.update(status=200, prompt_tokens=usage.get("prompt_tokens", rec.get("prompt_tokens")),
                   completion_tokens=usage.get("completion_tokens"),
                   finish_reason=choice.get("finish_reason"),
                   tool_calls=len((choice.get("message") or {}).get("tool_calls") or []))
        resp = JSONResponse(obj, headers=out_headers)
        answer = (choice.get("message") or {}).get("content") or choice.get("text") or ""
        if rec.get("_conv"):
            rec["_conv"]["response"] = choice.get("message") or {"role": "assistant", "content": choice.get("text") or ""}
        await self.cache_put(rec, alias, answer, choice.get("finish_reason"), bool((choice.get("message") or {}).get("tool_calls")), usage)
        await self.dataset_add(rec, answer)
        await self.idem_end(rec, resp.body, "application/json")
        await self.finish(rec, mono0)
        return resp

    # ---- phase 9 helpers -------------------------------------------------------------
    def as_sse(self, obj: dict, alias: str, wants_usage: bool, headers: dict):
        """A complete chat completion, delivered in stream form (used when the answer already exists)."""
        ch = obj["choices"][0]
        base = {"id": obj.get("id"), "object": "chat.completion.chunk", "created": obj.get("created"), "model": alias}
        delta = {k: v for k, v in (ch.get("message") or {}).items() if v is not None}
        chunks = [{**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                  {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": ch.get("finish_reason")}]}]
        if wants_usage:
            chunks.append({**base, "choices": [], "usage": obj.get("usage")})
        body = "".join("data: " + json.dumps(x, ensure_ascii=False) + "\n\n" for x in chunks) + "data: [DONE]\n\n"
        return Response(body, media_type="text/event-stream", headers={**headers, "Cache-Control": "no-cache"})

    async def cache_put(self, rec, alias, text, finish, has_tools, usage):
        state = rec.pop("_cache", None)
        if state is None or finish != "stop" or has_tools or not (text or "").strip() or rec["guard"].get("redacted"):
            return  # only complete, plain answers are worth reusing
        obj = {"object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                                         "finish_reason": "stop"}],
               "usage": {"prompt_tokens": (usage or {}).get("prompt_tokens") or 0, "completion_tokens": (usage or {}).get("completion_tokens") or 0,
                         "total_tokens": ((usage or {}).get("prompt_tokens") or 0) + ((usage or {}).get("completion_tokens") or 0)}}
        try:
            await asyncio.to_thread(self.cache.put, rec.get("key_id") or 0, alias, state, obj)
        except Exception:  # noqa: BLE001
            log.exception("cache store failed")

    def check_structured(self, rec, obj, out_headers):
        """Structured output (56): the answer must be JSON, and match the schema when one was given."""
        so = rec.get("_so")
        if so is None or not self.flag("structured_output_check", (rec.get("_agent") or {}).get("key")):
            return
        msg = ((obj.get("choices") or [{}])[0].get("message")) or {}
        if msg.get("tool_calls") or not isinstance(msg.get("content"), str):
            return
        state, why = "valid", None
        try:
            data, fixed = A.repair_json(msg["content"])
            if isinstance(so, dict):
                v = jsonschema.Draft202012Validator(so)
                errs = list(v.iter_errors(data))
                if errs:
                    data2, changed = A.coerce(data, so)
                    if changed and not list(v.iter_errors(data2)):
                        data, fixed = data2, True
                    else:
                        state, why = "invalid", f"{'/'.join(map(str, errs[0].absolute_path)) or '(root)'}: {errs[0].message}"[:200]
            if state == "valid" and fixed:
                msg["content"], state = json.dumps(data, ensure_ascii=False), "repaired"
        except ValueError:
            state, why = "invalid", "คำตอบไม่ใช่ JSON"
        rec["guard"]["structured"] = state if why is None else f"invalid: {why}"
        out_headers["X-Structured-Output"] = state
        if state == "invalid" and rec.get("_so_prompt") and not rec.get("_so_tried"):
            raise StructuredRetry(msg["content"], why, obj.get("usage") or {})
        if state == "invalid" and self.so_invalid == "reject":
            raise GatewayError(502, f"คำตอบของโมเดลไม่ตรงรูปแบบที่ขอ ({why})", "structured_output_invalid", "server_error")

    def slo_report(self, now=None):
        """Service level objectives over the window, from the request log."""
        now, c = now or time.time(), self.slo
        out = {"window_days": c["window_days"], "targets": {"availability": c["availability"], "ttft_ms": c["ttft_ms"], "ttft_percent": c["ttft_percent"]}}
        for label, since in (("window", now - c["window_days"] * 86400), ("d1", now - 86400), ("h6", now - 6 * 3600), ("h1", now - 3600)):
            # availability counts what the service is responsible for: 5xx are failures; 4xx and client cancels are not requests it failed
            r = self.store.q("""SELECT SUM(status=200 OR status>=500) total, SUM(status>=500) bad,
                                SUM(status=200 AND ttft_ms IS NOT NULL) streamed, SUM(status=200 AND ttft_ms IS NOT NULL AND ttft_ms<=?) fast
                                FROM requests WHERE ts>?""", (c["ttft_ms"], since))[0]
            total, bad, streamed, fast = (r[k] or 0 for k in ("total", "bad", "streamed", "fast"))
            avail = 100.0 * (total - bad) / total if total else None
            budget = 100.0 - c["availability"]
            out[label] = {"requests": total, "errors": bad, "availability": avail,
                          "burn_rate": None if avail is None or budget <= 0 else (100.0 - avail) / budget,
                          "ttft_within": 100.0 * fast / streamed if streamed else None, "streamed": streamed}
        w = out["window"]
        allowed = w["requests"] * (100.0 - c["availability"]) / 100.0
        out["error_budget"] = {"allowed": allowed, "used": w["errors"], "remaining_percent": None if not allowed else max(0.0, 100.0 * (1 - w["errors"] / allowed))}
        return out

    def slo_alerts(self, now):
        """Alert when the error budget is burning fast on both a short and a long window (so a blip does not page)."""
        r = self.slo_report(now)
        h1, h6 = r["h1"]["burn_rate"], r["h6"]["burn_rate"]
        if h1 is not None and h6 is not None and h1 >= 14.4 and h6 >= 6 and r["h1"]["requests"] >= 20:
            return [("slo_burn", "availability", "critical", "ใช้ error budget เร็วผิดปกติ",
                     f"1 ชม.ล่าสุดเร็วกว่าที่ยอมรับได้ {h1:.0f} เท่า (6 ชม.: {h6:.0f} เท่า) เป้าหมาย {r['targets']['availability']}%")]
        return []

    # ---- model cascade (39) -----------------------------------------------------
    def should_escalate(self, obj: dict, rule: dict, srec: dict) -> str | None:
        """Why the cheap model's answer is not good enough, or None to accept it."""
        ch = (obj.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        text = msg.get("content") or ch.get("text") or ""
        if rule.get("finish_length", True) and ch.get("finish_reason") == "length":
            return "ตอบไม่จบ (ชน max_tokens)"
        if rule.get("empty", True) and not text.strip() and not msg.get("tool_calls"):
            return "คำตอบว่าง"
        if rule.get("invalid_tool_call", True) and srec["guard"].get("tool_invalid"):
            return "tool call ไม่ตรง schema"
        if len(text.strip()) < rule.get("min_chars", 0) and not msg.get("tool_calls"):
            return "คำตอบสั้นเกินไป"
        low = text.lower()
        for ph in rule.get("phrases") or []:
            if ph.lower() in low:
                return f"โมเดลไม่มั่นใจ ('{ph}')"
        return None

    async def _cascade(self, request, endpoint, key, rec, rid, tp, mono0, payload, alias, route):
        steps, rule = route["cascade"], route.get("escalate_on") or {}
        wants_stream, wants_usage = bool(payload.get("stream")), bool((payload.get("stream_options") or {}).get("include_usage"))
        trail = []
        for i, step_alias in enumerate(steps):
            last = i == len(steps) - 1
            p = copy.deepcopy(payload)
            p["model"] = step_alias
            if not last:  # judged before anything is sent to the app, so it cannot be streamed
                p["stream"] = False
                p.pop("stream_options", None)
            srec = {"id": f"{rid}.{i + 1}", "trace_id": rec["trace_id"], "ts": time.time(), "endpoint": endpoint,
                    "client_ip": rec.get("client_ip"), "stream": 0, "heartbeats": 0, "cancelled": 0, "tool_calls": 0,
                    "guard": {}, "cascade": f"{alias}:{i + 1}/{len(steps)}"}
            t0 = time.monotonic()
            try:
                resp = await self._handle(request, endpoint, key, srec, rid, tp, t0, pre=(p, json.dumps(p).encode()),
                                          step=i, shown=alias)
            except GatewayError as e:
                srec.update(status=e.status, error_type=e.code, error_msg=e.message[:500])
                await self.finish(srec, t0)
                trail.append(f"{step_alias}: {e.code}")
                if last or e.status in (400, 401, 403, 409, 413, 422, 429):
                    raise  # the next model would refuse it for the same reason
                continue
            resp.headers["X-Cascade-Step"] = f"{i + 1}/{len(steps)}"
            resp.headers["X-Cascade-Model"] = step_alias
            if last or not isinstance(resp, JSONResponse):
                return resp
            obj = json.loads(resp.body)
            why = self.should_escalate(obj, rule, srec)
            if why:
                trail.append(f"{step_alias}: {why}")
                log.info(json.dumps({"cascade": alias, "escalate_from": step_alias, "reason": why, "id": rid}, ensure_ascii=False))
                continue
            if not wants_stream:
                return resp
            # the app asked for a stream: hand the accepted answer over in stream form
            ch = obj["choices"][0]
            base = {"id": obj.get("id"), "object": "chat.completion.chunk", "created": obj.get("created"), "model": alias}
            delta = {k: v for k, v in (ch.get("message") or {}).items() if v is not None}
            for n, tc in enumerate(delta.get("tool_calls") or []):
                tc["index"] = n
            parts = [{**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                     {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": ch.get("finish_reason")}]}]
            if wants_usage:
                parts.append({**base, "choices": [], "usage": obj.get("usage")})
            sse = "".join("data: " + json.dumps(x, ensure_ascii=False) + "\n\n" for x in parts) + "data: [DONE]\n\n"
            return Response(sse, media_type="text/event-stream", headers={k: v for k, v in resp.headers.items()
                                                                           if k.lower().startswith("x-") or k.lower() == "traceparent"})
        raise GatewayError(502, "cascade ไม่มีโมเดลใดตอบได้: " + "; ".join(trail), "cascade_failed", "server_error")

    async def run_internal(self, key, endpoint, payload, rid):
        """Run one request through the whole pipeline on the gateway's own behalf. -> (status, body bytes)"""
        mono0, trace = time.monotonic(), secrets.token_hex(16)
        tp = f"00-{trace}-{secrets.token_hex(8)}-01"
        rec = {"id": rid, "trace_id": trace, "ts": time.time(), "endpoint": endpoint, "client_ip": None,
               "stream": 0, "heartbeats": 0, "cancelled": 0, "tool_calls": 0, "guard": {}}
        try:
            resp = await self._handle(self.internal_request(), endpoint, key, rec, rid, tp, mono0,
                                      pre=(payload, json.dumps(payload, ensure_ascii=False).encode()))
            return resp.status_code, resp.body
        except GatewayError as e:
            rec.update(status=e.status, error_type=e.code, error_msg=e.message[:500])
            await self.idem_end(rec)
            await self.finish(rec, mono0)
            return e.status, json.dumps(error_body(e.message, e.code, e.type, e.param), ensure_ascii=False).encode()

    def internal_request(self, headers: dict | None = None):
        """A request object for work the gateway starts itself (batch items): it never disconnects."""
        async def receive():
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}
        scope = {"type": "http", "method": "POST", "path": "/internal", "query_string": b"", "client": None,
                 "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
        return Request(scope, receive)

    async def agent_post(self, rec, calls):
        """Checks on tool calls the model produced: schema (26), loops (29), human approval (30).
        Rewrites `calls` in place when arguments are repaired. -> replacement text if the calls must not go
        ahead, else None. Raises GatewayError for invalid calls (reject mode) and loops."""
        ag, guard = rec.get("_agent"), rec["guard"]
        if not ag or not calls:
            return None
        if self.a_mode != "off" and ag["schemas"] is not None and self.flag("tool_validation", ag["key"]):
            report = A.check_tool_calls(calls, ag["schemas"])
            if report["repaired"]:
                guard["tool_repaired"] = guard.get("tool_repaired", 0) + report["repaired"]
            if report["invalid"]:
                guard["tool_invalid"] = report["invalid"]
                if self.a_mode == "reject":
                    bad = report["invalid"][0]
                    raise GatewayError(502, f"โมเดลสร้าง tool call ที่ไม่ตรง schema ({bad['tool']}: {bad['error']})",
                                       "tool_call_invalid", "server_error")
        if ag["session"] and self.a_loop:
            sigs = [A.signature(c["name"], c["arguments"]) for c in calls]
            if await asyncio.to_thread(self.store.session_tools, ag["key_id"], ag["session"], sigs, self.a_loop):
                guard["loop"] = calls[-1]["name"]
                raise GatewayError(409, f"ตรวจพบ agent วนซ้ำ: tool '{calls[-1]['name']}' ถูกเรียกด้วย arguments เดิม "
                                        f"{self.a_loop} ครั้งติดกัน", "agent_loop_detected",
                                   headers={"X-Session-Stopped": "loop"})
        risky = [c for c in calls if any(fnmatch.fnmatchcase(c["name"], p)
                                         for p in self.a_approval_tools + ag.get("approval_extra", []))]
        if risky:
            status, reason = await self.await_approval(ag["key"], ag["session"], ag["rid"], "chat", risky,
                                                       ag["request"].is_disconnected)
            guard["approval"] = status
            if status != "approved":
                names = ", ".join(f"`{c['name']}`" for c in risky)
                why = {"rejected": "ผู้อนุมัติปฏิเสธ", "expired": "หมดเวลารออนุมัติ"}.get(status, status)
                return f"ไม่ได้ดำเนินการเรียก tool {names}: {why}" + (f" ({reason})" if reason else "")
        return None

    async def await_approval(self, key, sid, rid, source, calls, is_disconnected):
        """Ask a human and wait. -> (approved | rejected | expired, reason)"""
        detail = json.dumps([{"tool": c["name"], "arguments": c["arguments"]} for c in calls], ensure_ascii=False)
        tok = await asyncio.to_thread(self.store.approval_create, key, sid, rid, source,
                                      ", ".join(c["name"] for c in calls), self.seal(detail), self.a_approval_wait)
        link = f"{self.notifier.public_url}/approve/{tok}" if self.notifier.public_url else None
        text = "\n".join(f"• {c['name']}({c['arguments'][:300]})" for c in calls)
        asyncio.create_task(self.notifier.send(
            "ขออนุมัติการเรียก tool", f"แอป: {key.get('name')}" + (f" · session: {sid}" if sid else "") + f"\n{text}"
            f"\nหมดเวลาใน {self.a_approval_wait} วินาที", link))
        self.event("approval_requested", None, f"{key.get('name')}: {', '.join(c['name'] for c in calls)}")
        end = time.monotonic() + self.a_approval_wait
        while time.monotonic() < end:
            row = await asyncio.to_thread(self.store.approval_get, tok)
            if row["status"] != "pending":
                return row["status"], row["reason"]
            if await is_disconnected():
                await asyncio.to_thread(self.store.approval_decide, tok, "cancelled", "system", "ผู้เรียกยกเลิก")
                raise GatewayError(499, "ผู้เรียกยกเลิกระหว่างรออนุมัติ", "client_disconnected")
            await asyncio.sleep(0.5)
        await asyncio.to_thread(self.store.approval_decide, tok, "expired", "system")
        return "expired", None

    def seal(self, text) -> bytes:
        """Encrypt content before it is stored (see crypto.py)."""
        return self.sealer.seal(text)

    def unseal(self, blob) -> str:
        return self.sealer.unseal(blob)

    def conv_on(self, key: dict) -> bool:
        """Is this request's text kept in the conversation log? config: conversations.enabled, keys: all | selected, playground."""
        c = self.conv
        if not c["enabled"]:
            return False
        if not key.get("id"):
            return bool(c["playground"])  # the console's own playground
        return c["keys"] == "all" or bool(key.get("log_conversations"))

    async def conv_add(self, rec, conv: dict):
        """One conversation row per request, sealed with the log key; readable only by admins through the console (each read is audited)."""
        try:
            body = {**conv, "error": None if rec.get("status") == 200 else {"status": rec.get("status"), "type": rec.get("error_type"), "message": rec.get("error_msg")},
                    "finish_reason": rec.get("finish_reason"), "cancelled": bool(rec.get("cancelled"))}
            await asyncio.to_thread(self.store.x, "INSERT INTO conversations(ts,request_id,key_id,key_name,model,status,body) VALUES(?,?,?,?,?,?,?)",
                                    (rec.get("ts") or time.time(), rec.get("id"), rec.get("key_id"), rec.get("key_name"), rec.get("model"), rec.get("status"),
                                     self.seal(json.dumps(body, ensure_ascii=False))))
        except Exception:  # noqa: BLE001
            log.exception("conversation log failed")

    async def dataset_add(self, rec, completion: str):
        """Keep a training sample for keys that opted in: prompt and answer with personal data masked out."""
        ds = rec.pop("_ds", None)
        if not ds or not completion:
            return
        try:
            masker, sample = G.Masker(), copy.deepcopy(ds["payload"])
            G.map_texts(sample, ds["endpoint"], lambda text, role: masker.mask(text))
            row = {k: sample[k] for k in ("messages", "prompt", "tools") if k in sample}
            row["completion"] = masker.mask(completion)
            await asyncio.to_thread(self.store.x, "INSERT INTO dataset(ts,key_id,key_name,model,request_id,sample) VALUES(?,?,?,?,?,?)",
                                    (time.time(), rec.get("key_id"), rec.get("key_name"), rec.get("model"), rec.get("id"),
                                     self.seal(json.dumps(row, ensure_ascii=False))))
        except Exception:  # noqa: BLE001
            log.exception("dataset capture failed")

    async def _post(self, request, client, endpoint, data, headers, rec, mono0, watch_disconnect=True):
        """One non-streaming upstream call that is abandoned as soon as the app goes away."""
        self.inflight += 1
        task = asyncio.create_task(client.post(
            endpoint, content=data, headers=headers,
            timeout=httpx.Timeout(None, connect=self.t["connect"], pool=self.t["connect"])))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.5)
                if done:
                    break
                # App went away: stop the GPU work - unless it sent an Idempotency-Key, in which case
                # the work finishes and its result waits for the retry instead of being done twice.
                if watch_disconnect and await request.is_disconnected():
                    task.cancel()
                    rec.update(status=499, cancelled=1, error_type="client_disconnected")
                    await self.finish(rec, mono0)
                    return Response(status_code=499)
                if time.monotonic() - mono0 > self.t["total"]:
                    task.cancel()
                    raise GatewayError(504, f"เกินเวลารวม {self.t['total']} วินาที", "total_timeout", "server_error")
            try:
                r = task.result()
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                raise GatewayError(502, "ติดต่อ upstream ไม่ได้", "upstream_unavailable", "server_error") from None
            except httpx.HTTPError:
                raise GatewayError(502, "การเชื่อมต่อกับ upstream ขาดระหว่างทาง", "upstream_error", "server_error") from None
        finally:
            if not task.done():
                task.cancel()
            self.inflight -= 1
        return r

    # ---- streaming -----------------------------------------------------------
    async def _stream(self, request, client, endpoint, data, headers, out_headers,
                      rec, mono0, alias, target, wants_usage, of, upstream, rid, tp, on_close, breaker):
        t = self.t
        self.inflight += 1
        try:
            for attempt in (0, 1):
                req = client.build_request("POST", endpoint, content=data, headers=headers,
                                           timeout=httpx.Timeout(None, connect=t["connect"], pool=t["connect"]))
                r = await asyncio.wait_for(client.send(req, stream=True), timeout=t["first_token"])
                if r.status_code == 401 and attempt == 0 and await asyncio.to_thread(self.secrets.refresh, upstream):
                    await r.aclose()  # upstream key was rotated: retry once with the new one
                    headers = self.upstream_headers(upstream, rid, tp)
                    continue
                break
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            self.inflight -= 1
            raise GatewayError(502, "ติดต่อ upstream ไม่ได้", "upstream_unavailable", "server_error") from None
        except (asyncio.TimeoutError, httpx.TimeoutException):
            self.inflight -= 1
            raise GatewayError(504, f"upstream ไม่ตอบภายใน {t['first_token']} วินาที", "first_token_timeout",
                               "server_error") from None
        except httpx.HTTPError:
            self.inflight -= 1
            raise GatewayError(502, "การเชื่อมต่อกับ upstream ขาดระหว่างทาง", "upstream_error", "server_error") from None
        if r.status_code != 200:
            text = (await r.aread()).decode("utf-8", "replace")
            await r.aclose()
            self.inflight -= 1
            raise self.upstream_error(r.status_code, text, target, alias)

        def sse(obj) -> bytes:
            return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()

        sf = G.StreamFilter(of) if of.active else None

        def put(d, k, text):
            if not text:
                return
            if k[1] == "tool":
                for tc in d.setdefault("tool_calls", []):
                    if tc.get("index", 0) == k[2]:
                        fn = tc.setdefault("function", {})
                        fn["arguments"] = (fn.get("arguments") or "") + text
                        return
                d["tool_calls"].append({"index": k[2], "function": {"arguments": text}})
            else:
                d[k[1]] = (d.get(k[1]) or "") + text

        def guard_chunk(obj):
            """Filter the text of one chunk; text that might still become a match waits in a buffer."""
            for c in obj.get("choices") or []:
                i = c.get("index", 0)
                d = c["delta"] if isinstance(c.get("delta"), dict) else c
                touched = []
                for f in ("content", "reasoning", "reasoning_content", "text"):
                    if isinstance(d.get(f), str) and d[f]:
                        d[f] = sf.feed((i, f), d[f])
                        touched.append((i, f))
                for tc in d.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                        k = (i, "tool", tc.get("index", 0))
                        fn["arguments"] = sf.feed(k, fn["arguments"])
                        touched.append(k)
                fin = c.get("finish_reason")
                if touched or fin:
                    for k in sf.pending():  # the model moved on to another field, or finished
                        if k[0] == i and (fin or k not in touched):
                            put(d, k, sf.flush(k))

        async def gen():
            q: asyncio.Queue = asyncio.Queue()

            async def reader():
                try:
                    async for line in r.aiter_lines():
                        await q.put(("line", line))
                    await q.put(("end", None))
                except Exception as e:  # noqa: BLE001
                    await q.put(("err", e))

            task = asyncio.create_task(reader())
            first = None
            last_data = last_sent = time.monotonic()
            seen_tools = set()
            meta = {}
            # With tools in play, tool calls are held until complete so they can be checked before the app acts on them.
            tbuf = {} if (rec.get("_agent") or {}).get("schemas") is not None else None
            said = [] if rec.get("_ds") or rec.get("_cache") or rec.get("_conv") else None  # answer text, kept for dataset capture / cache / conversation log
            rec["status"] = 200

            def tail_chunk() -> bytes:
                """Text still waiting in the filter when the stream stops, filtered and released."""
                if not sf or not sf.pending():
                    return b""
                tail = {}
                for k in sf.pending():
                    put(tail.setdefault(k[0], {}), k, sf.flush(k))
                shape = {k: v for k, v in meta.items() if k != "_chat"}
                return sse({**shape, "choices": [
                    {"index": i, **({"delta": d} if meta.get("_chat", True) else d), "finish_reason": None}
                    for i, d in tail.items() if d]})

            def fail(status, code, message):
                rec.update(status=status, error_type=code, error_msg=message)
                return tail_chunk() + sse(error_body(message, code, "server_error")) + b"data: [DONE]\n\n"

            try:
                while True:
                    now = time.monotonic()
                    if first is None:
                        left, kind = mono0 + t["first_token"] - now, "first_token"
                    else:
                        left, kind = last_data + t["idle"] - now, "idle"
                    if mono0 + t["total"] - now < left:
                        left, kind = mono0 + t["total"] - now, "total"
                    if left <= 0:
                        yield fail(504, f"{kind}_timeout", f"หมดเวลา ({kind}) รอ upstream เกิน {t[kind]} วินาที")
                        return
                    try:
                        typ, val = await asyncio.wait_for(q.get(), timeout=min(1.0, left))
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            rec.update(status=499, cancelled=1, error_type="client_disconnected")
                            return
                        if time.monotonic() - last_sent >= t["heartbeat"]:
                            rec["heartbeats"] += 1
                            last_sent = time.monotonic()
                            yield b": ping\n\n"  # SSE comment: keeps proxies and clients from dropping the stream
                        continue
                    if typ == "end":
                        yield fail(502, "upstream_error", "upstream ปิดการเชื่อมต่อก่อนส่งข้อมูลครบ")
                        return
                    if typ == "err":
                        yield fail(502, "upstream_error", "การเชื่อมต่อกับ upstream ขาดระหว่าง stream")
                        return
                    if not val.startswith("data:"):
                        continue
                    payload = val[5:].strip()
                    if payload == "[DONE]":
                        yield tail_chunk()  # stream ended without a finish chunk
                        yield b"data: [DONE]\n\n"
                        return
                    try:
                        obj = json.loads(payload)
                    except ValueError:
                        continue
                    last_data = time.monotonic()
                    if obj.get("error"):
                        rec.update(status=502, error_type="upstream_error", error_msg=str(obj["error"])[:500])
                    usage = obj.get("usage")
                    if usage:
                        rec.update(prompt_tokens=usage.get("prompt_tokens"),
                                   completion_tokens=usage.get("completion_tokens"))
                    choices = obj.get("choices") or []
                    if not wants_usage:
                        if usage and not choices:
                            continue  # usage-only chunk the app did not ask for
                        obj.pop("usage", None)
                    if "model" in obj:
                        obj["model"] = alias
                    for c in choices:
                        d = c.get("delta") or {}
                        if first is None and (d.get("content") or d.get("reasoning") or d.get("reasoning_content")
                                              or d.get("tool_calls") or c.get("text")):
                            first = time.monotonic()
                            rec["ttft_ms"] = round((first - mono0) * 1000, 1)
                        for tc in d.get("tool_calls") or []:
                            seen_tools.add(tc.get("index", 0))
                        if c.get("finish_reason"):
                            rec["finish_reason"] = c["finish_reason"]
                    if sf and choices:
                        meta = {k: obj[k] for k in ("id", "object", "created", "model") if k in obj}
                        meta["_chat"] = "delta" in choices[0]
                        guard_chunk(obj)
                    for c in (choices if tbuf is not None else ()):
                        d, i = c.get("delta") or {}, c.get("index", 0)
                        for tc in d.pop("tool_calls", None) or []:
                            e = tbuf.setdefault((i, tc.get("index", 0)), {"id": None, "name": "", "arguments": ""})
                            fn = tc.get("function") or {}
                            e["id"] = tc.get("id") or e["id"]
                            e["name"] += fn.get("name") or ""
                            e["arguments"] += fn.get("arguments") or ""
                        mine = sorted(k for k in tbuf if k[0] == i)
                        if not (c.get("finish_reason") and mine):
                            continue
                        calls = [tbuf.pop(k) for k in mine]
                        check = asyncio.create_task(self.agent_post(rec, calls))
                        while not (await asyncio.wait({check}, timeout=t["heartbeat"]))[0]:
                            if await request.is_disconnected():
                                check.cancel()
                                rec.update(status=499, cancelled=1, error_type="client_disconnected")
                                return
                            rec["heartbeats"] += 1
                            yield b": ping\n\n"  # e.g. while a human decides on an approval
                        try:
                            text = check.result()
                        except GatewayError as e:
                            yield fail(e.status, e.code, e.message)
                            return
                        if text:
                            d["content"] = (d.get("content") or "") + text
                            c["finish_reason"] = rec["finish_reason"] = "stop"
                        else:
                            d["tool_calls"] = [{"index": n, "id": x["id"], "type": "function",
                                                "function": {"name": x["name"], "arguments": x["arguments"]}}
                                               for n, x in enumerate(calls)]
                        c["delta"] = d
                    if said is not None:
                        said += [(c.get("delta") or {}).get("content") or c.get("text") or "" for c in choices if c.get("index", 0) == 0]
                    if rec.get("_conv"):  # a reasoning model thinks before it answers: kept as well, so a cut-off answer can be explained
                        rec["_conv"].setdefault("_think", []).extend((c.get("delta") or {}).get("reasoning") or (c.get("delta") or {}).get("reasoning_content") or ""
                                                                    for c in choices if c.get("index", 0) == 0)
                    last_sent = time.monotonic()
                    yield sse(obj)
            except (asyncio.CancelledError, GeneratorExit):
                rec.update(status=499, cancelled=1, error_type="client_disconnected")
                raise
            finally:
                rec["tool_calls"] = len(seen_tools)
                self.inflight -= 1
                on_close()  # give the queue slot back
                if rec.get("status") in (502, 504):
                    breaker.failure(rec.get("error_type") or "stream")  # died after it had started answering
                task.cancel()
                with anyio.CancelScope(shield=True):
                    try:
                        await r.aclose()  # closing the connection makes the upstream abort generation
                    except Exception:  # noqa: BLE001
                        pass
                    if said is not None and rec.get("_conv"):
                        think = "".join(rec["_conv"].pop("_think", []))
                        rec["_conv"]["response"] = {"role": "assistant", "content": "".join(said), **({"reasoning": think} if think else {}),
                                                    **({"tool_calls": len(seen_tools)} if seen_tools else {})}
                    if said is not None and rec.get("status") == 200:
                        await self.cache_put(rec, alias, "".join(said), rec.get("finish_reason"), bool(seen_tools),
                                             {"prompt_tokens": rec.get("prompt_tokens"), "completion_tokens": rec.get("completion_tokens")})
                        await self.dataset_add(rec, "".join(said))
                    await self.finish(rec, mono0)

        async def remember(agen):
            """With an Idempotency-Key, keep a complete stream so a retry can be answered from it."""
            parts, size = [], 0
            try:
                async for chunk in agen:
                    if parts is not None and not chunk.startswith(b": ping"):
                        parts.append(chunk)
                        size += len(chunk)
                        if size > self.idem["max_stream_bytes"]:
                            parts = None
                    yield chunk
                if parts is not None and rec.get("status") == 200:
                    await self.idem_end(claim, b"".join(parts), "text/event-stream")
            finally:
                with anyio.CancelScope(shield=True):
                    await self.idem_end(claim)  # not completed: free the key so a retry runs again

        claim = {"_idem": rec.pop("_idem")} if "_idem" in rec else None
        body = remember(gen()) if claim else gen()
        return StreamingResponse(body, media_type="text/event-stream",
                                 headers={**out_headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
