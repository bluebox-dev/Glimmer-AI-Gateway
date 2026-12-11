"""Phase 6: token pre-count, rate limits and quotas, cost tracking, model cascade, off-peak batch."""
import time
import uuid

import httpx
import pytest

from gateway.batch import in_window
from gateway.quota import month_start


def ask(c, model="ok", headers=None, content="hi", **kw):
    return httpx.post(c["base"] + "/v1/chat/completions", headers=headers or c["headers"], timeout=30,
                      json={"model": model, "messages": [{"role": "user", "content": content}], **kw})


def state(c):
    return httpx.get(c["fake"] + "/state").json()


def log_row(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("request was not logged")


def wait_for(cond, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.2)
    return None


@pytest.fixture
def mkkey(chaos):
    made = []

    def make(name=None, **limits):
        kid, key = chaos["store"].create_key(name or "pytest-q-" + uuid.uuid4().hex[:6], limits=limits)
        made.append(kid)
        return kid, {"Authorization": f"Bearer {key}"}
    yield make
    for kid in made:
        chaos["store"].revoke_key(kid)


@pytest.fixture(scope="module")
def admin(chaos):
    c = httpx.Client(base_url=chaos["base"], headers={"X-GW-Admin": "1"}, timeout=30)
    assert c.post("/admin/api/login", json={"password": "pytest-admin-pw"}).status_code == 200
    yield c
    c.close()


# ---- 37: rate limit and quota ---------------------------------------------------------------
def test_requests_per_minute(chaos, mkkey):
    kid, h = mkkey(rpm=3)
    rs = [ask(chaos, headers=h) for _ in range(4)]
    assert [r.status_code for r in rs] == [200, 200, 200, 429]
    assert [r.headers["x-ratelimit-remaining-requests"] for r in rs[:3]] == ["2", "1", "0"]
    e = rs[3].json()["error"]
    assert e["code"] == "rate_limit_exceeded" and e["type"] == "rate_limit_error" and 1 <= int(rs[3].headers["retry-after"]) <= 60
    assert ask(chaos).status_code == 200  # other keys are not affected
    chaos["store"].x("UPDATE rl SET ts=ts-61 WHERE key_id=?", (kid,))  # a minute later
    assert ask(chaos, headers=h).status_code == 200


def test_tokens_per_minute_counts_prompt_and_completion(chaos, mkkey):
    kid, h = mkkey(tpm=400)
    big = "คำ " * 150  # about 150 bytes x 3 / 3 = a few hundred estimated tokens
    r1 = ask(chaos, headers=h, content=big)
    assert r1.status_code == 200 and int(r1.headers["x-ratelimit-limit-tokens"]) == 400
    used = chaos["store"].q("SELECT SUM(tokens) t FROM rl WHERE key_id=?", (kid,))[0]["t"]
    assert used > 150
    for _ in range(40):  # the completion tokens are added when the answer is finished
        if chaos["store"].q("SELECT COUNT(*) c FROM rl WHERE key_id=? AND req=0", (kid,))[0]["c"]:
            break
        time.sleep(0.1)
    assert chaos["store"].q("SELECT SUM(tokens) t FROM rl WHERE key_id=? AND req=0", (kid,))[0]["t"] == 1
    r2 = ask(chaos, headers=h, content=big)
    assert r2.status_code == 429 and "token ต่อนาที" in r2.json()["error"]["message"]


def test_monthly_token_quota_per_key_and_team(chaos, mkkey, admin):
    kid, h = mkkey(monthly_tokens=25)  # each request is estimated at 18 tokens and billed 4
    for _ in range(3):  # the fake bills 3+1 tokens per request
        assert ask(chaos, headers=h).status_code == 200
        log = chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_id=? AND status=200", (kid,))
    wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_id=? AND status=200", (kid,))[0]["c"] == 3)
    time.sleep(10.5)  # usage figures are cached for 10 seconds
    r = ask(chaos, headers=h)
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_exceeded" and r.json()["error"]["type"] == "insufficient_quota"
    assert log
    # a team quota is shared by all of the team's keys
    team = "ทีม-" + uuid.uuid4().hex[:5]
    assert admin.post("/admin/api/teams", json={"name": team, "monthly_tokens": 22}).status_code == 200
    k1, h1 = mkkey(team=team)
    k2, h2 = mkkey(team=team)
    assert ask(chaos, headers=h1).status_code == 200 and ask(chaos, headers=h2).status_code == 200
    wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE team=? AND status=200", (team,))[0]["c"] == 2)
    time.sleep(10.5)
    r = ask(chaos, headers=h1)
    assert r.status_code == 429 and team in r.json()["error"]["message"]


def test_teams_can_be_renamed_and_deleted(admin):
    a, b = "team-" + uuid.uuid4().hex[:6], "team-" + uuid.uuid4().hex[:6]
    assert admin.post("/admin/api/teams", json={"name": a, "monthly_tokens": 500, "create": True}).status_code == 200
    assert admin.post("/admin/api/teams", json={"name": a, "create": True}).status_code == 409  # a second team of that name would overwrite the quota
    kid = admin.post("/admin/api/keys", json={"name": "pytest-team", "team": a}).json()["id"]
    admin.post("/admin/api/keys", json={"name": "pytest-team-2", "team": b})  # a team first named on a key is listed like any other
    key = lambda: next(k for k in admin.get("/admin/api/keys").json()["keys"] if k["id"] == kid)
    assert {a, b} <= set(admin.get("/admin/api/keys").json()["teams"])
    c = a + "-new"
    assert admin.post("/admin/api/teams", json={"name": b, "rename_from": a}).status_code == 409  # the name is taken
    assert admin.post("/admin/api/teams", json={"name": c, "rename_from": a, "monthly_tokens": 700}).status_code == 200
    teams = {t["name"]: t for t in admin.get("/admin/api/costs").json()["teams"]}
    assert key()["team"] == c and a not in teams and teams[c]["monthly_tokens"] == 700 and teams[c]["keys"] == 1
    r = admin.post("/admin/api/teams/delete", json={"name": c})
    assert r.status_code == 200 and r.json()["keys_unassigned"] == 1
    assert key()["team"] is None and c not in {t["name"] for t in admin.get("/admin/api/costs").json()["teams"]}  # the key still works, in no team
    assert admin.post("/admin/api/teams/delete", json={"name": c}).status_code == 404
    assert admin.post("/admin/api/teams", json={"name": b, "monthly_budget": -1}).status_code == 400
    assert any(e["action"] == "team_delete" and e["target"] == c for e in admin.get("/admin/api/audit?limit=20").json()["rows"])


# ---- 36 + 38: token count before sending, and cost -----------------------------------------------
def test_cost_is_recorded_per_request(chaos, mkkey, admin):
    kid, h = mkkey("pytest-cost", team="finance", monthly_budget=0.001)
    r = ask(chaos, headers=h)
    row = log_row(chaos, r.headers["x-request-id"])
    assert row["prompt_tokens"] == 3 and row["completion_tokens"] == 1
    assert row["cost"] == pytest.approx((3 * 100 + 1 * 200) / 1e6) and row["team"] == "finance"  # 0.0005 THB
    r2 = ask(chaos, "echo", headers=h)
    assert log_row(chaos, r2.headers["x-request-id"])["cost"] == 0  # a model with no price set
    d = admin.get("/admin/api/costs").json()
    mine = next(x for x in d["by_key"] if x["key_name"] == "pytest-cost")
    assert mine["requests"] >= 2 and mine["cost"] == pytest.approx(0.0005) and d["currency"] == "THB"
    assert next(t for t in d["teams"] if t["name"] == "finance")["cost"] >= 0.0005
    ask(chaos, headers=h)  # 0.0010 THB: the monthly budget of 0.001 is now used up
    wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_id=? AND cost>0", (kid,))[0]["c"] == 2)
    a = wait_for(lambda: chaos["store"].q("SELECT * FROM alerts WHERE rule='budget' AND key LIKE 'key:pytest-cost:%'"), 15)
    assert a and "pytest-cost" in a[0]["title"]
    time.sleep(10.5)
    r = ask(chaos, headers=h)
    assert r.status_code == 429 and r.json()["error"]["code"] == "budget_exceeded"


def test_default_rate_limits(chaos, mkkey, admin):
    """A key with no rate limit of its own follows the default; a key's own limit wins; clearing the default lifts it."""
    kid, h = mkkey("pytest-default-limit")
    _, own = mkkey("pytest-own-limit", rpm=5)
    hdr = {"X-GW-Admin": "1"}
    try:
        assert admin.post("/admin/api/default-limits", json={"rpm": 2}, headers=hdr).json() == {"rpm": 2}
        assert admin.get("/admin/api/default-limits").json() == {"rpm": 2}
        rs = [ask(chaos, headers=h) for _ in range(3)]
        assert [r.status_code for r in rs] == [200, 200, 429] and rs[2].json()["error"]["code"] == "rate_limit_exceeded"
        assert [ask(chaos, headers=own).status_code for _ in range(4)] == [200] * 4  # its own 5/minute, not the default 2
        me = httpx.get(chaos["base"] + "/v1/me", headers=h, verify=False).json()
        assert me["limits"]["requests_per_minute"] == 2
        assert admin.post("/admin/api/default-limits", json={"rpm": -1}, headers=hdr).status_code == 400
    finally:
        assert admin.post("/admin/api/default-limits", json={}, headers=hdr).json() == {}
    assert ask(chaos, headers=h).status_code == 200
    assert chaos["store"].q("SELECT COUNT(*) c FROM audit WHERE action='default_limits'")[0]["c"] >= 2


def test_analytics_by_range(chaos, mkkey, admin):
    """Usage for a chosen window: totals, time buckets, per model and per app all describe the same requests."""
    _, h = mkkey("pytest-analytics")
    for model in ("ok", "ok", "echo"):
        assert ask(chaos, model, headers=h).status_code == 200
    wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_name='pytest-analytics'")[0]["c"] == 3)
    for rng, n in (("1h", 12), ("4h", 16), ("24h", 24), ("7d", 7), ("30d", 30)):
        d = admin.get("/admin/api/analytics", params={"range": rng}).json()
        assert d["range"] == rng and len(d["buckets"]) == n and d["buckets"][1]["t"] - d["buckets"][0]["t"] == d["bucket_seconds"]
        assert d["buckets"][-1]["t"] <= d["end"] < d["buckets"][-1]["t"] + d["bucket_seconds"]  # the last bucket is the current one
        for f in ("requests", "errors", "prompt_tokens", "completion_tokens"):
            assert sum(b[f] for b in d["buckets"]) == d["totals"][f] == sum(m[f] for m in d["models"]) == sum(a[f] for a in d["apps"]), (rng, f)
        assert sum(b["cost"] for b in d["buckets"]) == pytest.approx(d["totals"]["cost"])
        app = next(a for a in d["apps"] if a["key_name"] == "pytest-analytics")
        assert app["requests"] == 3 and {m["model"]: m["requests"] for m in app["models"]} == {"ok": 2, "echo": 1}
        assert app["cost"] == pytest.approx(2 * 0.0005) and app["last_ts"] > d["start"] and "pytest-analytics" in d["keys"]
        assert sum(v["requests"] for b in d["buckets"] for v in b["by_model"].values()) == d["totals"]["requests"]
        assert set(d["previous"]) >= {"requests", "cost", "errors"}
    mine = admin.get("/admin/api/analytics", params={"range": "24h", "key": "pytest-analytics"}).json()
    assert mine["totals"]["requests"] == 3 and [a["key_name"] for a in mine["apps"]] == ["pytest-analytics"]
    assert admin.get("/admin/api/analytics", params={"range": "1y"}).status_code == 400
    assert httpx.get(chaos["base"] + "/admin/api/analytics", verify=False).status_code == 401


def test_month_start_uses_local_time():
    t = 1_796_000_000  # 2026-11-30 01:33 UTC = 08:33 in Bangkok
    assert time.gmtime(month_start("UTC", t))[:5] == (2026, 11, 1, 0, 0)
    assert time.gmtime(month_start("Asia/Bangkok", t))[:5] == (2026, 10, 31, 17, 0)  # midnight in Bangkok


# ---- 39: model cascade -----------------------------------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_cascade_small_model_answers_when_good_enough(chaos, stream):
    before = state(chaos)["models"]
    r = ask(chaos, "auto", content="สวัสดีครับ", stream=stream)
    assert r.status_code == 200 and r.headers["x-cascade-step"] == "1/2" and r.headers["x-cascade-model"] == "echo"
    assert "ตอบกลับ: สวัสดีครับ" in r.text and '"auto"' in r.text and "REAL-MODEL" not in r.text
    assert state(chaos)["models"][len(before) and -1] == "echo"  # the big model was never called
    if stream:
        assert r.headers["content-type"].startswith("text/event-stream") and r.text.rstrip().endswith("data: [DONE]")
    row = log_row(chaos, r.headers["x-request-id"] + ".1")
    assert row["cascade"] == "auto:1/2" and row["model"] == "auto" and row["target"] == "echo"


@pytest.mark.parametrize("stream", [False, True])
def test_cascade_escalates_when_small_model_is_unsure(chaos, stream):
    r = ask(chaos, "auto", content="ไม่ทราบ", stream=stream)  # the small model's answer contains "ไม่ทราบ"
    assert r.status_code == 200 and r.headers["x-cascade-step"] == "2/2" and r.headers["x-cascade-model"] == "ok"
    assert "ไม่ทราบ" not in r.text
    assert state(chaos)["models"][-2:] == ["echo", "ok"]
    rid = r.headers["x-request-id"]
    assert log_row(chaos, rid + ".1")["target"] == "echo" and log_row(chaos, rid + ".2")["target"] == "ok"  # both are accounted for
    assert log_row(chaos, rid + ".2")["cost"] > 0


def test_cascade_respects_permissions(chaos, mkkey):
    kid, key = chaos["store"].create_key("pytest-casc", allowed_models=["auto"])
    h = {"Authorization": f"Bearer {key}"}
    assert ask(chaos, "auto", headers=h).status_code == 200      # allowed to use the cascade...
    assert ask(chaos, "ok", headers=h).status_code == 403        # ...but not its big model directly
    chaos["store"].revoke_key(kid)


# ---- 40: batch at off-peak ----------------------------------------------------------------------------
def test_batch_runs_and_returns_results(chaos):
    reqs = [{"custom_id": f"job-{i}", "body": {"model": "echo", "messages": [{"role": "user", "content": f"งาน {i}"}]}} for i in range(5)]
    reqs.append({"custom_id": "bad", "body": {"model": "nope", "messages": []}})
    r = httpx.post(chaos["base"] + "/v1/batches", headers=chaos["headers"], json={"requests": reqs, "window": "now"})
    assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["request_counts"]["total"] == 6
    bid = r.json()["id"]
    done = wait_for(lambda: (lambda b: b if b["status"] == "completed" else None)(
        httpx.get(f"{chaos['base']}/v1/batches/{bid}", headers=chaos["headers"]).json()), 15)
    assert done and done["request_counts"] == {"total": 6, "completed": 5, "failed": 1}
    res = httpx.get(f"{chaos['base']}/v1/batches/{bid}/results", headers=chaos["headers"]).json()["results"]
    assert [x["custom_id"] for x in res] == [f"job-{i}" for i in range(5)] + ["bad"]
    assert res[2]["body"]["choices"][0]["message"]["content"] == "ตอบกลับ: งาน 2" and res[2]["status_code"] == 200
    assert res[5]["status"] == "failed" and res[5]["body"]["error"]["code"] == "model_not_found"
    assert chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE id LIKE ?", (bid + ".%",))[0]["c"] == 6  # logged like any request
    # another app cannot read it
    kid, other = chaos["store"].create_key("pytest-other-batch")
    assert httpx.get(f"{chaos['base']}/v1/batches/{bid}", headers={"Authorization": f"Bearer {other}"}).status_code == 404
    chaos["store"].revoke_key(kid)


def test_off_peak_batch_waits_for_the_window(chaos):
    body = {"requests": [{"custom_id": "later", "body": {"model": "echo", "messages": [{"role": "user", "content": "x"}]}}]}
    r = httpx.post(chaos["base"] + "/v1/batches", headers=chaos["headers"], json=body)  # default window: off_peak
    bid = r.json()["id"]
    assert r.json()["window"] == "off_peak" and r.json()["off_peak_window"] == "03:00-03:01"
    time.sleep(1.5)
    assert httpx.get(f"{chaos['base']}/v1/batches/{bid}", headers=chaos["headers"]).json()["status"] == "queued"  # not yet
    c = httpx.post(f"{chaos['base']}/v1/batches/{bid}/cancel", headers=chaos["headers"]).json()
    assert c["status"] == "cancelled"
    assert httpx.post(chaos["base"] + "/v1/batches", headers=chaos["headers"], json={"requests": []}).status_code == 400
    assert httpx.post(chaos["base"] + "/v1/batches", json=body).status_code == 401


def test_window_logic():
    def at(h, m=0):
        return 1_796_000_000 - (1_796_000_000 % 86400) + h * 3600 + m * 60  # that time of day, UTC
    assert in_window("22:00-06:00", "UTC", at(23)) and in_window("22:00-06:00", "UTC", at(2)) and not in_window("22:00-06:00", "UTC", at(12))
    assert in_window("01:00-05:00", "UTC", at(1)) and not in_window("01:00-05:00", "UTC", at(5))
    assert in_window("22:00-06:00", "Asia/Bangkok", at(16)) and not in_window("22:00-06:00", "Asia/Bangkok", at(2))  # 23:00 / 09:00 in Bangkok
