"""Phase 3: fallback + health check, retry, idempotency key, circuit breaker, backpressure, degraded mode."""
import asyncio
import concurrent.futures
import json
import time
import uuid

import httpx
import pytest

from gateway.resilience import Breaker, ClientGone, Limiter, QueueFull, QueueTimeout

THAI_ID = "1101700230708"


def url(c):
    return c["base"] + "/v1/chat/completions"


def state(c):
    return httpx.get(c["fake"] + "/state").json()


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


def ask(c, model, content="hi", headers=None, stream=False, timeout=30, **extra):
    body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": stream, **extra}
    return httpx.post(url(c), headers={**c["headers"], **(headers or {})}, json=body, timeout=timeout)


def log_row(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("request was not logged")


def events(c, kind):
    return c["store"].q("SELECT * FROM events WHERE kind=? ORDER BY n", (kind,))


def wait_for(cond, timeout=6):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


# ---- 21: retry ----------------------------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_retry_recovers_from_a_transient_failure(chaos, stream):
    fake_set(chaos, flaky_fail=1, flaky_status=503, flaky_calls=0)
    r = ask(chaos, "retry-me", stream=stream)
    assert r.status_code == 200
    assert state(chaos)["flaky_calls"] == 2  # failed once, retried, succeeded
    row = log_row(chaos, r.headers["x-request-id"])
    assert row["attempts"] == 2 and row["fallback"] == 0 and row["status"] == 200


def test_retry_gives_up_and_reports_clearly(chaos):
    fake_set(chaos, flaky_fail=2, flaky_calls=0)
    r = ask(chaos, "retry-me")
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error" and r.headers["retry-after"]
    assert state(chaos)["flaky_calls"] == 2  # bounded: max_attempts, not forever
    assert ask(chaos, "retry-me").status_code == 200  # and the breaker did not open on 2 failures


def test_client_errors_are_not_retried(chaos):
    fake_set(chaos, flaky_fail=1, flaky_status=400, flaky_calls=0)
    r = ask(chaos, "retry-me")
    assert r.status_code == 400 and state(chaos)["flaky_calls"] == 1
    fake_set(chaos, flaky_fail=0)


# ---- 20: fallback and health check ----------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_fallback_when_primary_is_down(chaos, stream):
    r = ask(chaos, "fb", "ping-fallback", stream=stream)
    assert r.status_code == 200 and "ping-fallback" in r.text  # answered by the fallback (echo)
    assert '"model": "fb"' in r.text.replace('":"', '": "')    # the app still sees its own alias
    row = log_row(chaos, r.headers["x-request-id"])
    assert row["fallback"] == 1 and row["upstream"] == "fake" and row["status"] == 200


def test_fallback_obeys_classification_and_masks_pii(chaos):
    # default level: may fall back to the external upstream, but PII is masked on the way out
    r = ask(chaos, "fb-ext", f"บัตร {THAI_ID}")
    assert r.status_code == 200 and "pii_masked" in r.headers["x-guardrail-flags"]
    assert THAI_ID not in json.dumps(state(chaos)["last_body"]) and THAI_ID in r.json()["choices"][0]["message"]["content"]
    # confidential: the external fallback is not an option, so the request fails instead of leaking
    before = state(chaos)["started"]
    r = ask(chaos, "fb-ext", f"บัตร {THAI_ID}", {"X-Data-Classification": "confidential"})
    assert r.status_code in (502, 503) and state(chaos)["started"] == before


def test_health_check_takes_upstream_out_and_back(chaos):
    try:
        assert ask(chaos, "sick").status_code == 200
        seen = len(events(chaos, "upstream_down"))
        fake_set(chaos, sick=True)
        assert wait_for(lambda: len(events(chaos, "upstream_down")) > seen)
        before = state(chaos)["started"]
        r = ask(chaos, "sick-fb", "via-fallback")  # primary is known to be down: goes straight to the fallback
        assert r.status_code == 200 and "via-fallback" in r.text
        assert log_row(chaos, r.headers["x-request-id"])["attempts"] == 1
        # ---- 25: degraded mode: no fallback left -> a clear 503, immediately, not a hang
        t0 = time.time()
        r = ask(chaos, "sick")
        assert r.status_code == 503 and r.json()["error"]["code"] == "service_degraded" and time.time() - t0 < 1
        assert int(r.headers["retry-after"]) >= 1 and r.headers["x-gateway-degraded"] == "1"
        assert state(chaos)["started"] == before + 1  # only the fallback request reached an upstream
        rz = httpx.get(chaos["base"] + "/readyz")
        assert rz.status_code == 200 and rz.json()["status"] == "degraded" and "sick" in rz.json()["degraded_models"]
        assert any("sick" in e["detail"] for e in events(chaos, "degraded_on"))
        assert log_row(chaos, r.headers["x-request-id"])["error_type"] == "service_degraded"
    finally:
        fake_set(chaos, sick=False)
    assert wait_for(lambda: ask(chaos, "sick").status_code == 200)  # back in rotation on its own
    assert events(chaos, "upstream_up")
    assert wait_for(lambda: any("sick" in e["detail"] for e in events(chaos, "degraded_off")))


# ---- 23: circuit breaker ----------------------------------------------------------------
def test_circuit_breaker_opens_and_recovers(chaos):
    fake_set(chaos, flaky_fail=100, flaky_status=500, flaky_calls=0)
    try:
        for _ in range(3):  # 3 requests x 2 attempts: the 5th failure opens the breaker
            assert ask(chaos, "brk").status_code in (502, 503)
        calls = state(chaos)["flaky_calls"]
        assert calls == 5
        t0 = time.time()
        r = ask(chaos, "brk")
        assert r.status_code == 503 and r.json()["error"]["code"] == "service_degraded" and time.time() - t0 < 0.5
        assert state(chaos)["flaky_calls"] == calls  # open: the broken upstream is left alone
        assert [e for e in events(chaos, "breaker_open") if e["upstream"] == "brk"]
    finally:
        fake_set(chaos, flaky_fail=0)
    time.sleep(2.2)  # open_seconds
    assert ask(chaos, "brk").status_code == 200  # the single probe succeeds -> closed again
    assert [e for e in events(chaos, "breaker_closed") if e["upstream"] == "brk"]
    assert ask(chaos, "brk").status_code == 200


def test_breaker_unit():
    seen = []
    b = Breaker("u", threshold=2, open_seconds=0.2, on_change=lambda k, n, d: seen.append(k))
    assert b.allow()
    b.failure()
    assert b.allow()
    b.failure()
    assert b.state == "open" and not b.allow() and not b.available() and b.retry_after() > 0
    time.sleep(0.25)
    assert b.available() and b.allow() and b.state == "half_open"
    assert not b.allow()  # only one probe at a time
    b.failure()
    assert b.state == "open"  # failed probe: straight back to open
    time.sleep(0.25)
    assert b.allow()
    b.success()
    assert b.state == "closed" and b.allow()
    assert seen == ["breaker_open", "breaker_half_open", "breaker_open", "breaker_half_open", "breaker_closed"]


# ---- 24: backpressure and queue -----------------------------------------------------------
def test_queue_full_is_429_and_queue_timeout_is_503(chaos):
    fake_set(chaos, hold=1.5)
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        a = ex.submit(ask, chaos, "slot1")
        time.sleep(0.2)
        b = ex.submit(ask, chaos, "slot1")   # waits in the queue (1 place)
        time.sleep(0.1)
        t0 = time.time()
        c = ask(chaos, "slot1")              # queue is full
        assert c.status_code == 429 and c.json()["error"]["code"] == "queue_full" and time.time() - t0 < 0.3
        assert c.json()["error"]["type"] == "rate_limit_error" and c.headers["retry-after"]
        b = b.result()
        assert b.status_code == 503 and b.json()["error"]["code"] == "queue_timeout" and b.headers["retry-after"]
        assert a.result().status_code == 200  # the one that got in was not disturbed
    assert log_row(chaos, b.headers["x-request-id"])["queue_ms"] >= 500


def test_queued_request_is_served_when_a_slot_frees(chaos):
    fake_set(chaos, hold=1.0)
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        futs = [ex.submit(ask, chaos, "slot2") for _ in range(3)]
        rs = [f.result() for f in futs]
    assert [r.status_code for r in rs] == [200, 200, 200]
    waits = sorted(log_row(chaos, r.headers["x-request-id"])["queue_ms"] for r in rs)
    assert waits[0] < 100 and waits[1] > 700 and waits[2] > 1700  # strictly one at a time, in order
    snap = httpx.get(chaos["base"] + "/readyz").json()
    assert snap["upstreams"]["slot2"] is True


def test_queued_request_leaves_when_client_disconnects(chaos):
    fake_set(chaos, hold=1.5)
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        a = ex.submit(ask, chaos, "slot2")
        time.sleep(0.2)
        started = state(chaos)["started"]
        with pytest.raises(httpx.TimeoutException):
            ask(chaos, "slot2", timeout=0.4)  # gives up while still queued
        assert a.result().status_code == 200
    time.sleep(0.5)
    assert state(chaos)["started"] == started  # the abandoned request never reached the upstream
    fake_set(chaos, hold=0.1)
    assert ask(chaos, "slot2").status_code == 200  # and its place in the queue was freed


def test_limiter_unit():
    async def run():
        lim = Limiter(max_concurrent=1, max_queue=1)
        never = lambda: asyncio.sleep(0, False)  # noqa: E731
        assert await lim.acquire(1, never) == 0.0
        waiter = asyncio.create_task(lim.acquire(1, never))
        await asyncio.sleep(0.05)
        with pytest.raises(QueueFull):
            await lim.acquire(1, never)
        lim.release()
        assert await waiter > 0 and lim.active == 1 and lim.queued == 0
        with pytest.raises(QueueTimeout):
            await lim.acquire(0.1, never)
        with pytest.raises(ClientGone):
            await lim.acquire(1, lambda: asyncio.sleep(0, True))
        lim.release()
        assert lim.active == 0 and lim.queued == 0
        assert await lim.acquire(1, never) == 0.0
    asyncio.run(run())


# ---- 22: idempotency key ------------------------------------------------------------------
def idem():
    return {"Idempotency-Key": "test-" + uuid.uuid4().hex}


@pytest.mark.parametrize("stream", [False, True])
def test_idempotent_retry_does_not_run_twice(chaos, stream):
    h, before = idem(), state(chaos)["started"]
    a = ask(chaos, "echo", "จ่ายเงิน 500 บาท", h, stream=stream)
    b = ask(chaos, "echo", "จ่ายเงิน 500 บาท", h, stream=stream)
    assert a.status_code == b.status_code == 200 and a.content == b.content
    assert "idempotent-replayed" not in a.headers and b.headers["idempotent-replayed"] == "true"
    assert state(chaos)["started"] == before + 1  # the upstream did the work exactly once
    assert a.headers["x-request-id"] != b.headers["x-request-id"]
    row = log_row(chaos, b.headers["x-request-id"])
    assert row["idem"] == "replay" and row["status"] == 200 and row["attempts"] is None
    assert ask(chaos, "echo", "จ่ายเงิน 500 บาท", idem(), stream=stream).status_code == 200
    assert state(chaos)["started"] == before + 2  # a different key is a different request


def test_idempotency_key_reused_for_different_request(chaos):
    h = idem()
    assert ask(chaos, "echo", "โอน 100", h).status_code == 200
    r = ask(chaos, "echo", "โอน 999", h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "idempotency_key_reused"
    assert ask(chaos, "echo", "x", {"Idempotency-Key": "x" * 300}).status_code == 400  # too long


def test_idempotency_keys_are_scoped_per_app(chaos):
    kid, other = chaos["store"].create_key("pytest-other-app")
    h, before = idem(), state(chaos)["started"]
    assert ask(chaos, "echo", "same", h).status_code == 200
    r = ask(chaos, "echo", "same", {**h, "Authorization": f"Bearer {other}"})
    assert r.status_code == 200 and "idempotent-replayed" not in r.headers  # another app never sees the result
    assert state(chaos)["started"] == before + 2
    chaos["store"].revoke_key(kid)


def test_concurrent_duplicate_gets_409_then_the_result(chaos):
    fake_set(chaos, hold=1.0)
    h, before = idem(), state(chaos)["started"]
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        first = ex.submit(ask, chaos, "hold", "x", h)
        time.sleep(0.3)
        dup = ask(chaos, "hold", "x", h)
        assert dup.status_code == 409 and dup.json()["error"]["code"] == "idempotency_in_progress"
        assert dup.headers["retry-after"] == "1"
        assert first.result().status_code == 200
    again = ask(chaos, "hold", "x", h)
    assert again.status_code == 200 and again.headers["idempotent-replayed"] == "true"
    assert state(chaos)["started"] == before + 1


def test_failed_request_is_not_remembered(chaos):
    h, before = idem(), state(chaos)["started"]
    assert ask(chaos, "e500", "x", h).status_code == 502
    r = ask(chaos, "e500", "x", h)  # the retry really runs again instead of replaying a failure
    assert r.status_code == 502 and "idempotent-replayed" not in r.headers
    assert state(chaos)["started"] > before + 2


def test_work_survives_client_timeout_when_idempotent(chaos):
    """The app times out and retries with the same key: the first run finishes and the retry gets its result."""
    fake_set(chaos, hold=1.2)
    h, st = idem(), state(chaos)
    with pytest.raises(httpx.TimeoutException):
        ask(chaos, "hold", "ออกใบแจ้งหนี้", h, timeout=0.4)
    assert ask(chaos, "hold", "ออกใบแจ้งหนี้", h).status_code == 409  # still running, not started a second time
    assert wait_for(lambda: ask(chaos, "hold", "ออกใบแจ้งหนี้", h).status_code == 200, timeout=5)
    r = ask(chaos, "hold", "ออกใบแจ้งหนี้", h)
    assert r.headers["idempotent-replayed"] == "true"
    after = state(chaos)
    assert after["started"] == st["started"] + 1 and after["cancelled"] == st["cancelled"]
    fake_set(chaos, hold=1.5)


def test_idempotent_stream_cut_short_is_not_stored(chaos):
    h, before = idem(), state(chaos)["started"]
    with httpx.stream("POST", url(chaos), headers={**chaos["headers"], **h}, timeout=30,
                      json={"model": "long", "messages": [{"role": "user", "content": "x"}], "stream": True}) as r:
        for i, _ in enumerate(r.iter_lines()):
            if i > 4:
                break  # the app leaves mid-stream
    assert wait_for(lambda: state(chaos)["cancelled"] > 0)
    time.sleep(0.5)
    with httpx.stream("POST", url(chaos), headers={**chaos["headers"], **h}, timeout=30,
                      json={"model": "long", "messages": [{"role": "user", "content": "x"}], "stream": True}) as r:
        assert r.status_code == 200 and "idempotent-replayed" not in r.headers  # half a stream is never replayed
    assert state(chaos)["started"] == before + 2


# ---- the real deployment --------------------------------------------------------------------
def test_live_idempotent_replay(live):
    h = {**live["headers"], "Idempotency-Key": "live-" + uuid.uuid4().hex}
    body = {"model": "glimmer", "max_tokens": 600, "messages": [{"role": "user", "content": "สุ่มเลข 1 ถึง 1000000 มา 1 จำนวน"}]}
    a = httpx.post(live["base"] + "/v1/chat/completions", headers=h, json=body, timeout=120)
    t0 = time.time()
    b = httpx.post(live["base"] + "/v1/chat/completions", headers=h, json=body, timeout=120)
    assert a.status_code == b.status_code == 200 and a.content == b.content  # same answer, byte for byte
    assert b.headers["idempotent-replayed"] == "true" and time.time() - t0 < 1  # no second generation


def test_live_ready_and_resilience_config(live):
    r = httpx.get(live["base"] + "/readyz")
    d = r.json()
    assert r.status_code == 200 and d["status"] == "ready" and d["degraded_models"] == [] and d["upstreams"]["local-vllm"] is True


def test_a_model_that_is_still_loading_is_not_an_outage(chaos):
    """Started from the model library a minute ago: vLLM is still loading, so it is 'loading', not degraded."""
    rz = httpx.get(chaos["base"] + "/readyz").json()
    assert "warm" in rz["starting_models"] and "warm" not in rz["degraded_models"]
    assert "warm-old" not in rz["starting_models"]  # the loading window is bounded: past warmup_until it is judged like any other
    t0 = time.time()
    r = ask(chaos, "warm")
    assert r.status_code == 503 and r.json()["error"]["code"] == "model_loading" and r.headers["retry-after"] == "15" and time.time() - t0 < 1
    assert "กำลังโหลด" in r.json()["error"]["message"]
    assert any("warm" in e["detail"] for e in events(chaos, "model_starting")) and not any("'warm'" in e["detail"] for e in events(chaos, "degraded_on"))


def test_a_model_an_administrator_stopped_rests_instead_of_raising_an_outage(chaos):
    """The main model taken off its card on purpose: its names answer 503 model_resting, no degraded mode, no alert;
    once it answers health checks again it is back by itself."""
    fake_set(chaos, sick=True)
    try:
        chaos["store"].x("INSERT OR REPLACE INTO kv(k,v) VALUES('parked_upstreams',?)", (json.dumps(["sick"]),))
        assert wait_for(lambda: "sick" in httpx.get(chaos["base"] + "/readyz").json().get("resting_models", []))
        rz = httpx.get(chaos["base"] + "/readyz").json()
        assert "sick" not in rz["degraded_models"] and "sick-fb" not in rz.get("resting_models", [])   # a fallback elsewhere: not resting
        r = ask(chaos, "sick")
        assert r.status_code == 503 and r.json()["error"]["code"] == "model_resting" and "retry-after" not in r.headers
        assert ask(chaos, "sick-fb", "via-fallback").status_code == 200
        assert any("sick" in e["detail"] for e in events(chaos, "model_resting"))
    finally:
        fake_set(chaos, sick=False)
    assert wait_for(lambda: ask(chaos, "sick").status_code == 200)        # answering again: unparked on its own
    assert json.loads(chaos["store"].q("SELECT v FROM kv WHERE k='parked_upstreams'")[0]["v"]) == []
    assert "sick" not in httpx.get(chaos["base"] + "/readyz").json().get("resting_models", [])
