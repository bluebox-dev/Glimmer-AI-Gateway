"""Smoke test against a running gateway: the few calls that must work before traffic is sent to it.
usage: smoke.py BASE_URL   (reads the same config/overlay as the gateway to create a temporary key)"""
import json
import os
import ssl
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway import config as config_mod  # noqa: E402
from gateway.store import Store  # noqa: E402

base = sys.argv[1].rstrip("/")
cfg = config_mod.load(os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml")))
ca = (cfg.get("tls") or {}).get("ca_file")
http = httpx.Client(base_url=base, timeout=120, verify=ssl.create_default_context(cafile=ca) if ca and base.startswith("https") else True)
store = Store(cfg["database"])
kid, key = store.create_key("smoke-test")
h = {"Authorization": f"Bearer {key}"}
model = next(n for n, m in cfg["models"].items() if not m.get("cascade") and m.get("status", "active") == "active")
failed = []


def check(name, ok, detail=""):
    print(("  ok   " if ok else "  FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failed.append(name)


try:
    r = http.get("/healthz")
    check("healthz", r.status_code == 200, r.text[:100])
    for _ in range(30):  # health checks need a moment after start
        r = http.get("/readyz")
        if r.status_code == 200 and r.json()["status"] == "ready":
            break
        time.sleep(1)
    check("readyz: every model has a working upstream", r.status_code == 200 and r.json()["status"] == "ready", r.text[:200])
    check("rejects a wrong key", http.get("/v1/models", headers={"Authorization": "Bearer nope"}).status_code == 401)
    check("lists models", model in [m["id"] for m in http.get("/v1/models", headers=h).json()["data"]])
    r = http.post("/v1/chat/completions", headers=h, json={"model": model, "max_tokens": 600, "messages": [{"role": "user", "content": "ตอบคำเดียวว่า พร้อม"}]})
    check("chat completion", r.status_code == 200 and bool(r.json()["choices"][0]["message"].get("content")), r.text[:200])
    with http.stream("POST", "/v1/chat/completions", headers=h, json={"model": model, "max_tokens": 600, "stream": True,
                                                                      "messages": [{"role": "user", "content": "นับ 1 ถึง 3"}]}) as r:
        body = r.read().decode()
    check("streaming", r.status_code == 200 and body.rstrip().endswith("data: [DONE]") and '"content"' in body, body[-200:])
    r = http.post("/v1/chat/completions", headers=h, json={"model": model, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": "http://169.254.169.254/"}}]}]})
    check("refuses an internal URL (SSRF guard)", r.status_code == 400 and r.json()["error"]["code"] == "url_not_allowed", r.text[:200])
    check("request was logged", bool(store.q("SELECT 1 FROM requests WHERE key_id=? AND status=200", (kid,))))
finally:
    store.revoke_key(kid)
    store.erase_key_data(kid)
print(json.dumps({"base": base, "ok": not failed, "failed": failed}))
sys.exit(1 if failed else 0)
