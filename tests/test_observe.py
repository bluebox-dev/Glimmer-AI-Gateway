"""Phase 5: detailed metrics, live dashboard, alerts, anomaly detection."""
import json
import time

import httpx
import pytest

from gateway.alerts import DEFAULTS, anomalies
from gateway.store import Store


def ask(c, model="ok", headers=None, **kw):
    return httpx.post(c["base"] + "/v1/chat/completions", headers=headers or c["headers"], timeout=30,
                      json={"model": model, "messages": [{"role": "user", "content": "hi"}], **kw})


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


def state(c):
    return httpx.get(c["fake"] + "/state").json()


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


def alert(c, rule, key=None, state_="firing"):
    rows = c["store"].q("SELECT * FROM alerts WHERE rule=? AND state=? ORDER BY n DESC", (rule, state_))
    return next((r for r in rows if key is None or r["key"] == key), None)


# ---- 32: metrics ------------------------------------------------------------------------
def test_prometheus_metrics_break_down_request_time(chaos):
    ask(chaos, stream=True).read()
    ask(chaos, "slot2")
    ask(chaos, "nope")
    text = httpx.get(chaos["base"] + "/metrics").text
    assert 'gateway_requests_total{model="ok",status="200",outcome="ok"}' in text
    assert 'gateway_requests_total{model="-",status="404",outcome="client_error"}' in text
    for name in ("queue_seconds", "ttft_seconds", "duration_seconds"):
        assert f'gateway_{name}_bucket{{model="ok",le="+Inf"}}' in text and f"gateway_{name}_count" in text
    assert 'gateway_tokens_total{model="ok",kind="completion"}' in text
    assert 'gateway_upstream_available{upstream="fake"} 1' in text and "gateway_inflight_requests" in text
    # buckets are cumulative and end at the count
    line = [x for x in text.splitlines() if x.startswith('gateway_duration_seconds_bucket{model="ok"')]
    vals = [int(x.rsplit(" ", 1)[1]) for x in line]
    assert vals == sorted(vals) and vals[-1] == int([x for x in text.splitlines() if x.startswith('gateway_duration_seconds_count{model="ok"}')][0].rsplit(" ", 1)[1])


# ---- 33: live dashboard --------------------------------------------------------------------
def test_live_dashboard_stream_and_breakdown(chaos, admin):
    ask(chaos, stream=True).read()
    with admin.stream("GET", "/admin/api/live") as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events, t0 = [], time.time()
        for line in r.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
                if len(events) == 2:
                    break
        assert 1.5 < time.time() - t0 < 5  # pushed by the server on its own schedule
    d = events[-1]
    m = next(x for x in d["by_model"] if x["name"] == "ok")
    assert m["requests"] >= 1 and m["ttft_p50"] is not None and m["total_p95"] is not None and m["queue_p50"] is not None
    assert any(x["name"] == "pytest-chaos" for x in d["by_key"]) and "alerts" in d and "resilience" in d
    assert httpx.get(chaos["base"] + "/admin/api/live").status_code == 401


# ---- 34: alerts -------------------------------------------------------------------------------
def test_alert_fires_notifies_and_resolves(chaos, admin):
    fake_set(chaos, notifications=[])
    try:
        fake_set(chaos, sick=True)
        a = wait_for(lambda: alert(chaos, "upstream_down", "sick"))
        assert a and a["severity"] == "critical"
        notes = wait_for(lambda: [n for n in state(chaos)["notifications"] if "sick" in json.dumps(n["body"], ensure_ascii=False)])
        assert notes and {n["path"] for n in notes} == {"/slack", "/line/v2/bot/message/push"}  # both channels
        assert wait_for(lambda: alert(chaos, "degraded", "sick"))
        info = admin.get("/admin/api/alerts").json()
        assert any(x["rule"] == "upstream_down" for x in info["firing"]) and set(info["channels"]) == {"slack", "line"}
        assert any(x["rule"] == "upstream_down" for x in admin.get("/admin/api/overview").json()["alerts"])
        n = len([x for x in state(chaos)["notifications"] if "ปลายทาง sick ล่ม" in json.dumps(x["body"], ensure_ascii=False)])
        time.sleep(1.5)  # still down: not re-sent on every tick
        assert len([x for x in state(chaos)["notifications"] if "ปลายทาง sick ล่ม" in json.dumps(x["body"], ensure_ascii=False)]) == n == 2
    finally:
        fake_set(chaos, sick=False)
    assert wait_for(lambda: alert(chaos, "upstream_down", "sick", "resolved"))
    assert wait_for(lambda: [n for n in state(chaos)["notifications"] if "กลับสู่ปกติ" in json.dumps(n["body"], ensure_ascii=False)])
    assert not alert(chaos, "upstream_down", "sick")


def test_error_burst_of_one_app_is_flagged(chaos):
    kid, key = chaos["store"].create_key("pytest-errs")
    for _ in range(12):
        assert ask(chaos, "errs", headers={"Authorization": f"Bearer {key}"}).status_code in (502, 503)
    a = wait_for(lambda: alert(chaos, "anomaly_errors", "pytest-errs"))
    chaos["store"].revoke_key(kid)
    assert a and "12" in a["detail"]


def test_global_rules_on_synthetic_state(tmp_path):
    """error-rate and slow-TTFT rules, evaluated against a database we fully control."""
    from types import SimpleNamespace
    from gateway.alerts import Alerter
    s, now = Store(str(tmp_path / "g.db")), time.time()
    gw = SimpleNamespace(cfg={}, store=s, hstate={"up": {"healthy": False}}, health={"up": {"detail": "ConnectError"}},
                         breakers={"up": SimpleNamespace(state="open", fails=5)},
                         limiters={"up": SimpleNamespace(max_queue=10, queued=9)}, degraded={"m"},
                         secrets=SimpleNamespace(meta={"up": {"error": "vault ถูก seal อยู่"}}))
    al = Alerter(gw)
    for i in range(30):
        s.log_request({"id": f"x{i}", "ts": now - i, "status": 502 if i < 10 else 200, "ttft_ms": 9000 if i >= 10 else None})
    rules = {(r, k) for r, k, *_ in al.conditions()}
    assert rules == {("upstream_down", "up"), ("breaker_open", "up"), ("queue_saturated", "up"), ("degraded", "m"),
                     ("error_rate", "all"), ("ttft_slow", "all"), ("secret_error", "up")}
    fired = al.tick()
    assert {k for k, _ in fired} == {"fire"} and len(fired) == 7 and al.tick() == []  # no repeat on the next tick
    gw.hstate["up"]["healthy"], gw.breakers["up"].state, gw.degraded = True, "closed", set()
    assert {(k, a["rule"]) for k, a in al.tick()} == {("resolve", "upstream_down"), ("resolve", "breaker_open"), ("resolve", "degraded")}


def test_test_notification_button(chaos, admin):
    fake_set(chaos, notifications=[])
    r = admin.post("/admin/api/alerts/test").json()
    assert r["results"] == {"slack": None, "line": None} and len(state(chaos)["notifications"]) == 2


# ---- 35: anomaly detection -----------------------------------------------------------------------
def test_api_key_guessing_is_detected(chaos):
    for i in range(9):
        assert ask(chaos, headers={"Authorization": f"Bearer sk-gw-guess-{i}"}).status_code == 401
    a = wait_for(lambda: alert(chaos, "anomaly_auth", "127.0.0.1"))
    assert a and a["severity"] == "critical" and int(a["detail"].split()[0]) >= 9


def test_anomaly_rules_on_synthetic_history(tmp_path):
    s, now = Store(str(tmp_path / "a.db")), 1_800_000_000.0
    cfg = DEFAULTS["anomaly"]

    def add(key_id, name, ts, n=1, tokens=100, status=200, ip="10.0.0.1"):
        for i in range(n):
            s.log_request({"id": f"r{key_id}-{ts}-{i}", "ts": ts + i * 0.01, "key_id": key_id, "key_name": name, "status": status,
                           "prompt_tokens": tokens, "completion_tokens": 0, "client_ip": ip})
    for h in range(1, 24):               # a steady app: ~2 requests per 10 minutes for a day
        for k in range(6):
            add(1, "steady", now - h * 3600 - k * 600, n=2)
            add(2, "bursty", now - h * 3600 - k * 600, n=2)
            add(3, "heavy", now - h * 3600 - k * 600, n=2)
    add(1, "steady", now - 2 * 86400)     # and it has existed for more than a day
    add(1, "steady", now - 60, n=3)       # business as usual
    add(2, "bursty", now - 120, n=80)     # 80 requests in the window instead of ~2
    add(3, "heavy", now - 120, n=3, tokens=40000)   # few requests, huge prompts
    add(4, "newbie", now - 120, n=200)    # no history yet: nothing to compare with
    add(5, "broken", now - 120, n=30, status=502)
    add(1, "steady", now - 30, ip="203.0.113.9")    # a key used from somewhere new
    found = {(r, k): (sev, d) for r, k, sev, _, d in anomalies(s, cfg, now)}
    assert set(found) == {("anomaly_rate", "bursty"), ("anomaly_tokens", "heavy"), ("anomaly_errors", "broken"),
                          ("anomaly_new_ip", "steady@203.0.113.9")}
    assert "80 คำขอ" in found[("anomaly_rate", "bursty")][1] and found[("anomaly_new_ip", "steady@203.0.113.9")][0] == "info"


def test_only_one_instance_runs_alerts(tmp_path):
    s = Store(str(tmp_path / "l.db"))
    assert s.lease("alerts", "a", 1) and not s.lease("alerts", "b", 1) and s.lease("alerts", "a", 0.3)
    time.sleep(0.4)
    assert s.lease("alerts", "b", 1) and not s.lease("alerts", "a", 1)  # taken over after the holder goes quiet
