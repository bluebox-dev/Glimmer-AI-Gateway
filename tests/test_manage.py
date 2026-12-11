"""Phase 7: config validation and live reload, audit log, retention and erasure, encryption at rest,
backup and restore test, dataset capture, model registry."""
import concurrent.futures
import copy
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from gateway import config as config_mod
from gateway.store import Store

ROOT = Path(__file__).resolve().parent.parent


def ask(c, model="ok", headers=None, content="hi", **kw):
    return httpx.post(c["base"] + "/v1/chat/completions", headers={**c["headers"], **(headers or {})}, timeout=30,
                      json={"model": model, "messages": [{"role": "user", "content": content}], **kw})


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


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


# ---- 42/43: config validation and reload without downtime ----------------------------------
def test_config_validation_catches_mistakes(chaos):
    assert config_mod.validate(chaos["cfg"]) == []
    assert config_mod.validate(config_mod.load(str(ROOT / "tests" / "config.test.yaml"))) == [] and config_mod.validate(config_mod.load(str(ROOT / "config.example.yaml"))) == []  # the shipped configs
    bad = copy.deepcopy(chaos["cfg"])
    bad["models"]["ok"]["upstream"] = "does-not-exist"
    bad["models"]["auto"]["cascade"] = ["ok", "ghost"]
    bad["guardrails"] = {"pii": {"local": "shred"}}
    bad["batch"]["window"] = "ตอนดึก"
    bad["timeouts"]["total"] = -1
    errs = "\n".join(config_mod.validate(bad))
    for frag in ("does-not-exist", "ghost", "guardrails.pii.local", "batch.window", "timeouts.total"):
        assert frag in errs
    r = subprocess.run([sys.executable, "-m", "gateway.cli", "check-config", chaos["config_path"]], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and "OK" in r.stdout


def test_reload_applies_new_config_without_dropping_requests(chaos, admin):
    path, original = Path(chaos["config_path"]), Path(chaos["config_path"]).read_text()
    assert ask(chaos, "brand-new").status_code == 404
    fake_set(chaos, hold=1.5)
    try:
        cfg = copy.deepcopy(chaos["cfg"])
        cfg["models"]["brand-new"] = dict(cfg["models"]["echo"])
        cfg["limits"]["max_body_bytes"] = 2048
        path.write_text(yaml.safe_dump(cfg))
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            slow = ex.submit(ask, chaos, "hold")           # in flight while the config changes
            time.sleep(0.3)
            r = admin.post("/admin/api/config/reload")
            assert r.status_code == 200 and r.json() == {**r.json(), "ok": True, "restart_needed": []}
            assert "ตอบกลับ: สวัสดี" in ask(chaos, "brand-new", content="สวัสดี").text   # new model is live immediately
            assert ask(chaos, content="x" * 3000).status_code == 413                     # and so is the new limit
            assert slow.result().status_code == 200                                      # the old request was not cut
        # a broken config is refused and nothing changes
        cfg["models"]["brand-new"]["upstream"] = "nowhere"
        path.write_text(yaml.safe_dump(cfg))
        r = admin.post("/admin/api/config/reload")
        assert r.status_code == 400 and "nowhere" in r.json()["errors"][0]
        assert ask(chaos, "brand-new").status_code == 200
        path.write_text("models: [this is not valid")
        assert admin.post("/admin/api/config/reload").status_code == 400 and ask(chaos).status_code == 200
    finally:
        path.write_text(original)
        assert admin.post("/admin/api/config/reload").json()["ok"]
    assert ask(chaos, "brand-new").status_code == 404 and ask(chaos, content="x" * 3000).status_code == 200


def test_sighup_reloads(chaos, admin):
    path, original = Path(chaos["config_path"]), Path(chaos["config_path"]).read_text()
    pid = chaos["pid"]
    try:
        cfg = copy.deepcopy(chaos["cfg"])
        cfg["models"]["via-hup"] = dict(cfg["models"]["ok"])
        path.write_text(yaml.safe_dump(cfg))
        os.kill(pid, 1)
        assert wait_for(lambda: ask(chaos, "via-hup").status_code == 200)
    finally:
        path.write_text(original)
        os.kill(pid, 1)
        assert wait_for(lambda: ask(chaos, "via-hup").status_code == 404)


# ---- 44: audit log and retention --------------------------------------------------------------
def test_admin_actions_are_audited_and_tamper_evident(chaos, admin):
    name = "audit-" + uuid.uuid4().hex[:6]
    k = admin.post("/admin/api/keys", json={"name": name, "allowed_models": ["ok"], "rpm": 5}).json()
    admin.post(f"/admin/api/keys/{k['id']}", json={"allowed_models": None, "team": "ops"})
    new = admin.post(f"/admin/api/keys/{k['id']}/rotate", json={"grace_hours": 0}).json()
    admin.post(f"/admin/api/keys/{new['id']}/revoke")
    httpx.post(chaos["base"] + "/admin/api/login", headers={"X-GW-Admin": "1"}, json={"password": "wrong"})
    d = admin.get("/admin/api/audit?limit=50").json()
    mine = [r for r in d["rows"] if name in (r["target"] or "") or r["target"] in (f"#{k['id']}", f"#{new['id']}")]
    assert {r["action"] for r in mine} == {"key_create", "key_update", "key_rotate", "key_revoke"}
    assert all(r["actor"] == "admin" and r["ip"] == "127.0.0.1" for r in mine)
    assert any(r["action"] == "login_failed" for r in d["rows"]) and k["key"] not in json.dumps(d)  # never the key itself
    assert d["tampered_at"] is None and d["verified"] >= 5
    row = chaos["store"].q("SELECT n FROM audit WHERE action='key_create' ORDER BY n DESC LIMIT 1")[0]["n"]
    chaos["store"].x("UPDATE audit SET detail='{}' WHERE n=?", (row,))   # someone edits history
    assert admin.get("/admin/api/audit").json()["tampered_at"] == row


def test_retention_purge_and_right_to_erasure(tmp_path):
    s, now = Store(str(tmp_path / "r.db")), time.time()
    for i, age in enumerate((1, 50, 100, 400)):
        s.log_request({"id": f"r{i}", "ts": now - age * 86400, "key_id": 1 + i % 2, "key_name": "a", "status": 200})
        s.x("INSERT INTO events(ts,kind) VALUES(?,?)", (now - age * 86400, "x"))
    s.audit_add("admin", "::1", "old")
    s.x("UPDATE audit SET ts=?", (now - 800 * 86400,))
    out = s.purge({"requests": 90, "events": 180, "audit": 730})
    assert out == {"requests": 2, "events": 1, "audit": 1}
    assert [r["id"] for r in s.q("SELECT id FROM requests ORDER BY ts")] == ["r1", "r0"]
    s.x("INSERT INTO agent_sessions(key_id,session_id) VALUES(1,'s')")
    s.x("INSERT INTO dataset(key_id,sample) VALUES(1,'x')")
    out = s.erase_key_data(1)   # everything about one app is gone, the other app is untouched
    assert out["requests"] == 1 and out["agent_sessions"] == 1 and out["dataset"] == 1
    assert [r["key_id"] for r in s.q("SELECT key_id FROM requests")] == [2]


def test_privacy_export_and_erase_via_admin(chaos, admin):
    kid, key = chaos["store"].create_key("pytest-privacy")
    h = {"Authorization": f"Bearer {key}"}
    ask(chaos, headers=h)
    ask(chaos, "nope", headers=h)
    wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_id=?", (kid,))[0]["c"] == 2)
    exp = admin.get(f"/admin/api/privacy/export?key_id={kid}")
    assert exp.status_code == 200 and len(exp.json()["requests"]) == 2 and exp.json()["key"]["name"] == "pytest-privacy"
    assert admin.post("/admin/api/privacy/erase", json={"key_id": kid}).json()["deleted"]["requests"] == 2
    assert chaos["store"].q("SELECT COUNT(*) c FROM requests WHERE key_id=?", (kid,))[0]["c"] == 0
    acts = [r["action"] for r in admin.get("/admin/api/audit").json()["rows"][:4]]
    assert "privacy_erase" in acts and "privacy_export" in acts   # the erasure itself stays on record
    chaos["store"].revoke_key(kid)


# ---- 45: encryption at rest ----------------------------------------------------------------------
def test_stored_content_is_encrypted(chaos, admin):
    secret = "ความลับ-" + uuid.uuid4().hex
    idem = {"Idempotency-Key": "enc-" + uuid.uuid4().hex}
    r = ask(chaos, "echo", headers=idem, content=secret)
    assert secret in r.text
    blob = wait_for(lambda: (chaos["store"].q("SELECT body FROM idempotency WHERE idem_key=? AND state='done'", (idem["Idempotency-Key"],)) or [None])[0])["body"]
    assert bytes(blob).startswith(b"gw1:") and secret.encode() not in bytes(blob)
    again = ask(chaos, "echo", headers=idem, content=secret)   # still replays, decrypted on the way out
    assert again.headers["idempotent-replayed"] == "true" and again.content == r.content
    e = ask(chaos, "does-not-exist-" + secret)
    row = wait_for(lambda: (chaos["store"].q("SELECT error_msg FROM requests WHERE id=?", (e.headers["x-request-id"],)) or [None])[0])
    assert row["error_msg"].startswith("enc:") and secret not in row["error_msg"]
    shown = next(x for x in admin.get("/admin/api/logs?limit=50").json()["logs"] if x["id"] == e.headers["x-request-id"])
    assert secret in shown["error_msg"]   # the console shows it decrypted
    raw = Path(chaos["cfg"]["database"]).read_bytes() + Path(chaos["cfg"]["database"] + "-wal").read_bytes()
    assert secret.encode() not in raw     # and it is nowhere in the database files


def test_sealer_key_rotation():
    import base64
    from gateway.crypto import Sealer
    k1, k2 = (base64.b64encode(os.urandom(32)).decode() for _ in range(2))
    old = Sealer(lambda: k1).seal("ข้อมูลเก่า")
    s = Sealer(lambda: k2, lambda: [k1])   # new key in use, old one kept for reading
    assert s.unseal(old) == "ข้อมูลเก่า" and s.unseal(s.seal("ใหม่")) == "ใหม่" and s.seal("ใหม่")[:4] == b"gw1:"
    with pytest.raises(ValueError):
        Sealer(lambda: k2).unseal(old)     # without the old key it cannot be read
    assert Sealer(lambda: "").seal("x") == b"x" and Sealer(lambda: k2).unseal(b"written before encryption") == "written before encryption"


# ---- 46: backup and restore test ---------------------------------------------------------------------
def test_backup_and_restore_test(chaos, tmp_path):
    etc = tmp_path / "etc"
    (etc / "tls").mkdir(parents=True)
    real = Path("/etc/glimmer/tls/ca.crt")
    if real.exists():
        (etc / "tls" / "ca.crt").write_bytes(real.read_bytes())
    else:  # a machine without an installed gateway (CI): a throwaway CA is enough for the restore test
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test-ca",
                        "-keyout", str(etc / "tls" / "ca.key"), "-out", str(etc / "tls" / "ca.crt")], check=True, capture_output=True)
    env = dict(os.environ, GATEWAY_CONFIG=chaos["config_path"], BACKUP_DIR=str(tmp_path / "b"), BACKUP_KEY=str(tmp_path / "k"), BACKUP_ETC=str(etc))
    r = subprocess.run([sys.executable, "-m", "gateway.backup", "run"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    st = json.loads((tmp_path / "b" / "status.json").read_text())
    f = tmp_path / "b" / st["backup"]["file"]
    assert st["restore_test"]["ok"] and st["restore_test"]["checks"] == {**st["restore_test"]["checks"], "decrypt_and_extract": True,
                                                                        "database_integrity": True, "rows_match": True, "config_valid": True}
    assert st["backup"]["rows"]["api_keys"] >= 1 and f.stat().st_mode & 0o777 == 0o600
    assert b"SQLite format" not in f.read_bytes() and b"pytest-chaos" not in f.read_bytes()   # encrypted
    data = bytearray(f.read_bytes())
    data[len(data) // 2] ^= 0xFF                                                             # a damaged backup is noticed
    f.write_bytes(bytes(data))
    r = subprocess.run([sys.executable, "-m", "gateway.backup", "verify"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 1 and not json.loads((tmp_path / "b" / "status.json").read_text())["restore_test"]["ok"]


# ---- 47: dataset capture -----------------------------------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_dataset_capture_masks_personal_data(chaos, admin, stream):
    kid, key = chaos["store"].create_key("pytest-ds-" + uuid.uuid4().hex[:5], limits={"collect_dataset": 1})
    h = {"Authorization": f"Bearer {key}"}
    r = ask(chaos, "echo", headers=h, content="ติดต่อ somchai@example.co.th โทร 081-234-5678", stream=stream)
    assert "somchai@example.co.th" in r.text   # the app still gets the real answer
    assert wait_for(lambda: chaos["store"].q("SELECT COUNT(*) c FROM dataset WHERE key_id=?", (kid,))[0]["c"] == 1)
    ask(chaos, "echo", headers={**h, "X-Data-Classification": "confidential"}, content="ลับมาก")   # confidential: never kept
    ask(chaos, "echo", content="แอปที่ไม่ได้เปิดเก็บ")                                               # other apps: never kept
    time.sleep(0.5)
    lines = [json.loads(x) for x in admin.get(f"/admin/api/dataset/export?key_id={kid}").text.splitlines()]
    assert len(lines) == 1
    s = lines[0]
    assert s["messages"][0]["content"] == "ติดต่อ [EMAIL_1] โทร [PHONE_1]" and s["completion"] == "ตอบกลับ: ติดต่อ [EMAIL_1] โทร [PHONE_1]"
    raw = bytes(chaos["store"].q("SELECT sample FROM dataset WHERE key_id=?", (kid,))[0]["sample"])
    assert raw.startswith(b"gw1:") and "somchai" not in json.dumps(lines)
    chaos["store"].revoke_key(kid)


# ---- 48: model registry ----------------------------------------------------------------------------------
def test_model_lifecycle(chaos, admin):
    r = ask(chaos, "old-model")
    assert r.status_code == 200 and r.headers["deprecation"] == "true" and "2027-01-31" in r.headers["x-model-deprecated"]
    r = ask(chaos, "gone")
    assert r.status_code == 410 and r.json()["error"]["code"] == "model_disabled" and "แทนด้วย ok" in r.json()["error"]["message"]
    ids = [m["id"] for m in httpx.get(chaos["base"] + "/v1/models", headers=chaos["headers"]).json()["data"]]
    assert "old-model" in ids and "gone" not in ids and "deprecation" not in ask(chaos).headers
    reg = {m["name"]: m for m in admin.get("/admin/api/system").json()["registry"]}
    assert reg["gone"]["status"] == "disabled" and reg["ok"]["price"] == {"input": 100, "output": 200} and reg["ok"]["context_length"] == 8192


# ---- two-step sign-in with an authenticator app -----------------------------------------------------------------
def test_totp_codes_follow_the_standard():
    from gateway import totp
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test secret "12345678901234567890"
    assert totp.code_at(secret, 59 // 30) == "287082" and totp.code_at(secret, 1111111109 // 30) == "081804"  # RFC 6238 appendix B (6 digits)
    assert totp.match(secret, "287082", now=59) == 1 and totp.match(secret, "287 082", now=59 + 30) == 1  # one step of clock drift is fine
    assert totp.match(secret, "287082", now=59 + 90) is None and totp.match(secret, "28708", now=59) is None
    assert "secret=" + secret in totp.uri(secret, "admin", "Glimmer Gateway") and totp.uri(secret, "a", "b").startswith("otpauth://totp/")


def test_administrators_and_two_step_sign_in(chaos, admin):
    """An added administrator scans a QR at the first sign-in; after that it takes user name, password and a fresh code.
    A code works once, a recovery code works once, and an administrator can be reset or switched off."""
    from gateway import totp
    hdr, base, name = {"X-GW-Admin": "1"}, chaos["base"], "alice.s"
    login = lambda pw, **kw: httpx.post(base + "/admin/api/login", headers=hdr, json={"username": name, "password": pw, **kw})  # noqa: E731
    row = lambda: next(a for a in admin.get("/admin/api/admins").json()["admins"] if a["username"] == name)  # noqa: E731
    try:
        mine = next(a for a in admin.get("/admin/api/admins").json()["admins"] if a["username"] == "admin")
        assert mine["you"] is True and mine["status"] == "exempt"  # this test gateway excuses "admin" from the second step
        assert admin.post("/admin/api/admins", json={"username": "Bad Name!"}).status_code == 400
        pw = admin.post("/admin/api/admins", json={"username": name}).json()["password"]
        assert admin.post("/admin/api/admins", json={"username": name}).status_code == 409 and row()["status"] == "pending" and row()["last_login"] is None
        assert login("wrong").status_code == 401 and "totp_setup" not in login("wrong").json()  # no QR for a wrong password
        first = login(pw)
        setup = first.json()["totp_setup"]
        assert first.status_code == 401 and setup["uri"].startswith("otpauth://totp/") and "<svg" in setup["qr_svg"] and len(setup["secret"]) == 32
        assert login(pw).json()["totp_setup"]["secret"] == setup["secret"]  # the QR on screen stays valid while it is being scanned
        assert login(pw, code="000000").status_code == 401 and row()["status"] == "pending"
        step = int(time.time() // 30)
        ok = login(pw, code=totp.code_at(setup["secret"], step))
        rec = ok.json()["recovery"]
        assert ok.status_code == 200 and len(set(rec)) == 8 and "gw_session=" in ok.headers["set-cookie"] and ok.json()["user"] == name
        me = httpx.get(base + "/admin/api/me", cookies={"gw_session": ok.cookies["gw_session"]}).json()
        assert me["user"] == name and me["role"] == "admin"
        assert row()["status"] == "ready" and row()["recovery_left"] == 8 and row()["last_login"] > time.time() - 30
        r = login(pw)
        assert r.status_code == 401 and r.json()["totp_required"] is True and "totp_setup" not in r.json()  # password alone is no longer enough
        assert login(pw, code=totp.code_at(setup["secret"], step)).status_code == 401  # the enrolment code cannot be used again
        nxt = totp.code_at(setup["secret"], step + 1)
        assert login(pw, code=nxt).status_code == 200 and login(pw, code=nxt).status_code == 401  # a code works once
        assert login(pw, code=rec[0]).status_code == 200 and login(pw, code=rec[0]).status_code == 401 and row()["recovery_left"] == 7
        assert login("wrong", code=rec[1]).status_code == 401  # a code never replaces the password
        admin.post("/admin/api/login", json={"password": "pytest-admin-pw"})  # a good sign-in clears this address's failure count
        new_pw = admin.post(f"/admin/api/admins/{name}/password").json()["password"]
        assert new_pw != pw and login(pw, code=rec[1]).status_code == 401 and login(new_pw, code=rec[1]).status_code == 200
        sess = login(new_pw, code=rec[2]).cookies["gw_session"]
        assert admin.post(f"/admin/api/admins/{name}/reset-2fa").status_code == 200 and row()["status"] == "pending"
        assert httpx.get(base + "/admin/api/me", cookies={"gw_session": sess}).status_code == 401  # signed out everywhere
        assert "totp_setup" in login(new_pw).json() and login(new_pw).json()["totp_setup"]["secret"] != setup["secret"]
        assert admin.post(f"/admin/api/admins/{name}/disable").status_code == 200 and row()["status"] == "disabled" and login(new_pw).status_code == 401
        assert admin.post("/admin/api/admins/admin/disable").status_code == 400  # not yourself, and never the last one
        assert admin.post(f"/admin/api/admins/{name}/enable").status_code == 200 and "totp_setup" in login(new_pw).json()
        acts = {a["action"] for a in chaos["store"].q("SELECT action FROM audit ORDER BY n DESC LIMIT 60")}
        assert {"admin_create", "totp_enable", "admin_password", "admin_reset_2fa", "admin_disable", "admin_enable"} <= acts
    finally:
        chaos["store"].x("DELETE FROM admins WHERE username=?", (name,))
        admin.post("/admin/api/login", json={"password": "pytest-admin-pw"})


def test_a_revoked_key_can_be_deleted_and_a_working_one_cannot(admin):
    kid = admin.post("/admin/api/keys", json={"name": "pytest-delete"}).json()["id"]
    ids = lambda: {k["id"] for k in admin.get("/admin/api/keys").json()["keys"]}
    assert admin.post(f"/admin/api/keys/{kid}/delete").status_code == 409 and kid in ids()  # still in use: revoke first
    admin.post(f"/admin/api/keys/{kid}/revoke")
    assert admin.post(f"/admin/api/keys/{kid}/delete").status_code == 200 and kid not in ids()
    assert admin.post(f"/admin/api/keys/{kid}/delete").status_code == 404
    assert any(r["action"] == "key_delete" and "pytest-delete" in (r["target"] or "") for r in admin.get("/admin/api/audit?limit=10").json()["rows"])
