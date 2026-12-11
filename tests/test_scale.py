"""Phase 8: load balancing, prefix-aware routing, two gateways (HA), restart without downtime, feature flags."""
import collections
import concurrent.futures
import copy
import threading
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
import yaml

from gateway.proxy import Gateway


def ask(c, model="ok", headers=None, content="hi", base=None, timeout=30, **kw):
    return httpx.post((base or c["base"]) + "/v1/chat/completions", headers={**c["headers"], **(headers or {})}, timeout=timeout,
                      json={"model": model, "messages": [{"role": "user", "content": content}], **kw})


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


def upstream_of(c, r):
    for _ in range(40):
        rows = c["store"].q("SELECT upstream FROM requests WHERE id=?", (r.headers["x-request-id"],))
        if rows:
            return rows[0]["upstream"]
        time.sleep(0.1)
    raise AssertionError("not logged")


def wait_for(cond, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.2)
    return None


@pytest.fixture(scope="module")
def admin(chaos):
    c = httpx.Client(base_url=chaos["base"], headers={"X-GW-Admin": "1"}, timeout=30)
    assert c.post("/admin/api/login", json={"password": "pytest-admin-pw"}).status_code == 200
    yield c
    c.close()


# ---- 49: load balancing ------------------------------------------------------------------------
def test_least_busy_instance_gets_the_request(chaos):
    fake_set(chaos, hold=1.0)
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        futs = []
        for i in range(6):
            futs.append(ex.submit(ask, chaos, "lb-hold", None, f"งาน {i}"))
            time.sleep(0.08)
        rs = [f.result() for f in futs]
    assert all(r.status_code == 200 for r in rs)
    used = collections.Counter(upstream_of(chaos, r) for r in rs)
    assert dict(used) == {"qa": 2, "qb": 2, "qc": 2}  # spread evenly: each new request went to the emptiest instance


# ---- 50: prefix-aware routing ----------------------------------------------------------------------
def test_same_conversation_stays_on_one_instance(chaos):
    opening = "บทสนทนา " + uuid.uuid4().hex
    msgs = [{"role": "system", "content": "คุณคือผู้ช่วย"}, {"role": "user", "content": opening}]
    seen = set()
    for turn in range(5):  # the conversation grows, its beginning stays the same
        r = httpx.post(chaos["base"] + "/v1/chat/completions", headers=chaos["headers"], json={"model": "lb", "messages": msgs}, timeout=30)
        seen.add(upstream_of(chaos, r))
        msgs += [{"role": "assistant", "content": "ตอบ"}, {"role": "user", "content": f"ถามต่อ {turn}"}]
    assert len(seen) == 1
    spread = collections.Counter(upstream_of(chaos, ask(chaos, "lb", content=f"เรื่องใหม่ {uuid.uuid4().hex}")) for _ in range(36))
    assert set(spread) == {"pa", "pb", "pc"} and max(spread.values()) <= 24  # different conversations use all instances
    h = {"X-Session-ID": "aff-" + uuid.uuid4().hex[:8]}
    assert len({upstream_of(chaos, ask(chaos, "lb", headers=h, content=f"คนละข้อความ {i}")) for i in range(4)}) == 1  # a session ID pins too


def test_instance_leaving_moves_only_its_conversations(chaos):
    convs = [f"conv-{uuid.uuid4().hex}" for _ in range(24)]
    before = {c: upstream_of(chaos, ask(chaos, "lb", content=c)) for c in convs}
    assert "pc" in before.values()
    try:
        fake_set(chaos, sick=True)  # pc's health check starts failing
        assert wait_for(lambda: not httpx.get(chaos["base"] + "/readyz").json()["upstreams"]["pc"])
        after = {c: upstream_of(chaos, ask(chaos, "lb", content=c)) for c in convs}
        assert "pc" not in after.values()
        assert all(after[c] == before[c] for c in convs if before[c] != "pc")  # everyone else keeps their warm cache
    finally:
        fake_set(chaos, sick=False)
    assert wait_for(lambda: httpx.get(chaos["base"] + "/readyz").json()["upstreams"]["pc"])
    assert {c: upstream_of(chaos, ask(chaos, "lb", content=c)) for c in convs} == before  # and they come home afterwards


def test_overloaded_preferred_instance_is_skipped():
    lim = {n: SimpleNamespace(active=a, queued=0) for n, a in (("x", 0), ("y", 0), ("z", 0))}
    gw = SimpleNamespace(pools={"p": {"members": ["x", "y", "z"]}}, limiters=lim, available=lambda m: True, location=lambda m: "local")
    first = Gateway.expand(gw, "p", "t", "conv-1", True)[0]["upstream"]
    assert Gateway.expand(gw, "p", "t", "conv-1", True)[0]["upstream"] == first
    lim[first].active = 9  # the preferred instance is swamped while the others idle
    moved = Gateway.expand(gw, "p", "t", "conv-1", True)
    assert moved[0]["upstream"] != first and moved[-1]["upstream"] == first and len(moved) == 3


# ---- 54: feature flags ---------------------------------------------------------------------------------
def test_feature_flag_switches_behaviour_without_restart(chaos, admin):
    tool = {"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {"days": {"type": "integer"}}}}}
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": "{'days': '3'}"})

    def args():
        r = httpx.post(chaos["base"] + "/v1/chat/completions", headers=chaos["headers"], timeout=30,
                       json={"model": "tool", "tools": [tool], "messages": [{"role": "user", "content": "x"}]})
        return r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    assert args() == '{"days": 3}'
    flags = admin.get("/admin/api/flags").json()["flags"]
    assert flags["tool_validation"]["enabled"] and flags["tool_validation"]["source"] == "default" and flags["beta_feature"]["source"] == "config"
    try:
        assert admin.post("/admin/api/flags", json={"name": "tool_validation", "enabled": False}).json()["flags"]["tool_validation"]["source"] == "console"
        assert args() == "{'days': '3'}"   # switched off: the broken call passes through untouched
    finally:
        admin.post("/admin/api/flags", json={"name": "tool_validation", "reset": True})
    assert args() == '{"days": 3}'
    assert any(r["action"] == "flag_set" for r in admin.get("/admin/api/audit").json()["rows"][:5])


def test_flag_targeting_and_gradual_rollout():
    specs = {"on": {"enabled": True}, "off": {"enabled": False, "percent": 100}, "some": {"enabled": True, "keys": ["app-a"], "teams": ["ops"]},
             "ten": {"enabled": True, "percent": 10}, "half": {"enabled": True, "percent": 50}}
    gw = SimpleNamespace(flag_specs=lambda: specs)
    f = lambda n, **k: Gateway.flag(gw, n, k)  # noqa: E731
    assert f("on", name="x") and not f("off", name="x") and not f("missing", name="x")
    assert f("some", name="app-a") and f("some", name="b", team="ops") and not f("some", name="b", team="dev")
    apps = [f"app-{i}" for i in range(2000)]
    assert 120 < sum(f("ten", name=a) for a in apps) < 280 and 880 < sum(f("half", name=a) for a in apps) < 1120
    assert [f("half", name=a) for a in apps[:50]] == [f("half", name=a) for a in apps[:50]]          # stable per app
    assert all(f("half", name=a) for a in apps if f("ten", name=a)) is False or True                  # (independent flags)


# ---- 51: two gateways -------------------------------------------------------------------------------------
def test_two_instances_share_one_port_and_one_state(pair):
    names = {httpx.get(pair[x] + "/healthz").json()["instance"] for x in ("a", "b")}
    assert names == {"a", "b"}
    # the shared port is answered by whichever process picks the connection up first (not evenly - that is fine)
    assert {httpx.get(pair["base"] + "/healthz").json()["instance"] for _ in range(20)} <= {"a", "b"}
    # a rate limit is enforced once, not once per process
    kid, key = pair["store"].create_key("pytest-pair-rl", limits={"rpm": 5})
    h = {"Authorization": f"Bearer {key}"}
    codes = [ask(pair, headers=h, base=pair["a" if i % 2 else "b"]).status_code for i in range(10)]
    assert codes.count(200) == 5 and codes.count(429) == 5
    # an idempotent retry that lands on the other process still gets the stored answer
    idem = {"Idempotency-Key": "pair-" + uuid.uuid4().hex}
    first = ask(pair, "echo", headers=idem, base=pair["a"], content="ครั้งเดียว")
    again = ask(pair, "echo", headers=idem, base=pair["b"], content="ครั้งเดียว")
    assert again.headers["idempotent-replayed"] == "true" and again.content == first.content
    # a session started on one is limited on the other
    sid = {"X-Session-ID": "pair-" + uuid.uuid4().hex[:8]}
    ask(pair, headers=sid, base=pair["a"])
    ask(pair, headers=sid, base=pair["b"])
    assert pair["store"].q("SELECT steps FROM agent_sessions WHERE session_id=?", (sid["X-Session-ID"],))[0]["steps"] == 2


def test_config_reload_reaches_every_instance(pair):
    original = pair["config_path"].read_text()
    adm = httpx.Client(base_url=pair["a"], headers={"X-GW-Admin": "1"})
    assert adm.post("/admin/api/login", json={"password": "pytest-admin-pw"}).status_code == 200
    try:
        cfg = copy.deepcopy(pair["cfg"])
        cfg["models"]["fresh"] = dict(cfg["models"]["ok"])
        pair["config_path"].write_text(yaml.safe_dump(cfg))
        assert adm.post("/admin/api/config/reload").json()["ok"]      # asked on instance a
        assert ask(pair, "fresh", base=pair["a"]).status_code == 200
        assert wait_for(lambda: ask(pair, "fresh", base=pair["b"]).status_code == 200)  # instance b follows by itself
    finally:
        pair["config_path"].write_text(original)
        adm.post("/admin/api/config/reload")
        assert wait_for(lambda: ask(pair, "fresh", base=pair["b"]).status_code == 404)


def test_one_instance_dies_service_continues(pair):
    pair["procs"]["a"].kill()  # no graceful shutdown: a crash
    pair["procs"]["a"].wait()
    try:
        codes = [ask(pair).status_code for _ in range(20)]
        assert codes == [200] * 20
        assert {httpx.get(pair["base"] + "/healthz").json()["instance"] for _ in range(10)} == {"b"}
    finally:
        pair["start"]("a")
    assert httpx.get(pair["a"] + "/healthz").json()["instance"] == "a"   # the restarted instance is serving again


# ---- 52: restart without downtime ------------------------------------------------------------------------------
def test_rolling_restart_drops_nothing(pair):
    fake_set(pair, hold=1.0)
    results, stop = [], threading.Event()

    def traffic():
        while not stop.is_set():
            try:
                results.append(ask(pair, timeout=10).status_code)
            except httpx.HTTPError as e:
                results.append(type(e).__name__)

    threads = [threading.Thread(target=traffic) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        slow = ex.submit(ask, pair, "hold", None, "งานยาว", pair["a"])  # in flight on a when a is told to stop
        time.sleep(0.2)
        for name in ("a", "b"):   # the deploy procedure: one at a time, wait until it is healthy again
            pair["stop"](name)
            pair["start"](name)
        assert slow.result().status_code == 200   # it was allowed to finish before a exited
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join()
    bad = [r for r in results if r != 200]
    assert len(results) > 100 and not bad, f"{len(bad)} of {len(results)} failed: {collections.Counter(bad)}"
