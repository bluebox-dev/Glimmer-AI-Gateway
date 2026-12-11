"""Chaos tests: the gateway in front of an upstream that stalls, crashes or is down."""
import json
import time

import httpx

MSG = [{"role": "user", "content": "hi"}]


def url(c):
    return c["base"] + "/v1/chat/completions"


def state(c):
    return httpx.get(c["fake"] + "/state").json()


def stream_text(c, model, timeout=30):
    t0 = time.time()
    with httpx.stream("POST", url(c), headers=c["headers"], timeout=timeout,
                      json={"model": model, "messages": MSG, "stream": True}) as r:
        return r.status_code, r.headers.get("x-request-id"), r.read().decode(), time.time() - t0


def last_log(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("request was not logged")


def test_healthy_path_and_hidden_endpoint(chaos):
    status, rid, body, _ = stream_text(chaos, "ok")
    assert status == 200 and "hello" in body and body.rstrip().endswith("data: [DONE]")
    assert "REAL-MODEL-NAME" not in body and '"usage"' not in body
    st = state(chaos)
    assert st["last_auth"] == "Bearer upstream-secret-key"  # gateway swapped in the upstream key
    assert st["last_request_id"] == rid
    assert last_log(chaos, rid)["completion_tokens"] == 2  # usage still captured for the log


def test_request_id_reaches_upstream(chaos):
    rid = "chaos-trace-00001"
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    r = httpx.post(url(chaos), headers={**chaos["headers"], "X-Request-ID": rid, "traceparent": tp},
                   json={"model": "ok", "messages": MSG})
    assert r.status_code == 200 and r.headers["x-request-id"] == rid and r.json()["model"] == "ok"
    st = state(chaos)
    assert st["last_request_id"] == rid and st["last_traceparent"] == tp
    assert last_log(chaos, rid)["trace_id"] == "0af7651916cd43dd8448eb211c80319c"


def test_upstream_down(chaos):
    for stream in (False, True):
        r = httpx.post(url(chaos), headers=chaos["headers"], json={"model": "down", "messages": MSG, "stream": stream})
        assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_unavailable"
        assert "18101" not in r.text


def test_upstream_500_is_not_leaked(chaos):
    for stream in (False, True):
        r = httpx.post(url(chaos), headers=chaos["headers"], json={"model": "e500", "messages": MSG, "stream": stream})
        assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
        assert "secret-internal-host" not in r.text


def test_heartbeat_while_waiting_for_first_token(chaos):
    status, rid, body, _ = stream_text(chaos, "slow-first")
    assert status == 200
    assert body.index(": ping") < body.index("hello")
    assert body.rstrip().endswith("data: [DONE]")
    assert last_log(chaos, rid)["heartbeats"] >= 1


def test_first_token_timeout(chaos):
    status, rid, body, took = stream_text(chaos, "stall")
    assert "first_token_timeout" in body and body.rstrip().endswith("data: [DONE]")
    assert 2.5 < took < 6, took
    row = last_log(chaos, rid)
    assert row["status"] == 504 and row["error_type"] == "first_token_timeout"


def test_idle_timeout_is_separate_from_first_token(chaos):
    status, rid, body, took = stream_text(chaos, "idle")
    assert "hello" in body and "idle_timeout" in body
    assert took < 7, took
    assert last_log(chaos, rid)["error_type"] == "idle_timeout"


def test_total_timeout_non_stream(chaos):
    before = state(chaos)["cancelled"]
    t0 = time.time()
    r = httpx.post(url(chaos), headers=chaos["headers"], json={"model": "stall", "messages": MSG}, timeout=30)
    assert r.status_code == 504 and r.json()["error"]["code"] == "total_timeout"
    assert 7 < time.time() - t0 < 12
    deadline = time.time() + 3  # the fake polls for the disconnect, so its counter lags slightly
    while state(chaos)["cancelled"] == before and time.time() < deadline:
        time.sleep(0.05)
    assert state(chaos)["cancelled"] == before + 1, "upstream kept working after the total timeout"


def test_upstream_dies_mid_stream(chaos):
    status, rid, body, _ = stream_text(chaos, "die")
    assert status == 200 and "hello" in body
    events = [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data: {")]
    assert events[-1]["error"]["code"] == "upstream_error"
    assert body.rstrip().endswith("data: [DONE]")
    assert last_log(chaos, rid)["status"] == 502


def test_client_disconnect_cancels_upstream_stream(chaos):
    before = state(chaos)["cancelled"]
    with httpx.stream("POST", url(chaos), headers=chaos["headers"], timeout=30,
                      json={"model": "long", "messages": MSG, "stream": True}) as r:
        rid = r.headers["x-request-id"]
        got = 0
        for line in r.iter_lines():
            got += line.startswith("data:")
            if got >= 4:
                break  # the app goes away mid-stream
    deadline = time.time() + 5
    while state(chaos)["cancelled"] == before and time.time() < deadline:
        time.sleep(0.1)
    assert state(chaos)["cancelled"] == before + 1, "upstream kept generating after the client left"
    row = last_log(chaos, rid)
    assert row["cancelled"] == 1 and row["status"] == 499


def test_client_disconnect_cancels_upstream_non_stream(chaos):
    before = state(chaos)["cancelled"]
    try:
        httpx.post(url(chaos), headers=chaos["headers"], json={"model": "long", "messages": MSG}, timeout=1)
    except httpx.ReadTimeout:
        pass
    deadline = time.time() + 5
    while state(chaos)["cancelled"] == before and time.time() < deadline:
        time.sleep(0.1)
    assert state(chaos)["cancelled"] == before + 1


def test_gateway_survives_and_revoked_key_stops_immediately(chaos):
    r = httpx.post(url(chaos), headers=chaos["headers"], json={"model": "ok", "messages": MSG})
    assert r.status_code == 200  # still healthy after all the abuse above
    kid, key = chaos["store"].create_key("to-revoke")
    h = {"Authorization": f"Bearer {key}"}
    assert httpx.post(url(chaos), headers=h, json={"model": "ok", "messages": MSG}).status_code == 200
    chaos["store"].revoke_key(kid)  # no restart
    assert httpx.post(url(chaos), headers=h, json={"model": "ok", "messages": MSG}).status_code == 401
