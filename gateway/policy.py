"""Policy as code: access rules live in a YAML file next to the config, in git, with their own tests.

policies:
  - name: finance-data-stays-local          # every rule has a name; it is what the app and the log see
    match: {team: [finance], model: ["cloud-*"]}
    effect: deny                            # deny | allow | require_approval | limit
    message: ข้อมูลฝ่ายการเงินห้ามใช้โมเดลภายนอก
  - name: night-batch-only-small
    match: {hours: "22:00-06:00", key: ["batch-*"]}
    effect: limit
    limit: {max_tokens: 1024}
  - name: destructive-tools-need-a-human
    match: {tool: ["delete_*", "drop_*"]}
    effect: require_approval                # the matching tools then need human approval
tests:
  - {name: finance blocked, input: {team: finance, model: cloud-gpt}, expect: {effect: deny, rule: finance-data-stays-local}}

Rules are read top to bottom. `deny` and `allow` end the evaluation; `limit` and `require_approval`
add up. No matching rule means allow. Match fields: key, team, model, classification, endpoint, tool
(any tool offered in the request), ip (CIDR list), hours ("HH:MM-HH:MM", local time), weekdays
([mon..sun]). A rule may also carry `unless: {...}` with the same fields."""
import datetime
import fnmatch
import ipaddress
import time
import zoneinfo

import yaml

EFFECTS = {"deny", "allow", "require_approval", "limit"}
FIELDS = {"key", "team", "model", "classification", "endpoint", "tool", "ip", "hours", "weekdays"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _any(value, patterns):
    return value is not None and any(fnmatch.fnmatchcase(str(value), str(p)) for p in patterns)


def matches(m: dict, ctx: dict, tz: str) -> bool:
    for f, want in (m or {}).items():
        want_list = want if isinstance(want, list) else [want]
        if f in ("key", "team", "model", "classification", "endpoint"):
            if not _any(ctx.get(f), want_list):
                return False
        elif f == "tool":
            if not any(_any(t, want_list) for t in ctx.get("tools") or []):
                return False
        elif f == "ip":
            try:
                ip = ipaddress.ip_address(ctx.get("ip") or "")
            except ValueError:
                return False
            if not any(ip in ipaddress.ip_network(str(c), strict=False) for c in want_list):
                return False
        elif f in ("hours", "weekdays"):
            now = datetime.datetime.fromtimestamp(ctx.get("now") or time.time(), zoneinfo.ZoneInfo(tz))
            if f == "hours":
                a, b = str(want).split("-")
                t = now.strftime("%H:%M")
                if not ((a <= t < b) if a <= b else (t >= a or t < b)):
                    return False
            elif DAYS[now.weekday()] not in [str(d).lower()[:3] for d in want_list]:
                return False
    return True


class Policies:
    def __init__(self, path: str | None, tz: str = "Asia/Bangkok"):
        self.path, self.tz, self.rules, self.tests, self.error = path, tz, [], [], None
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    doc = yaml.safe_load(f) or {}
                self.rules, self.tests = doc.get("policies") or [], doc.get("tests") or []
                self.error = "; ".join(self.problems()) or None
            except FileNotFoundError:
                pass
            except Exception as e:  # noqa: BLE001
                self.error = f"อ่าน policy ไม่ได้: {e}"
            if self.error:
                self.rules = []  # a broken policy file is never half-applied; the gateway reports it instead

    def problems(self) -> list:
        out, names = [], set()
        for i, r in enumerate(self.rules):
            name = (r or {}).get("name")
            if not name or name in names:
                out.append(f"policies[{i}]: ต้องมี name ที่ไม่ซ้ำ")
            names.add(name)
            if (r or {}).get("effect") not in EFFECTS:
                out.append(f"{name}: effect ต้องเป็นหนึ่งใน {sorted(EFFECTS)}")
            for part in ("match", "unless"):
                bad = set((r or {}).get(part) or {}) - FIELDS
                if bad:
                    out.append(f"{name}: ไม่รู้จักเงื่อนไข {sorted(bad)}")
            if (r or {}).get("effect") == "limit" and not isinstance(((r or {}).get("limit") or {}).get("max_tokens"), int):
                out.append(f"{name}: effect limit ต้องมี limit.max_tokens")
        return out

    def evaluate(self, ctx: dict) -> dict:
        """-> {"effect": allow|deny, "rule", "message", "max_tokens", "approval_tools", "applied": [names]}"""
        d = {"effect": "allow", "rule": None, "message": None, "max_tokens": None, "approval_tools": [], "applied": []}
        for r in self.rules:
            if not matches(r.get("match"), ctx, self.tz) or (r.get("unless") and matches(r["unless"], ctx, self.tz)):
                continue
            d["applied"].append(r["name"])
            if r["effect"] in ("deny", "allow"):
                d.update(effect=r["effect"], rule=r["name"], message=r.get("message"))
                return d
            if r["effect"] == "limit":
                cap = r["limit"]["max_tokens"]
                d["max_tokens"] = cap if d["max_tokens"] is None else min(d["max_tokens"], cap)
            elif r["effect"] == "require_approval":
                tools = (r.get("match") or {}).get("tool") or ["*"]
                d["approval_tools"] += tools if isinstance(tools, list) else [tools]
        return d

    def run_tests(self) -> list:
        """-> [(test name, passed, detail)]"""
        out = []
        for t in self.tests:
            got = self.evaluate(t.get("input") or {})
            exp = t.get("expect") or {}
            ok = all(got.get(k) == v for k, v in exp.items())
            out.append((t.get("name", "?"), ok, "" if ok else f"expected {exp}, got " + str({k: got.get(k) for k in exp})))
        return out
