import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from gateway.store import Store  # noqa: E402

LIVE = "https://127.0.0.1:8443"
# The gateway's certificate comes from the internal CA; httpx and the OpenAI SDK pick this up.
if Path("/etc/glimmer/tls/ca.crt").exists():  # only on an installed server; CI machines have no such CA
    os.environ.setdefault("SSL_CERT_FILE", "/etc/glimmer/tls/ca.crt")
PY = str(ROOT / ".venv/bin/python")


def wait_up(url, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if httpx.get(url, timeout=1).status_code < 500:
                return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError(f"{url} did not start")


def pytest_collection_modifyitems(config, items):
    """Tests that use `live` talk to the production gateway and leave a key and request rows in its database.
    They run only when asked for: GW_LIVE=1 (clean up the `pytest-live*` key and its rows afterwards)."""
    if os.environ.get("GW_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="writes to the production gateway; set GW_LIVE=1 to run")
    for item in items:
        if "live" in getattr(item, "fixturenames", ()):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def live():
    """The real gateway in front of the real model, with a temporary app key."""
    cfg = yaml.safe_load(open(ROOT / "tests" / "config.test.yaml", encoding="utf-8"))
    store = Store(cfg["database"])
    kid, key = store.create_key("pytest-live")
    yield {"base": LIVE, "key": key, "store": store, "headers": {"Authorization": f"Bearer {key}"}}
    store.revoke_key(kid)


@pytest.fixture(scope="session")
def chaos(tmp_path_factory):
    """A second gateway with short timeouts in front of a misbehaving fake upstream."""
    tmp = tmp_path_factory.mktemp("chaos")
    modes = ["ok", "slow-first", "stall", "idle", "die", "e500", "long", "echo", "leak", "toolecho", "flaky", "hold", "tool"]
    keyfile = tmp / "upstream.key"
    keyfile.write_text("upstream-secret-key\n")
    import base64
    (tmp / "log.key").write_text(base64.b64encode(os.urandom(32)).decode())
    kf = {"source": "file", "path": str(keyfile)}
    cfg = {"server": {"host": "127.0.0.1", "port": 18088}, "database": str(tmp / "gw.db"),
           "limits": {"max_body_bytes": 65536}, "admin": {"no_2fa": ["admin"]},
           "timeouts": {"connect": 2, "first_token": 3, "idle": 3, "total": 8, "heartbeat": 1},
           "pool": {"max_connections": 32, "max_keepalive": 8},
           "upstreams": {"fake": {"base_url": "http://127.0.0.1:18100", "location": "local",
                                  "api_key": {"source": "file", "path": str(keyfile)}},
                         "dead": {"base_url": "http://127.0.0.1:18101", "location": "local", "health_path": None,
                                  "api_key_env": "FAKE_UPSTREAM_KEY"},
                         # phase 3: each has its own breaker / queue so tests do not disturb one another
                         "dead2": {"base_url": "http://127.0.0.1:18102", "location": "local", "health_path": None},
                         # just started from the model library: nothing listens yet, it is loading
                         "warm": {"base_url": "http://127.0.0.1:18103", "location": "local", "health_path": "/health", "warmup_until": time.time() + 3600},
                         "warm-old": {"base_url": "http://127.0.0.1:18103", "location": "local", "health_path": None, "warmup_until": time.time() - 1},
                         "brk": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf},
                         "errs": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf},
                         **{n: {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf,
                                **({"health_path": "/healthB"} if n == "pc" else {})} for n in ("pa", "pb", "pc", "qa", "qb", "qc")},
                         "retry": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf},
                         "sick": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf,
                                  "health_path": "/healthB"},
                         "slot1": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf,
                                   "max_concurrent": 1, "max_queue": 1, "queue_timeout": 0.5},
                         "slot2": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key": kf,
                                   "max_concurrent": 1, "max_queue": 5, "queue_timeout": 10},
                         # same fake server, but declared as outside the building
                         "ext": {"base_url": "http://127.0.0.1:18100", "api_key": {"source": "file", "path": str(keyfile)}}},
           "secrets": {"refresh_seconds": 3600},
           "pools": {"pool3": {"members": ["pa", "pb", "pc"]},
                     "plain3": {"members": ["qa", "qb", "qc"], "prefix_affinity": False}},
           "features": {"beta_feature": {"enabled": True, "keys": ["pytest-chaos"]},
                        "semantic_cache": {"enabled": True, "keys": ["pytest-cache"]}},
           "cache": {"embedding_model": "emb", "threshold": 0.9, "ttl_seconds": 3600},
           "media": {"max_side": 64, "max_images": 2, "max_image_bytes": 200000},
           "policy_file": str(tmp / "policies.yaml"),
           "sso": {"issuer": "http://127.0.0.1:18100/oidc", "client_id": "glimmer-gateway", "client_secret": "s3cret",
                   "redirect_url": "http://127.0.0.1:18088/admin/sso/callback",
                   "admins": ["boss@example.com"], "viewers": ["*@example.com"]},
           "encryption": {"key": {"source": "file", "path": str(tmp / "log.key")}},
           "dataset": {"enabled": True}, "backup_dir": str(tmp / "backups"),
           "conversations": {"enabled": True, "keys": "selected", "playground": True},
           "anthropic": {"model_map": {"claude-haiku-*": "ok", "claude-*": "echo"}},
           "timezone": "UTC", "billing": {"currency": "THB", "warn_percent": 80},
           "batch": {"window": "03:00-03:01", "poll_seconds": 0.3, "max_concurrent": 2},
           "alerts": {"interval": 0.5, "error_rate": {"window": 300, "min_requests": 10, "percent": 50},
                      "anomaly": {"auth_failures": 8, "new_ip": False, "error_min": 10}},
           "agent": {"session": {"max_steps": 4, "max_total_tokens": 100000, "max_seconds": 3600},
                     "loop": {"max_repeats": 3},
                     "approval": {"tools": ["transfer_*"], "wait_seconds": 3}},
           "notify": {"public_url": "http://127.0.0.1:18088",
                      "channels": {"slack": {"webhook": "http://127.0.0.1:18100/slack"},
                                   "line": {"api_base": "http://127.0.0.1:18100/line", "token": kf, "to": "U123"}}},
           "mcp": {"servers": {"tools": {"url": "http://127.0.0.1:18100/mcp", "location": "local", "auth": kf,
                                         "approval_tools": ["delete_*"]},
                               "ext-tools": {"url": "http://127.0.0.1:18100/mcp"}}},
           "resilience": {"health": {"interval": 0.5, "unhealthy_after": 2, "healthy_after": 1},
                          "retry": {"max_attempts": 2, "backoff_ms": 50, "max_backoff_ms": 100},
                          "circuit_breaker": {"failure_threshold": 5, "open_seconds": 2}},
           "cors": {"allowed_origins": ["https://app.example.com"]},
           "ssrf": {"schemes": ["http", "https"], "ports": [80, 443, 18100], "allowed_hosts": ["127.0.0.1"],
                    "max_media_bytes": 4096},
           "guardrails": {"output": {"blocked_terms": ["โครงการลับสุดยอด"]}},
           "models": {m: {"upstream": "fake", "target": m, "context_length": 8192, "max_tokens_cap": 1024,
                          "default_max_tokens": 64} for m in modes}}
    cfg["models"]["down"] = dict(cfg["models"]["ok"], upstream="dead")
    base = cfg["models"]["ok"]
    cfg["models"].update({
        "retry-me": dict(base, upstream="retry", target="flaky"),
        "fb": dict(base, upstream="dead2", target="ok", fallbacks=[{"upstream": "fake", "target": "echo"}]),
        "fb-ext": dict(base, upstream="dead2", target="ok", fallbacks=[{"upstream": "ext", "target": "echo"}]),
        "brk": dict(base, upstream="brk", target="flaky"),
        "sick": dict(base, upstream="sick", target="ok"),
        "warm": dict(base, upstream="warm", target="ok"),
        "warm-old": dict(base, upstream="warm-old", target="ok"),
        "sick-fb": dict(base, upstream="sick", target="ok", fallbacks=[{"upstream": "fake", "target": "echo"}]),
        "slot1": dict(base, upstream="slot1", target="hold"),
        "slot2": dict(base, upstream="slot2", target="hold"),
        "errs": dict(base, upstream="errs", target="e500"),
        "lb": dict(base, upstream="pool3", target="echo"),
        "lb-hold": dict(base, upstream="plain3", target="hold"),
        "hold": dict(base, upstream="fake", target="hold")})
    cfg["models"]["ok"]["price"] = {"input": 100, "output": 200}   # THB per 1M tokens
    for name, kind in (("emb", "embedding"), ("rr", "rerank"), ("stt", "stt"), ("tts", "tts")):
        cfg["models"][name] = {"upstream": "fake", "target": f"real-{name}", "kind": kind, "context_length": 512, "max_tokens_cap": 1,
                               "price": {"input": 10, "output": 0}}
    cfg["models"]["text-only"] = dict(cfg["models"]["echo"], modalities=["text"])
    cfg["models"]["so-prompt"] = dict(cfg["models"]["echo"], structured_output="prompt")
    (tmp / "policies.yaml").write_text(yaml.safe_dump({
        "policies": [
            {"name": "interns-no-leak-model", "match": {"team": ["interns"], "model": ["leak", "tool*"]}, "effect": "deny",
             "message": "ทีมฝึกงานใช้โมเดลนี้ไม่ได้"},
            {"name": "ops-always-allowed", "match": {"team": ["ops"]}, "effect": "allow"},
            {"name": "cap-interns", "match": {"team": ["interns"]}, "effect": "limit", "limit": {"max_tokens": 16}},
            {"name": "weather-needs-approval", "match": {"tool": ["get_weather"], "key": ["pytest-policy-approval"]}, "effect": "require_approval"},
            {"name": "no-office-network", "match": {"ip": ["10.9.0.0/16"]}, "effect": "deny"}],
        "tests": [
            {"name": "intern blocked from leak", "input": {"team": "interns", "model": "leak"}, "expect": {"effect": "deny", "rule": "interns-no-leak-model"}},
            {"name": "intern may use ok, capped", "input": {"team": "interns", "model": "ok"}, "expect": {"effect": "allow", "max_tokens": 16}},
            {"name": "ops unaffected", "input": {"team": "ops", "model": "leak"}, "expect": {"effect": "allow", "rule": "ops-always-allowed"}}]},
        allow_unicode=True))
    cfg["models"]["old-model"] = dict(cfg["models"]["ok"], status="deprecated", status_note="use ok instead; removed 2027-01-31")
    cfg["models"]["gone"] = dict(cfg["models"]["ok"], status="disabled", status_note="แทนด้วย ok")
    cfg["models"]["auto"] = {"cascade": ["echo", "ok"], "escalate_on": {"phrases": ["ไม่ทราบ"], "min_chars": 3}}
    for m in ("echo", "leak", "toolecho"):
        cfg["models"]["ext-" + m] = dict(cfg["models"][m], upstream="ext")
    path = tmp / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    env = dict(os.environ, GATEWAY_CONFIG=str(path), FAKE_UPSTREAM_KEY="upstream-secret-key")
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    fake = subprocess.Popen([PY, "-m", "uvicorn", "fake_upstream:app", "--port", "18100"], cwd=ROOT / "tests", **quiet)
    gw = subprocess.Popen([PY, "-m", "uvicorn", "gateway.main:app", "--port", "18088"], cwd=ROOT, env=env, **quiet)
    try:
        wait_up("http://127.0.0.1:18100/health")
        wait_up("http://127.0.0.1:18088/healthz")
        store = Store(cfg["database"])
        store.set_admin_password("pytest-admin-pw")
        kid, key = store.create_key("pytest-chaos")
        yield {"base": "http://127.0.0.1:18088", "fake": "http://127.0.0.1:18100", "key": key, "kid": kid,
               "keyfile": keyfile, "pid": gw.pid, "config_path": path, "cfg": cfg, "tmp": tmp, "store": store, "headers": {"Authorization": f"Bearer {key}"}}
    finally:
        gw.terminate()
        fake.terminate()


@pytest.fixture(scope="module")
def pair(chaos, tmp_path_factory):
    """Two gateway processes on one port, sharing one database - the high-availability setup."""
    tmp = tmp_path_factory.mktemp("pair")
    cfg = {"server": {"host": "127.0.0.1", "port": 18200, "instances": 2, "graceful_seconds": 5, "drain_pause_seconds": 0.5},
           "database": str(tmp / "gw.db"), "limits": {"max_body_bytes": 65536}, "admin": {"no_2fa": ["admin"]},
           "timeouts": {"connect": 2, "first_token": 3, "idle": 3, "total": 8, "heartbeat": 1},
           "upstreams": {"fake": {"base_url": "http://127.0.0.1:18100", "location": "local", "api_key_env": "FAKE_UPSTREAM_KEY"}},
           "alerts": {"enabled": False},
           "models": {m: {"upstream": "fake", "target": m, "context_length": 8192, "max_tokens_cap": 1024,
                          "default_max_tokens": 64} for m in ("ok", "echo", "hold")}}
    path = tmp / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    env = dict(os.environ, GATEWAY_CONFIG=str(path), FAKE_UPSTREAM_KEY="upstream-secret-key")
    env.pop("SSL_CERT_FILE", None)
    procs = {}
    import socket
    shared = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # the one listening socket both instances accept from
    shared.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    shared.bind(("127.0.0.1", 18200))
    shared.listen(2048)
    shared.set_inheritable(True)

    def start(name):
        port = {"a": 18201, "b": 18202}[name]
        procs[name] = subprocess.Popen([PY, "-m", "gateway.serve", "--instance", name, "--admin-port", str(port),
                                        "--fd", str(shared.fileno())], cwd=ROOT, env=env, pass_fds=[shared.fileno()],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_up(f"http://127.0.0.1:{port}/healthz")
        return procs[name]

    def stop(name):
        procs[name].terminate()
        procs[name].wait(timeout=15)

    try:
        start("a"), start("b")
        store = Store(cfg["database"])
        store.set_admin_password("pytest-admin-pw")
        kid, key = store.create_key("pytest-pair")
        yield {"base": "http://127.0.0.1:18200", "a": "http://127.0.0.1:18201", "b": "http://127.0.0.1:18202", "key": key, "kid": kid,
               "headers": {"Authorization": f"Bearer {key}"}, "store": store, "start": start, "stop": stop, "procs": procs,
               "config_path": path, "cfg": cfg, "fake": chaos["fake"]}
    finally:
        for p in procs.values():
            p.terminate()
        shared.close()
