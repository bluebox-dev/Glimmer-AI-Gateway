"""Rate limits, monthly quotas and cost. Counters live in the shared database, so several
gateway instances enforce one limit together."""
import datetime
import json
import time
import zoneinfo


def month_start(tz: str, now: float | None = None) -> float:
    d = datetime.datetime.fromtimestamp(now or time.time(), zoneinfo.ZoneInfo(tz))
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


class Quota:
    def __init__(self, gw):
        self.gw, self.store = gw, gw.store
        b = gw.cfg.get("billing") or {}
        self.currency, self.tz = b.get("currency", "THB"), gw.cfg.get("timezone", "Asia/Bangkok")
        self.warn = b.get("warn_percent", 80)
        self.cache = {}
        self._defaults = (0.0, {})

    def price(self, alias: str):
        p = (self.gw.models.get(alias) or {}).get("price") or {}
        return float(p.get("input", 0)), float(p.get("output", 0))

    def cost(self, alias, prompt, completion) -> float:
        pin, pout = self.price(alias)
        return round(((prompt or 0) * pin + (completion or 0) * pout) / 1e6, 6)

    def defaults(self, fresh=False) -> dict:
        """Rate limits for keys that have none of their own ({"rpm": .., "tpm": ..}); set from the Team page."""
        if fresh or time.time() - self._defaults[0] > 3:  # shared through the database, so every instance follows
            row = self.store.q("SELECT v FROM kv WHERE k='default_limits'")
            try:
                val = json.loads(row[0]["v"]) if row else {}
            except ValueError:
                val = {}
            self._defaults = (time.time(), {k: int(v) for k, v in val.items() if k in ("rpm", "tpm") and v})
        return self._defaults[1]

    def set_defaults(self, rpm, tpm) -> dict:
        val = {k: int(v) for k, v in (("rpm", rpm), ("tpm", tpm)) if v}
        self.store.x("INSERT OR REPLACE INTO kv(k,v) VALUES('default_limits',?)", (json.dumps(val),))
        return self.defaults(fresh=True)

    def rate_for(self, key: dict):
        """(requests/minute, tokens/minute) in force for a key: its own value, else the default."""
        d = self.defaults() if key.get("id") is not None else {}
        return key.get("rpm") or d.get("rpm"), key.get("tpm") or d.get("tpm")

    def usage(self, kind: str, name, fresh=False):
        """(tokens, cost) used this calendar month by one key ("key", id) or one team ("team", name)."""
        ck, now = (kind, name), time.time()
        hit = self.cache.get(ck)
        if hit and not fresh and now - hit[0] < 10:
            return hit[1]
        col = "key_id" if kind == "key" else "team"
        r = self.store.q(f"SELECT COALESCE(SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)),0) t, COALESCE(SUM(cost),0) c "
                         f"FROM requests WHERE {col}=? AND ts>=?", (name, month_start(self.tz, now)))[0]
        self.cache[ck] = (now, (r["t"], r["c"]))
        return self.cache[ck][1]

    def limits_for(self, key):
        """Every monthly limit that applies to this key: its own and its team's."""
        out = []
        if key.get("id") is not None and (key.get("monthly_tokens") or key.get("monthly_budget")):
            out.append(("key", key["id"], key.get("name"), key.get("monthly_tokens"), key.get("monthly_budget")))
        if key.get("team"):
            t = self.store.q("SELECT * FROM teams WHERE name=?", (key["team"],))
            if t and (t[0]["monthly_tokens"] or t[0]["monthly_budget"]):
                out.append(("team", key["team"], key["team"], t[0]["monthly_tokens"], t[0]["monthly_budget"]))
        return out

    def check(self, key, tokens: int):
        """Called in a worker thread before a request is sent. -> None, or (code, message, headers)."""
        if key.get("id") is None:
            return None  # admin playground
        for kind, ident, label, max_tok, max_cost in self.limits_for(key):
            used_tok, used_cost = self.usage(kind, ident)
            who = f"แอป '{label}'" if kind == "key" else f"ทีม '{label}'"
            if max_tok and used_tok + tokens > max_tok:
                return ("quota_exceeded", f"{who} ใช้ token ครบโควตาเดือนนี้แล้ว ({used_tok:,}/{max_tok:,})", {})
            if max_cost and used_cost >= max_cost:
                return ("budget_exceeded", f"{who} ใช้งบเดือนนี้ครบแล้ว ({used_cost:,.2f}/{max_cost:,.2f} {self.currency})", {})
        rpm, tpm = self.rate_for(key)
        if not rpm and not tpm:
            return None
        res = self.store.rl_admit(key["id"], rpm, tpm, tokens)
        headers = {}
        if rpm:
            headers.update({"x-ratelimit-limit-requests": str(rpm), "x-ratelimit-remaining-requests": str(max(0, rpm - res["count"]))})
        if tpm:
            headers.update({"x-ratelimit-limit-tokens": str(tpm), "x-ratelimit-remaining-tokens": str(max(0, tpm - res["tokens"]))})
        if res["denied"]:
            headers["Retry-After"] = str(max(1, int(res["retry_after"] + 0.999)))
            what = f"{rpm} คำขอต่อนาที" if res["denied"] == "rpm" else f"{tpm:,} token ต่อนาที"
            return ("rate_limit_exceeded", f"เกินอัตราที่กำหนดของ key นี้ ({what}) ลองใหม่ใน {headers['Retry-After']} วินาที", headers)
        return (None, None, headers)

    def budget_alerts(self, now):
        """Alert rule: keys and teams close to, or over, their monthly quota or budget."""
        out, seen = [], set()
        keys = self.store.q("SELECT id,name,team,monthly_tokens,monthly_budget FROM api_keys WHERE revoked_at IS NULL")
        teams = {t["name"]: t for t in self.store.q("SELECT * FROM teams")}
        items = [("key", k["id"], k["name"], k["monthly_tokens"], k["monthly_budget"]) for k in keys
                 if k["monthly_tokens"] or k["monthly_budget"]]
        items += [("team", n, n, t["monthly_tokens"], t["monthly_budget"]) for n, t in teams.items()
                  if t["monthly_tokens"] or t["monthly_budget"]]
        for kind, ident, label, max_tok, max_cost in items:
            used_tok, used_cost = self.usage(kind, ident, fresh=True)
            who = ("แอป " if kind == "key" else "ทีม ") + str(label)
            for rule, used, cap, unit in (("quota", used_tok, max_tok, "token"), ("budget", used_cost, max_cost, self.currency)):
                if not cap or (rule, kind, label) in seen:
                    continue
                pct = used * 100 / cap
                if pct >= self.warn:
                    seen.add((rule, kind, label))
                    over = pct >= 100
                    out.append((rule, f"{kind}:{label}:{'over' if over else 'warn'}", "critical" if over else "warning",
                                f"{who} {'ใช้เกิน' if over else 'ใกล้ถึง'}{'โควตา' if rule == 'quota' else 'งบ'}เดือนนี้",
                                f"ใช้ไป {used:,.0f} จาก {cap:,.0f} {unit} ({pct:.0f}%)"))
        return out
