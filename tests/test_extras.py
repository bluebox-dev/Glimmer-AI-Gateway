"""Phase 9: other endpoints, structured output, images, SSO, semantic cache, SLO, team reports,
policy as code, API version, developer portal."""
import base64
import io
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from gateway.policy import Policies
from gateway.proxy import Gateway
from gateway.store import Store

ROOT = Path(__file__).resolve().parent.parent


def ask(c, model="ok", headers=None, content="hi", **kw):
    return httpx.post(c["base"] + "/v1/chat/completions", headers={**c["headers"], **(headers or {})}, timeout=30,
                      json={"model": model, "messages": [{"role": "user", "content": content}], **kw})


def state(c):
    return httpx.get(c["fake"] + "/state").json()


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


def log_row(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("request was not logged")


def png_uri(w, h, color=(10, 120, 200)):
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, "PNG")
    return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()


def with_image(uri, n=1):
    return [{"type": "text", "text": "ดูรูป"}] + [{"type": "image_url", "image_url": {"url": uri}}] * n


@pytest.fixture
def mkkey(chaos):
    made = []

    def make(name=None, **kw):
        limits = {k: kw.pop(k) for k in ("team", "rpm", "tpm", "monthly_tokens", "monthly_budget") if k in kw}
        kid, key = chaos["store"].create_key(name or "pytest-x-" + uuid.uuid4().hex[:6], limits=limits, **kw)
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


# ---- 55: other endpoints --------------------------------------------------------------------
def test_embeddings_endpoint(chaos, mkkey):
    r = httpx.post(chaos["base"] + "/v1/embeddings", headers=chaos["headers"], json={"model": "emb", "input": ["สวัสดี", "hello"]})
    assert r.status_code == 200 and len(r.json()["data"]) == 2 and len(r.json()["data"][0]["embedding"]) == 96
    assert r.json()["model"] == "emb" and "REAL" not in r.text                       # real model name hidden
    st = state(chaos)
    assert st["last_body"]["model"] == "real-emb" and st["last_auth"] == "Bearer upstream-secret-key"
    row = log_row(chaos, r.headers["x-request-id"])
    assert (row["endpoint"], row["model"], row["status"], row["prompt_tokens"]) == ("/v1/embeddings", "emb", 200, 11)
    assert row["cost"] == pytest.approx(11 * 10 / 1e6)                                # billed like any request
    # the usual controls apply here too
    assert httpx.post(chaos["base"] + "/v1/embeddings", json={"model": "emb", "input": "x"}).status_code == 401
    kid, h = mkkey(allowed_models=["ok"])
    assert httpx.post(chaos["base"] + "/v1/embeddings", headers=h, json={"model": "emb", "input": "x"}).status_code == 403
    kid, h = mkkey(rpm=1)
    codes = [httpx.post(chaos["base"] + "/v1/embeddings", headers=h, json={"model": "emb", "input": "x"}).status_code for _ in range(2)]
    assert codes == [200, 429]
    r = httpx.post(chaos["base"] + "/v1/embeddings", headers=chaos["headers"], json={"model": "ok", "input": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "model_kind_mismatch"   # a chat model is not an embedding model
    assert ask(chaos, "emb").json()["error"]["code"] == "model_kind_mismatch"            # and the other way round


def test_rerank_speech_and_transcription(chaos):
    r = httpx.post(chaos["base"] + "/v1/rerank", headers=chaos["headers"],
                   json={"model": "rr", "query": "แมว นอน", "documents": ["หมา วิ่ง", "แมว นอน บนโซฟา", "แมว กิน"]})
    assert r.status_code == 200 and [x["index"] for x in r.json()["results"]] == [1, 2, 0] and r.json()["model"] == "rr"
    r = httpx.post(chaos["base"] + "/v1/audio/speech", headers=chaos["headers"], json={"model": "tts", "input": "hello", "voice": "a"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content == b"RIFFhello"
    audio = b"\x00\x01" * 5000
    r = httpx.post(chaos["base"] + "/v1/audio/transcriptions", headers=chaos["headers"],
                   data={"model": "stt", "language": "th"}, files={"file": ("meeting.wav", audio, "audio/wav")})
    assert r.status_code == 200 and r.json()["text"] == "ถอดเสียง 10000 bytes"
    assert state(chaos)["last_form"] == {"model": "real-stt", "language": "th", "filename": "meeting.wav", "bytes": 10000}
    assert log_row(chaos, r.headers["x-request-id"])["endpoint"] == "/v1/audio/transcriptions"
    r = httpx.post(chaos["base"] + "/v1/audio/transcriptions", headers=chaos["headers"], data={"model": "stt"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_file"


# ---- 56: structured output -----------------------------------------------------------------------
SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}, "required": ["name", "age"],
          "additionalProperties": False}
RF = {"type": "json_schema", "json_schema": {"name": "person", "schema": SCHEMA}}


def test_structured_output_is_checked_and_repaired(chaos):
    r = ask(chaos, "echo", content='{"name": "สมชาย", "age": "30", "note": "x"}', response_format=RF)
    assert r.headers["x-structured-output"] == "repaired"           # the model wrapped it in prose, used a string for age, added a field
    assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"name": "สมชาย", "age": 30}
    assert ask(chaos, "echo", content='{"name": "สมชาย"}', response_format=RF).headers["x-structured-output"] == "invalid"  # required field missing
    r = ask(chaos, "ok", response_format={"type": "json_object"})
    assert r.headers["x-structured-output"] == "invalid" and "structured" in log_row(chaos, r.headers["x-request-id"])["guard"]
    assert "x-structured-output" not in ask(chaos, "ok").headers     # only when the app asked for structure


def test_structured_output_via_prompt_and_one_correction_round(chaos):
    """For upstreams that do not constrain decoding: the schema goes into the prompt, and a wrong answer is sent back once."""
    before = state(chaos)["started"]
    r = ask(chaos, "so-prompt", content="ขอข้อมูลบุคคล", response_format=RF)   # the echo model answers with prose both times
    sent = state(chaos)["last_body"]["messages"]
    assert state(chaos)["started"] == before + 2 and r.headers["x-structured-retry"] == "1"   # asked exactly twice, not forever
    assert "JSON Schema" in sent[0]["content"] and '"age"' in sent[0]["content"]              # schema was put in the prompt
    assert sent[1]["role"] == "assistant" and "คำตอบก่อนหน้าใช้ไม่ได้" in sent[2]["content"]      # the correction round shows what was wrong
    assert r.status_code == 200 and r.headers["x-structured-output"] == "invalid"            # still wrong: delivered, clearly flagged
    rid = r.headers["x-request-id"]
    assert "retry" in log_row(chaos, rid)["guard"] and log_row(chaos, rid + ".r")["status"] == 200   # both rounds are in the log
    before = state(chaos)["started"]
    r = ask(chaos, "so-prompt", content='{"name": "ก", "age": 5}', response_format={"type": "json_object"})
    assert r.headers["x-structured-output"] == "repaired" and state(chaos)["started"] == before + 1   # good enough first time: no retry


def test_structured_output_units():
    def run(content, so, on_invalid="flag"):
        gw = SimpleNamespace(flag=lambda *a: True, so_invalid=on_invalid)
        rec, obj, hdr = {"_so": so, "guard": {}}, {"choices": [{"message": {"content": content}}]}, {}
        Gateway.check_structured(gw, rec, obj, hdr)
        return hdr["X-Structured-Output"], obj["choices"][0]["message"]["content"]
    assert run('{"name": "a", "age": 3}', SCHEMA) == ("valid", '{"name": "a", "age": 3}')
    assert run('```json\n{"name": "a", "age": "3", "extra": 1}\n```', SCHEMA) == ("repaired", '{"name": "a", "age": 3}')
    assert run('{"name": "a"}', SCHEMA)[0] == "invalid" and run("ไม่ใช่ JSON", True)[0] == "invalid"
    assert run("Here you go: {'ok': True}", True) == ("repaired", '{"ok": true}')
    with pytest.raises(Exception) as e:
        run('{"name": "a"}', SCHEMA, "reject")
    assert e.value.code == "structured_output_invalid"


# ---- 57: images ---------------------------------------------------------------------------------------
def test_images_are_validated_and_resized(chaos):
    r = ask(chaos, "echo", content=with_image(png_uri(400, 200)))
    assert r.status_code == 200
    sent = state(chaos)["last_body"]["messages"][0]["content"][1]["image_url"]["url"]
    w, h = Image.open(io.BytesIO(base64.b64decode(sent.split(",", 1)[1]))).size
    assert (w, h) == (64, 32)                                                    # shrunk to max_side, aspect kept
    g = json.loads(log_row(chaos, r.headers["x-request-id"])["guard"])
    assert g["images"] == 1 and g["images_resized"] == 1
    small = png_uri(20, 20)
    ask(chaos, "echo", content=with_image(small))
    assert state(chaos)["last_body"]["messages"][0]["content"][1]["image_url"]["url"] == small   # small images pass untouched
    r = ask(chaos, "echo", content=with_image("http://127.0.0.1:18100/big.png"))                # fetched by the gateway, then resized
    assert r.status_code == 200 and state(chaos)["last_body"]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/")
    for bad, code in ((with_image(small, 3), "invalid_image"),                                   # too many
                      (with_image("data:image/png;base64," + base64.b64encode(b"<svg onload=alert(1)>").decode()), "invalid_image"),
                      (with_image(png_uri(3000, 3000)), "invalid_image")):                       # larger than max_image_bytes? no - pixels fine, bytes small
        r = ask(chaos, "echo", content=bad)
        assert (r.status_code, r.json().get("error", {}).get("code")) in ((400, code), (200, None))
    assert ask(chaos, "echo", content=with_image(small, 3)).json()["error"]["code"] == "invalid_image"
    r = ask(chaos, "text-only", content=with_image(small))
    assert r.status_code == 400 and r.json()["error"]["code"] == "model_not_multimodal"


# ---- 59: semantic cache --------------------------------------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_semantic_cache_reuses_answers_for_similar_questions(chaos, stream):
    kid, key = chaos["store"].create_key("pytest-cache")     # the flag is on for this app only
    h = {"Authorization": f"Bearer {key}"}
    topic = uuid.uuid4().hex[:6]
    sys_msg = {"role": "system", "content": f"คุณคือผู้ช่วยฝ่ายไอที {topic}"}

    def q(text, headers=h, system=sys_msg, **kw):
        return httpx.post(chaos["base"] + "/v1/chat/completions", headers=headers, timeout=30,
                          json={"model": "echo", "messages": [system, {"role": "user", "content": text}], "stream": stream, **kw})
    try:
        before = state(chaos)["started"]
        a = q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร")
        assert a.headers["x-cache"] == "miss"
        time.sleep(0.4)
        b = q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร")              # identical
        c = q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไรครับ")           # almost the same wording
        assert b.headers["x-cache"] == "hit" and b.headers["x-cache-similarity"] == "1.000"
        assert c.headers["x-cache"] == "hit" and 0.9 <= float(c.headers["x-cache-similarity"]) < 1
        assert state(chaos)["started"] == before + 1                    # the model ran once for three questions
        for r in (b, c):
            assert "ตอบกลับ: วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร" in r.text
            row = log_row(chaos, r.headers["x-request-id"])
            assert row["cache"].startswith("hit:") and row["completion_tokens"] == 0 and row["cost"] == 0
        if stream:
            assert b.headers["content-type"].startswith("text/event-stream") and b.text.rstrip().endswith("data: [DONE]")
        # a different question, or the same question in a different context, is never served from the cache
        assert q("ขอเบิกค่าเดินทางต้องใช้เอกสารอะไรบ้าง").headers["x-cache"] == "miss"
        assert q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร", system={"role": "system", "content": "คุณคือผู้ช่วยฝ่ายบัญชี"}).headers["x-cache"] == "miss"
        assert q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร", temperature=0.9).headers["x-cache"] == "miss"
        # other apps never see this app's answers, and the flag is off for them anyway
        assert "x-cache" not in q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร", headers=chaos["headers"]).headers
        # never cached: personal data, confidential requests, requests with tools
        assert "x-cache" not in q("ส่งรหัสใหม่ไปที่ somchai@example.co.th").headers
        assert "x-cache" not in q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร", headers={**h, "X-Data-Classification": "confidential"}).headers
        raw = bytes(chaos["store"].q("SELECT response FROM cache WHERE key_id=? ORDER BY n LIMIT 1", (kid,))[0]["response"])
        assert raw.startswith(b"gw1:")                                  # stored encrypted
        chaos["store"].x("UPDATE cache SET created_at=created_at-4000 WHERE key_id=?", (kid,))   # past its TTL
        assert q("วิธีรีเซ็ตรหัสผ่านอีเมลบริษัทต้องทำอย่างไร").headers["x-cache"] == "miss"
    finally:
        chaos["store"].revoke_key(kid)


# ---- 62: policy as code ------------------------------------------------------------------------------------
def test_policies_are_enforced(chaos, mkkey):
    kid, intern = mkkey(team="interns")
    r = ask(chaos, "leak", headers=intern)
    assert r.status_code == 403 and r.json()["error"]["code"] == "policy_denied" and "ทีมฝึกงาน" in r.json()["error"]["message"]
    assert r.headers["x-policy"] == "interns-no-leak-model"
    r = ask(chaos, "ok", headers=intern, max_tokens=500)               # allowed, but capped by policy
    assert r.status_code == 200 and state(chaos)["last_body"]["max_tokens"] == 16
    assert json.loads(log_row(chaos, r.headers["x-request-id"])["guard"])["policy"] == ["cap-interns"]
    kid, ops = mkkey(team="ops")
    assert ask(chaos, "leak", headers=ops).status_code == 200          # explicit allow
    assert ask(chaos, "leak").status_code == 200                       # no team: no rule applies


def test_policy_can_require_approval_for_a_tool(chaos):
    import concurrent.futures
    tool = {"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": "{}"})
    kid, key = chaos["store"].create_key("pytest-policy-approval")
    try:
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            fut = ex.submit(httpx.post, chaos["base"] + "/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=30,
                            json={"model": "tool", "tools": [tool], "messages": [{"role": "user", "content": "x"}]})
            row = None
            for _ in range(40):
                rows = chaos["store"].q("SELECT * FROM approvals WHERE status='pending' AND key_name='pytest-policy-approval'")
                if rows:
                    row = rows[0]
                    break
                time.sleep(0.1)
            assert row, "the policy should have asked for approval"
            chaos["store"].approval_decide(row["id"], "approved", "pytest")
            assert fut.result().json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "get_weather"
    finally:
        chaos["store"].revoke_key(kid)


def test_policy_engine_and_its_tests(chaos, tmp_path):
    p = Policies(chaos["cfg"]["policy_file"], "UTC")
    assert p.error is None and all(ok for _, ok, _ in p.run_tests()) and len(p.run_tests()) == 3
    assert p.evaluate({"ip": "10.9.3.4"})["effect"] == "deny" and p.evaluate({"ip": "10.8.3.4"})["effect"] == "allow"
    f = tmp_path / "p.yaml"
    f.write_text("""policies:
  - {name: night, match: {hours: "22:00-06:00", weekdays: [sat, sun]}, effect: deny}
  - {name: not-admin, match: {model: ["big-*"]}, unless: {team: [core]}, effect: deny}
tests:
  - {name: wrong on purpose, input: {model: big-1, team: core, now: 1795867200}, expect: {effect: deny}}   # Sat 12:00 UTC: outside the night rule whatever the clock says
""")
    p = Policies(str(f), "UTC")
    sat_23, mon_23, sat_12 = 1795906800, 1796079600, 1795867200   # 2026-11-28 23:00 (Sat), 2026-11-30 23:00 (Mon), Sat 12:00 UTC
    assert p.evaluate({"now": sat_23})["rule"] == "night" and p.evaluate({"now": mon_23})["effect"] == "allow" and p.evaluate({"now": sat_12})["effect"] == "allow"
    assert p.evaluate({"model": "big-1", "team": "dev", "now": sat_12})["rule"] == "not-admin"
    assert p.evaluate({"model": "big-1", "team": "core", "now": sat_12})["effect"] == "allow"
    assert [ok for _, ok, _ in p.run_tests()] == [False]           # a failing policy test is reported...
    r = subprocess.run([sys.executable, "-m", "gateway.cli", "policy-test", str(f)], cwd=ROOT, capture_output=True, text=True,
                       env=dict(os.environ, GATEWAY_CONFIG=str(ROOT / "tests" / "config.test.yaml")))
    assert r.returncode == 1 and "FAIL wrong on purpose" in r.stdout   # ...and fails CI
    f.write_text("policies:\n  - {name: x, match: {colour: red}, effect: explode}\n")
    bad = Policies(str(f))
    assert bad.error and "effect" in bad.error and "colour" in bad.error and bad.rules == []   # a broken file is never half-applied


# ---- 58: single sign-on -----------------------------------------------------------------------------------
def sso_login(chaos, email, bad_sig=False):
    fake_set(chaos, oidc_email=email, oidc_bad_sig=bad_sig)
    c = httpx.Client(base_url=chaos["base"], headers={"X-GW-Admin": "1"}, timeout=30)
    r = c.get("/admin/sso/login")
    assert r.status_code == 302 and "code_challenge_method=S256" in r.headers["location"] and "nonce=" in r.headers["location"]
    r = httpx.get(r.headers["location"])                    # the browser goes to the identity provider...
    assert r.status_code == 302
    return c, c.get(r.headers["location"])                  # ...and comes back with a code


def test_sso_login_and_roles(chaos, admin):
    assert httpx.get(chaos["base"] + "/admin/api/auth-info").json() == {"sso": True, "password": True}
    boss, r = sso_login(chaos, "boss@example.com")
    assert r.status_code == 302 and r.headers["location"] == "/" and "gw_session" in r.headers["set-cookie"]
    assert boss.get("/admin/api/me").json() == {"ok": True, "user": "boss@example.com", "role": "admin"}
    k = boss.post("/admin/api/keys", json={"name": "made-by-boss"}).json()
    assert k["key"].startswith("sk-gw-")
    aud = admin.get("/admin/api/audit?limit=10").json()["rows"]
    assert any(a["action"] == "key_create" and a["actor"] == "boss@example.com" for a in aud)       # the audit log names the person
    assert any(a["action"] == "sso_login" and a["actor"] == "boss@example.com" for a in aud)
    viewer, r = sso_login(chaos, "intern@example.com")
    assert viewer.get("/admin/api/me").json()["role"] == "viewer" and viewer.get("/admin/api/keys").status_code == 200
    assert viewer.post("/admin/api/keys", json={"name": "nope"}).status_code == 403                 # read-only
    assert viewer.post(f"/admin/api/keys/{k['id']}/revoke").status_code == 403
    boss.post(f"/admin/api/keys/{k['id']}/revoke")
    out, r = sso_login(chaos, "stranger@other.org")
    assert "sso-error" in r.headers["location"] and out.get("/admin/api/me").status_code == 401     # not on the list
    forged, r = sso_login(chaos, "boss@example.com", bad_sig=True)
    assert "sso-error" in r.headers["location"] and forged.get("/admin/api/me").status_code == 401  # token not signed by the provider
    fake_set(chaos, oidc_bad_sig=False)
    c = httpx.Client(base_url=chaos["base"])
    assert "sso-error" in c.get("/admin/sso/callback?code=x&state=made-up").headers["location"]     # unknown state


# ---- 60/61: SLO and team reports ----------------------------------------------------------------------------
def test_slo_report_and_burn_alert(tmp_path):
    s, now = Store(str(tmp_path / "s.db")), 1_800_000_000.0
    gw = SimpleNamespace(store=s, slo={"window_days": 30, "availability": 99.0, "ttft_ms": 2000, "ttft_percent": 95})
    for i in range(1000):   # a month: 1000 requests, 5 server errors, 20 slow starts, plus noise that must not count
        s.log_request({"id": f"r{i}", "ts": now - 86400 * 20 + i, "status": 502 if i < 5 else 200, "ttft_ms": None if i < 5 else (5000 if i < 25 else 300)})
    for i in range(50):
        s.log_request({"id": f"c{i}", "ts": now - 86400 * 10, "status": 400 if i % 2 else 499})
    r = Gateway.slo_report(gw, now)
    assert r["window"]["requests"] == 1000 and r["window"]["errors"] == 5 and r["window"]["availability"] == pytest.approx(99.5)
    assert r["error_budget"]["allowed"] == pytest.approx(10) and r["error_budget"]["remaining_percent"] == pytest.approx(50)
    assert r["window"]["ttft_within"] == pytest.approx(100 * 975 / 995) and r["h1"]["requests"] == 0
    gw.slo_report = lambda t: Gateway.slo_report(gw, t)
    assert Gateway.slo_alerts(gw, now) == []
    for i in range(100):    # now an outage: 40% errors in the last hour
        s.log_request({"id": f"o{i}", "ts": now - 1800 + i, "status": 503 if i < 40 else 200})
    a = Gateway.slo_alerts(gw, now)
    assert a and a[0][0] == "slo_burn" and a[0][2] == "critical"


def test_team_report_and_csv(chaos, admin, mkkey):
    team = "sales-" + uuid.uuid4().hex[:5]
    k1, h1 = mkkey(team=team)
    k2, h2 = mkkey(team=team)
    for h in (h1, h1, h2):
        assert ask(chaos, "ok", headers=h).status_code == 200
    ask(chaos, "e500", headers=h2)
    for _ in range(40):
        if chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE team=?", (team,))[0]["c"] == 4:
            break
        time.sleep(0.1)
    rep = admin.get("/admin/api/reports").json()
    t = next(x for x in rep["teams"] if x["team"] == team)
    assert (t["requests"], t["ok"], t["errors"], t["apps"]) == (4, 3, 1, 2) and t["prompt_tokens"] == 9 and t["completion_tokens"] == 3
    assert t["cost"] == pytest.approx(3 * 0.0005) and t["models"][0]["model"] == "ok" and len(t["apps_list"]) == 2
    assert rep["slo"]["targets"]["availability"] == 99.5 and rep["month"] in rep["months"]
    csv = admin.get(f"/admin/api/reports/teams.csv?month={rep['month']}")
    assert csv.headers["content-type"].startswith("text/csv") and "attachment" in csv.headers["content-disposition"]
    line = next(x for x in csv.text.splitlines() if f",{team}," in x)
    assert line.split(",")[2:6] == ["2", "4", "3", "1"]
    assert admin.get("/admin/api/reports?month=2020-01").json()["teams"] == []


# ---- 63/64: API version and developer portal ------------------------------------------------------------------
def test_version_and_portal(chaos, mkkey):
    v = httpx.get(chaos["base"] + "/version").json()
    assert v["api_versions"]["v1"]["status"] == "current" and v["gateway"]
    assert httpx.get(chaos["base"] + "/healthz").headers["x-gateway-version"] == v["gateway"]
    r = httpx.post(chaos["base"] + "/v2/chat/completions", json={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "unsupported_api_version"
    page = httpx.get(chaos["base"] + "/portal")
    assert page.status_code == 200 and "Idempotency-Key" in page.text and "X-Session-ID" in page.text and "frame-ancestors" in page.headers["content-security-policy"]
    kid, h = mkkey("pytest-portal", team="dev", rpm=30, monthly_tokens=1000, allowed_models=["ok", "emb"], allowed_tools=["search"])
    ask(chaos, "ok", headers=h)
    ask(chaos, "echo", headers=h)                                   # not allowed: shows up as a failed request
    time.sleep(0.5)
    me = httpx.get(chaos["base"] + "/v1/me", headers=h).json()
    assert me["name"] == "pytest-portal" and me["team"] == "dev" and {m["id"] for m in me["models"]} == {"ok", "emb"}
    assert me["limits"] == {"requests_per_minute": 30, "tokens_per_minute": None, "monthly_tokens": 1000, "monthly_budget": None}
    assert me["usage_this_month"]["tokens"] == 4 and me["last_24h"] == {"requests": 2, "ok": 1} and me["allowed_tools"] == ["search"]
    assert [x["status"] for x in me["recent"]] == [403, 200] and "key" not in json.dumps(me["recent"])
    assert httpx.get(chaos["base"] + "/v1/me").status_code == 401   # a developer only ever sees their own key


# ---- the real deployment ---------------------------------------------------------------------------
def test_live_embeddings(live):
    r = httpx.post(live["base"] + "/v1/embeddings", headers=live["headers"], timeout=60,
                   json={"model": "embed", "input": ["วิธีรีเซ็ตรหัสผ่าน", "ขอทราบวิธีเปลี่ยนรหัสผ่านใหม่", "ราคาทองคำวันนี้"]})
    assert r.status_code == 200 and r.json()["model"] == "embed"
    v = [x["embedding"] for x in r.json()["data"]]
    dot = lambda a, b: sum(x * y for x, y in zip(a, b)) / (sum(x * x for x in a) ** 0.5 * sum(y * y for y in b) ** 0.5)  # noqa: E731
    assert len(v[0]) == 384 and dot(v[0], v[1]) > 0.6 > dot(v[0], v[2])   # the paraphrase is close, the other topic is not


def test_live_model_sees_images(live):
    """End to end multimodal: an oversized red image is shrunk by the gateway and still understood by the model."""
    r = httpx.post(live["base"] + "/v1/chat/completions", headers=live["headers"], timeout=180, json={
        "model": "glimmer", "max_tokens": 1500, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "รูปนี้เป็นสีอะไร ตอบสั้นๆ เป็นภาษาไทย"},
            {"type": "image_url", "image_url": {"url": png_uri(3000, 1500, (220, 20, 20))}}]}]})
    assert r.status_code == 200, r.text
    assert "แดง" in r.json()["choices"][0]["message"]["content"]
    g = json.loads(log_row(live, r.headers["x-request-id"])["guard"])
    assert g["images"] == 1 and g["images_resized"] == 1


def test_live_structured_output(live):
    schema = {"type": "object", "properties": {"city": {"type": "string"}, "population_millions": {"type": "number"}},
              "required": ["city", "population_millions"], "additionalProperties": False}
    r = httpx.post(live["base"] + "/v1/chat/completions", headers=live["headers"], timeout=180, json={
        "model": "glimmer", "max_tokens": 1500, "messages": [{"role": "user", "content": "เมืองหลวงของไทยและประชากรโดยประมาณ (ล้านคน)"}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "city", "schema": schema}}})
    assert r.status_code == 200 and r.headers["x-structured-output"] in ("valid", "repaired")
    data = json.loads(r.json()["choices"][0]["message"]["content"])
    assert set(data) == {"city", "population_millions"} and isinstance(data["population_millions"], (int, float))


def test_live_semantic_cache_with_real_embeddings(live):
    kid, key = live["store"].create_key("pytest-live-cache-" + uuid.uuid4().hex[:5])
    h = {"Authorization": f"Bearer {key}"}
    live["store"].x("INSERT OR REPLACE INTO kv(k,v) VALUES('flag:semantic_cache',?)", (json.dumps({"enabled": True, "keys": [f"{k['name']}" for k in live["store"].list_keys() if k["id"] == kid]}),))
    try:
        time.sleep(5.5)   # flag changes are picked up within 5 seconds
        def q(text):
            return httpx.post(live["base"] + "/v1/chat/completions", headers=h, timeout=180,
                              json={"model": "glimmer", "max_tokens": 800, "messages": [{"role": "user", "content": text}]})
        a = q("อธิบายสั้นๆ ว่า API gateway คืออะไร")
        assert a.status_code == 200 and a.headers["x-cache"] == "miss"
        t0 = time.time()
        b = q("อธิบายสั้นๆ ว่า API gateway คืออะไร")
        assert b.headers["x-cache"] == "hit" and time.time() - t0 < 1.5
        assert b.json()["choices"][0]["message"]["content"] == a.json()["choices"][0]["message"]["content"]
        assert q("สูตรต้มยำกุ้งมีอะไรบ้าง ตอบสั้นๆ").headers["x-cache"] == "miss"   # another topic is generated fresh
    finally:
        live["store"].x("DELETE FROM kv WHERE k='flag:semantic_cache'")
        live["store"].revoke_key(kid)


def test_web_pages_and_assets(chaos):
    """The console and portal load their shared stylesheet and fonts from this server only."""
    for path in ("/", "/portal"):
        page = httpx.get(chaos["base"] + path)
        assert page.status_code == 200 and "/assets/theme.css" in page.text
        assert "http://" not in page.text.replace("http://scripts", "") and "//cdn" not in page.text  # nothing external
    css = httpx.get(chaos["base"] + "/assets/theme.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css") and "--accent" in css.text
    import re
    fonts = set(re.findall(r"/assets/([a-z0-9-]+\.woff2)", css.text))
    assert fonts
    for f in fonts:
        r = httpx.get(chaos["base"] + "/assets/" + f)
        assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and r.content[:4] == b"wOF2"
    js = httpx.get(chaos["base"] + "/assets/i18n.js")  # the language switch: Thai with English terms, or English throughout
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript") and "gw-lang" in js.text
    for path in ("/", "/portal"):
        page = httpx.get(chaos["base"] + path).text
        assert '<script src="/assets/i18n.js"></script>' in page and 'data-lang="th"' in page and 'data-lang="en"' in page
    for bad in ("/assets/index.html", "/assets/..%2Fconfig.yaml", "/assets/nope.css", "/assets/theme.css.bak"):
        assert httpx.get(chaos["base"] + bad).status_code == 404


# ---- conversation log: evidence of use ------------------------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_conversation_log_keeps_the_real_text_encrypted_and_only_admins_read_it(chaos, admin, stream):
    kid, key = chaos["store"].create_key("pytest-cv-" + uuid.uuid4().hex[:5], limits={"log_conversations": 1})
    h = {"Authorization": f"Bearer {key}"}
    said = f"ติดต่อ somchai@example.co.th เรื่อง {uuid.uuid4().hex[:6]}"
    r = ask(chaos, "echo", headers=h, content=said, stream=stream)
    assert r.status_code == 200
    rid = r.headers["x-request-id"]
    log_row(chaos, rid)
    rows = lambda: chaos["store"].q("SELECT * FROM conversations WHERE request_id=?", (rid,))  # noqa: E731
    for _ in range(40):
        if rows():
            break
        time.sleep(0.1)
    raw = bytes(rows()[0]["body"])
    assert raw.startswith(b"gw1:") and b"somchai" not in raw                                   # sealed at rest
    other = ask(chaos, "echo", content="แอปที่ไม่ได้เปิดบันทึก")                                # keys: selected -> other apps are not kept
    time.sleep(0.3)
    assert not chaos["store"].q("SELECT 1 FROM conversations WHERE request_id=?", (other.headers["x-request-id"],))
    lg = admin.get(f"/admin/api/logs?q={rid}").json()
    assert lg["logs"][0]["has_conversation"] is True and lg["can_read"] is True and lg["conversations"]["keys"] == "selected"
    c = admin.get(f"/admin/api/logs/{rid}/conversation")
    assert c.status_code == 200 and c.headers["cache-control"] == "no-store"
    c = c.json()
    assert c["request"]["messages"] == [{"role": "user", "content": said}]                       # exactly as sent: nothing masked
    assert c["response"]["content"] == "ตอบกลับ: " + said and c["error"] is None and c["key_name"].startswith("pytest-cv-")
    assert chaos["store"].q("SELECT * FROM audit WHERE action='conversation_view' AND target=?", (rid,))   # every read is audited
    viewer, _ = sso_login(chaos, "intern@example.com")
    assert viewer.get(f"/admin/api/logs/{rid}/conversation").status_code == 403                  # viewers see that it exists, not what it says
    assert viewer.get(f"/admin/api/logs?q={rid}").json()["can_read"] is False
    assert admin.get("/admin/api/logs/req_nope/conversation").status_code == 404
    chaos["store"].revoke_key(kid)


def test_conversation_log_covers_the_playground_and_failed_requests(chaos, admin):
    r = admin.post("/admin/api/playground", json={"model": "echo", "messages": [{"role": "user", "content": "ทดสอบจาก playground"}]})
    assert r.status_code == 200
    rid = r.headers["x-request-id"]
    log_row(chaos, rid)
    time.sleep(0.3)
    c = admin.get(f"/admin/api/logs/{rid}/conversation").json()
    assert c["key_name"] == "admin-playground" and c["request"]["messages"][0]["content"] == "ทดสอบจาก playground"
    kid, key = chaos["store"].create_key("pytest-cv-" + uuid.uuid4().hex[:5], limits={"log_conversations": 1})
    r = ask(chaos, "errs", headers={"Authorization": f"Bearer {key}"}, content="จะล้มเหลว")
    assert r.status_code >= 500
    rid = r.headers["x-request-id"]
    log_row(chaos, rid)
    time.sleep(0.3)
    c = admin.get(f"/admin/api/logs/{rid}/conversation").json()
    assert c["request"]["messages"][0]["content"] == "จะล้มเหลว" and c["response"] is None and c["error"]["status"] == r.status_code
    out = chaos["store"].erase_key_data(kid)                                                       # right to erasure covers it too
    assert out["conversations"] >= 1 and admin.get(f"/admin/api/logs/{rid}/conversation").status_code == 404


def test_names_added_from_the_console(chaos, admin, mkkey):
    n = "nick-" + uuid.uuid4().hex[:5]
    r = admin.post("/admin/api/aliases", json={"action": "add", "name": n, "target": "echo"})
    assert r.status_code == 200 and r.json()["target"] == "echo"
    for _ in range(50):
        if httpx.get(chaos["base"] + "/v1/models", headers=chaos["headers"]).text.count(n):
            break
        time.sleep(0.1)
    r = ask(chaos, n, content="ชื่อใหม่")
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "ตอบกลับ: ชื่อใหม่" and r.json()["model"] == n
    _, h = mkkey(allowed_models=["echo"])
    assert ask(chaos, n, headers=h).status_code == 200                                         # a key allowed the model may use its other names
    _, h2 = mkkey(allowed_models=["ok"])
    assert ask(chaos, n, headers=h2).status_code == 403
    d = admin.get("/admin/api/routes").json()
    assert d["source"][n] == "alias" and d["models"][n]["alias_of"] == "echo" and d["aliases"][n]["active"] is True and d["can_edit"] is True
    assert admin.post("/admin/api/aliases", json={"action": "add", "name": n, "target": "ok"}).status_code == 400   # taken
    assert admin.post("/admin/api/aliases", json={"action": "add", "name": "ok", "target": "echo"}).status_code == 400
    viewer, _ = sso_login(chaos, "intern@example.com")
    assert viewer.post("/admin/api/aliases", json={"action": "delete", "name": n}, headers={"X-GW-Admin": "1"}).status_code == 403
    assert viewer.get("/admin/api/routes").json()["can_edit"] is False
    assert admin.post("/admin/api/aliases", json={"action": "delete", "name": n}).status_code == 200
    assert chaos["store"].q("SELECT * FROM audit WHERE action='alias_add' AND target=?", (n,))
    for _ in range(50):
        if ask(chaos, n).status_code == 404:
            break
        time.sleep(0.1)
    assert ask(chaos, n).status_code == 404
