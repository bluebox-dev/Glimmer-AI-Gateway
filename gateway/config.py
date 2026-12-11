"""Loading and validating config.yaml. Validation runs before a config is applied (start, reload, CLI)
so that a bad edit is rejected with a message instead of taking the gateway down."""
import os
import re

import yaml

MODES = {"pii": {"off", "detect", "mask", "block"}, "injection": {"off", "flag", "block"}, "tool": {"off", "repair", "reject"}}


def merge(base, over):
    """Deep-merge `over` onto `base` (used for the staging overlay)."""
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load(path: str) -> dict:
    """Read config.yaml. If GATEWAY_OVERLAY names a second file, its values are laid on top - that is how
    staging runs the production config with only its port and database changed."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if not isinstance(cfg, dict):
        raise ValueError("config ต้องเป็น YAML mapping")
    overlay = os.environ.get("GATEWAY_OVERLAY")
    if overlay:
        with open(overlay, encoding="utf-8") as f:
            cfg = merge(cfg, yaml.safe_load(f) or {})
    return with_library(cfg)


def with_library(cfg: dict) -> dict:
    """Lay the model library's own file on top: the upstreams and aliases of models an administrator started from
    the console. A broken or missing file changes nothing - the gateway must start on config.yaml alone."""
    cfg["_base_models"] = sorted(cfg.get("models") or {})
    try:
        from .modelhub import read_managed
        m = read_managed(cfg["database"])
        ups = {k: v for k, v in (m.get("upstreams") or {}).items() if isinstance(v, dict) and k not in (cfg.get("upstreams") or {})}
        models = {k: v for k, v in (m.get("models") or {}).items() if isinstance(v, dict) and k not in cfg["_base_models"] and v.get("upstream") in ups}
        if models:
            cfg["upstreams"] = {**(cfg.get("upstreams") or {}), **{k: v for k, v in ups.items() if any(x["upstream"] == k for x in models.values())}}
            cfg["models"] = {**(cfg.get("models") or {}), **models}
    except Exception:  # noqa: BLE001
        pass
    cfg["_aliases"] = {}
    try:  # extra names added from the console: each is the model it points at, under another name
        from .modelhub import read_managed
        for name, a in ((read_managed(cfg["database"]).get("aliases") or {}).items()):
            target = (a or {}).get("target") if isinstance(a, dict) else None
            live = isinstance(target, str) and target in cfg["models"] and name not in cfg["models"]
            cfg["_aliases"][name] = {"target": target, "active": live, "created_at": (a or {}).get("created_at"), "by": (a or {}).get("by")}
            if live:
                cfg["models"][name] = {**cfg["models"][target], "alias_of": target, "description": f"ชื่อเรียกเพิ่มของ {target}"}
    except Exception:  # noqa: BLE001
        pass
    return cfg


def allowed(key: dict, name: str, route: dict | None) -> bool:
    """A key allowed a model may use every name of it."""
    ok = key.get("allowed_models")
    return ok is None or name in ok or bool(route and route.get("alias_of") in ok)


def validate(cfg: dict) -> list:
    """-> list of problems (empty = valid)."""
    errs = []
    for k in ("server", "database", "limits", "timeouts", "upstreams", "models"):
        if k not in cfg:
            errs.append(f"ไม่มีหัวข้อ '{k}'")
    if errs:
        return errs
    for k in ("connect", "first_token", "idle", "total", "heartbeat"):
        if not isinstance(cfg["timeouts"].get(k), (int, float)) or cfg["timeouts"][k] <= 0:
            errs.append(f"timeouts.{k} ต้องเป็นจำนวนบวก")
    ups, models = cfg["upstreams"] or {}, cfg["models"] or {}
    for n, u in ups.items():
        if not str((u or {}).get("base_url", "")).startswith(("http://", "https://")):
            errs.append(f"upstreams.{n}.base_url ต้องขึ้นต้นด้วย http:// หรือ https://")
    pools = cfg.get("pools") or {}
    for n, p in pools.items():
        for m in (p or {}).get("members") or []:
            if m not in ups:
                errs.append(f"pools.{n}: ไม่มี upstream '{m}'")
        if not (p or {}).get("members"):
            errs.append(f"pools.{n}: ต้องมี members")
    for n, m in models.items():
        m = m or {}
        if m.get("status", "active") not in ("active", "deprecated", "disabled"):
            errs.append(f"models.{n}.status ต้องเป็น active / deprecated / disabled")
        if m.get("cascade"):
            for step in m["cascade"]:
                if step not in models or (models[step] or {}).get("cascade"):
                    errs.append(f"models.{n}.cascade: '{step}' ต้องเป็นโมเดลจริงที่มีอยู่")
            continue
        if m.get("upstream") not in ups and m.get("upstream") not in pools:
            errs.append(f"models.{n}.upstream: ไม่มี upstream หรือ pool ชื่อ '{m.get('upstream')}'")
        for f in ("target", "context_length", "max_tokens_cap"):
            if not m.get(f):
                errs.append(f"models.{n}.{f} ต้องระบุ")
        for fb in m.get("fallbacks") or []:
            if (fb or {}).get("upstream") not in ups and (fb or {}).get("upstream") not in pools:
                errs.append(f"models.{n}.fallbacks: ไม่มี upstream '{(fb or {}).get('upstream')}'")
        p = m.get("price") or {}
        if any(not isinstance(p.get(k, 0), (int, float)) or p.get(k, 0) < 0 for k in ("input", "output")):
            errs.append(f"models.{n}.price ต้องเป็นตัวเลขไม่ติดลบ")
    c = cfg.get("classification") or {}
    levels = c.get("levels", ["public", "internal", "confidential", "secret"])
    for k in ("default", "local_only_from"):
        if k in c and c[k] not in levels:
            errs.append(f"classification.{k} ต้องเป็นหนึ่งใน {levels}")
    g = cfg.get("guardrails") or {}
    for where in ("local", "external"):
        v = (g.get("pii") or {}).get(where)
        if v is not None and v not in MODES["pii"]:
            errs.append(f"guardrails.pii.{where} ต้องเป็นหนึ่งใน {sorted(MODES['pii'])}")
    v = (g.get("injection") or {}).get("mode")
    if v is not None and v not in MODES["injection"]:
        errs.append(f"guardrails.injection.mode ต้องเป็นหนึ่งใน {sorted(MODES['injection'])}")
    v = ((cfg.get("agent") or {}).get("tool_validation") or {}).get("mode")
    if v is not None and v not in MODES["tool"]:
        errs.append(f"agent.tool_validation.mode ต้องเป็นหนึ่งใน {sorted(MODES['tool'])}")
    w = (cfg.get("batch") or {}).get("window")
    if w is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", str(w)):
        errs.append("batch.window ต้องอยู่ในรูป HH:MM-HH:MM")
    for n, m in models.items():
        if (m or {}).get("kind", "chat") not in ("chat", "embedding", "rerank", "stt", "tts"):
            errs.append(f"models.{n}.kind ต้องเป็น chat / embedding / rerank / stt / tts")
    from .policy import Policies
    pol = Policies(cfg.get("policy_file") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policies.yaml"))
    if pol.error:
        errs.append(f"policies: {pol.error}")
    else:
        errs += [f"policy test ไม่ผ่าน: {n} ({d})" for n, ok, d in pol.run_tests() if not ok]
    sso = cfg.get("sso") or {}
    if sso and not (sso.get("issuer") and sso.get("client_id") and sso.get("redirect_url")):
        errs.append("sso ต้องมี issuer, client_id และ redirect_url")
    for n, s in ((cfg.get("mcp") or {}).get("servers") or {}).items():
        if not str((s or {}).get("url", "")).startswith(("http://", "https://")):
            errs.append(f"mcp.servers.{n}.url ไม่ถูกต้อง")
    cv = cfg.get("conversations") or {}
    if cv.get("keys", "all") not in ("all", "selected"):
        errs.append("conversations.keys ต้องเป็น all หรือ selected")
    for pat, alias in ((cfg.get("anthropic") or {}).get("model_map") or {}).items():
        if alias not in models:
            errs.append(f"anthropic.model_map.{pat}: ไม่มีโมเดลชื่อ '{alias}'")
    return errs


RESTART_KEYS = ("server", "database", "tls")  # changing these needs a restart; everything else reloads live
