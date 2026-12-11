"""Alerting and anomaly detection. Rules are evaluated on a timer by one gateway instance (the one
holding the lease); a rule that starts being true opens an alert and notifies, a rule that stops
being true resolves it. Nothing here touches the request path."""
import asyncio
import json
import logging
import ssl
import time

log = logging.getLogger("gateway")
DEFAULTS = {
    "enabled": True, "interval": 30, "repeat_minutes": 60,
    "error_rate": {"window": 300, "min_requests": 20, "percent": 20},
    "ttft_p95": {"window": 300, "min_requests": 20, "ms": 5000},
    "queue": {"percent": 80},
    "cert_days": 30,
    "anomaly": {"window": 600, "rate_factor": 5, "rate_min": 50, "token_factor": 5, "token_min": 50000,
                "auth_failures": 20, "error_percent": 50, "error_min": 20, "new_ip": True},
}
SEV = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


def merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def anomalies(store, cfg: dict, now: float | None = None):
    """Unusual usage, per app key or per source IP. -> [(rule, key, severity, title, detail)]"""
    now, a, out = now or time.time(), cfg, []
    w = a["window"]
    recent = store.q("""SELECT key_id, key_name, COUNT(*) n, SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)) tok,
                        SUM(CASE WHEN status>=500 THEN 1 ELSE 0 END) err
                        FROM requests WHERE ts>? AND key_id IS NOT NULL GROUP BY key_id""", (now - w,))
    base = {r["key_id"]: r for r in store.q(
        """SELECT key_id, COUNT(*) n, SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)) tok, MIN(ts) first
           FROM requests WHERE ts>? AND ts<=? AND key_id IS NOT NULL GROUP BY key_id""", (now - 86400 - w, now - w))}
    for r in recent:
        b = base.get(r["key_id"])
        name = r["key_name"] or str(r["key_id"])
        if b and now - w - b["first"] >= 3600:  # needs at least an hour of history to call something unusual
            windows = max(1.0, (now - w - b["first"]) / w)
            avg_n, avg_t = b["n"] / windows, (b["tok"] or 0) / windows
            if r["n"] >= a["rate_min"] and r["n"] > a["rate_factor"] * max(avg_n, 1):
                out.append(("anomaly_rate", name, "warning", f"แอป {name} ส่งคำขอมากผิดปกติ",
                            f"{r['n']} คำขอใน {w // 60} นาที (ปกติเฉลี่ย {avg_n:.1f})"))
            if (r["tok"] or 0) >= a["token_min"] and (r["tok"] or 0) > a["token_factor"] * max(avg_t, 1):
                out.append(("anomaly_tokens", name, "warning", f"แอป {name} ใช้ token มากผิดปกติ",
                            f"{r['tok']:,} token ใน {w // 60} นาที (ปกติเฉลี่ย {avg_t:,.0f})"))
        if r["n"] >= a["error_min"] and r["err"] * 100 >= a["error_percent"] * r["n"]:
            out.append(("anomaly_errors", name, "warning", f"แอป {name} เจอข้อผิดพลาดสูงผิดปกติ",
                        f"ผิดพลาด {r['err']} จาก {r['n']} คำขอใน {w // 60} นาที"))
    for r in store.q("""SELECT client_ip, COUNT(*) tries FROM requests WHERE ts>? AND error_type IN ('invalid_api_key','missing_api_key')
                        GROUP BY client_ip HAVING COUNT(*)>=?""", (now - w, a["auth_failures"])):
        out.append(("anomaly_auth", r["client_ip"] or "?", "critical", f"พยายามใช้ API key ผิดซ้ำจาก {r['client_ip']}",
                    f"{r['tries']} ครั้งใน {w // 60} นาที อาจเป็นการเดา key"))
    if a.get("new_ip"):
        for r in store.q("""SELECT r.key_id, r.key_name, r.client_ip FROM requests r
                            WHERE r.ts>? AND r.key_id IS NOT NULL AND r.client_ip IS NOT NULL GROUP BY r.key_id, r.client_ip
                            HAVING NOT EXISTS (SELECT 1 FROM requests o WHERE o.key_id=r.key_id AND o.client_ip=r.client_ip
                                               AND o.ts<=? AND o.ts>?)
                               AND EXISTS (SELECT 1 FROM requests o WHERE o.key_id=r.key_id AND o.ts<=? AND o.ts>?)""",
                         (now - w, now - w, now - 7 * 86400, now - 86400, now - 7 * 86400)):
            name = r["key_name"] or str(r["key_id"])
            out.append(("anomaly_new_ip", f"{name}@{r['client_ip']}", "info", f"แอป {name} ถูกเรียกจาก IP ใหม่",
                        f"{r['client_ip']} ไม่เคยใช้ key นี้ใน 7 วันที่ผ่านมา"))
    return out


class Alerter:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = merge(DEFAULTS, gw.cfg.get("alerts"))
        self.extra_rules = []  # later phases add their own checks (budgets, SLO burn)

    def conditions(self):
        """Everything that is wrong right now. -> [(rule, key, severity, title, detail)]"""
        gw, c, now, out = self.gw, self.cfg, time.time(), []
        for name, st in gw.hstate.items():
            if st["healthy"] is False:
                out.append(("upstream_down", name, "critical", f"ปลายทาง {name} ล่ม", gw.health[name].get("detail", "")))
        for name, b in gw.breakers.items():
            if b.state == "open":
                out.append(("breaker_open", name, "critical", f"Circuit breaker ของ {name} เปิด", f"ล้มติดกัน {b.fails} ครั้ง"))
            lim = gw.limiters[name]
            if lim.max_queue and lim.queued * 100 >= c["queue"]["percent"] * lim.max_queue:
                out.append(("queue_saturated", name, "warning", f"คิวของ {name} ใกล้เต็ม", f"{lim.queued}/{lim.max_queue} รายการรอคิว"))
        for alias in sorted(gw.degraded):
            out.append(("degraded", alias, "critical", f"โมเดล {alias} อยู่ในโหมดลดระดับ", "ไม่มีปลายทางที่ใช้งานได้ คำขอได้รับ 503"))
        e = c["error_rate"]
        r = gw.store.q("SELECT COUNT(*) n, SUM(CASE WHEN status>=500 THEN 1 ELSE 0 END) err FROM requests WHERE ts>?", (now - e["window"],))[0]
        if r["n"] >= e["min_requests"] and (r["err"] or 0) * 100 >= e["percent"] * r["n"]:
            out.append(("error_rate", "all", "critical", "อัตราผิดพลาดสูง", f"ผิดพลาด {r['err']} จาก {r['n']} คำขอใน {e['window'] // 60} นาที"))
        t = c["ttft_p95"]
        vals = sorted(x["ttft_ms"] for x in gw.store.q("SELECT ttft_ms FROM requests WHERE ts>? AND status=200 AND ttft_ms IS NOT NULL",
                                                       (now - t["window"],)))
        if len(vals) >= t["min_requests"] and vals[int(0.95 * (len(vals) - 1))] >= t["ms"]:
            out.append(("ttft_slow", "all", "warning", "รอ token แรกนานผิดปกติ", f"p95 = {vals[int(0.95 * (len(vals) - 1))]:.0f} ms"))
        cert = (gw.cfg.get("tls") or {}).get("cert_file")
        if cert:
            try:
                left = (ssl.cert_time_to_seconds(ssl._ssl._test_decode_cert(cert)["notAfter"]) - now) / 86400  # noqa: SLF001
                if left < c["cert_days"]:
                    out.append(("cert_expiry", "gateway", "warning", "ใบรับรอง TLS ใกล้หมดอายุ", f"เหลือ {left:.0f} วัน"))
            except Exception:  # noqa: BLE001
                pass
        for name, m in gw.secrets.meta.items():
            if m.get("error") and not name.startswith("notify."):
                out.append(("secret_error", name, "critical", f"อ่าน secret ของ {name} ไม่ได้", str(m["error"])))
        out += anomalies(gw.store, c["anomaly"], now)
        for fn in self.extra_rules:
            out += fn(now)
        return out

    def tick(self):
        """Compare what is wrong now with the open alerts. -> [(kind, alert row)] to notify about."""
        store, now, todo = self.gw.store, time.time(), []
        current = {(r, k): (sev, title, detail) for r, k, sev, title, detail in self.conditions()}
        open_ = {(a["rule"], a["key"]): a for a in store.q("SELECT * FROM alerts WHERE state='firing'")}
        for rk, (sev, title, detail) in current.items():
            a = open_.get(rk)
            if a is None:
                n = store.x("INSERT INTO alerts(ts,rule,key,severity,title,detail,state,notified_at) VALUES(?,?,?,?,?,?,'firing',?)",
                            (now, rk[0], rk[1], sev, title, detail, now))
                todo.append(("fire", {"n": n, "rule": rk[0], "key": rk[1], "severity": sev, "title": title, "detail": detail}))
            else:
                store.x("UPDATE alerts SET detail=?,last_seen=? WHERE n=?", (detail, now, a["n"]))
                if sev != "info" and now - (a["notified_at"] or 0) >= self.cfg["repeat_minutes"] * 60:
                    store.x("UPDATE alerts SET notified_at=? WHERE n=?", (now, a["n"]))
                    todo.append(("repeat", dict(a, detail=detail)))
        for rk, a in open_.items():
            if rk not in current:
                store.x("UPDATE alerts SET state='resolved',resolved_at=? WHERE n=?", (now, a["n"]))
                todo.append(("resolve", a))
        return todo

    async def loop(self, owner: str):
        if not self.cfg["enabled"]:
            return
        while True:
            await asyncio.sleep(self.cfg["interval"])
            try:
                # only one gateway instance evaluates and notifies, so alerts are not duplicated
                if not await asyncio.to_thread(self.gw.store.lease, "alerts", owner, self.cfg["interval"] * 3):
                    continue
                for kind, a in await asyncio.to_thread(self.tick):
                    head = {"fire": SEV.get(a["severity"], ""), "repeat": SEV.get(a["severity"], "") + " (ยังไม่หาย)", "resolve": "✅ กลับสู่ปกติ:"}[kind]
                    log.warning(json.dumps({"alert": kind, "rule": a["rule"], "key": a["key"], "title": a["title"]}, ensure_ascii=False))
                    if a["severity"] != "info" or kind == "fire":
                        await self.gw.notifier.send(f"{head} {a['title']}", a["detail"] or "",
                                                    f"{self.gw.notifier.public_url}/#alerts" if self.gw.notifier.public_url else None)
            except Exception:  # noqa: BLE001
                log.exception("alert loop failed")
