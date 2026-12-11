"""Single sign-on for people using the admin console: OpenID Connect, authorization-code flow with PKCE.

sso:
  issuer: https://login.example.com/realms/corp      # must serve /.well-known/openid-configuration
  client_id: glimmer-gateway
  client_secret: {source: vault, path: gateway/sso, field: client_secret}
  redirect_url: https://gateway.example.com:8443/admin/sso/callback
  admins: [alice@example.com]            # full access
  viewers: ["*@example.com"]             # read-only (patterns allowed)
  ca_file: /etc/glimmer/tls/ca.crt       # only if the IdP uses a private CA
The local admin password stays as a break-glass login unless `disable_password: true`."""
import base64
import fnmatch
import hashlib
import json
import secrets
import time
import urllib.parse

import httpx
import jwt


class SsoError(Exception):
    pass


class Sso:
    def __init__(self, gw):
        self.gw, self.cfg = gw, gw.cfg.get("sso") or {}
        self.enabled = bool(self.cfg.get("issuer") and self.cfg.get("client_id"))
        self._meta, self._jwks, self._at = None, None, 0
        if self.enabled and isinstance(self.cfg.get("client_secret"), dict):
            gw.secrets.register("sso.client_secret", self.cfg["client_secret"])

    def _http(self):
        return httpx.Client(timeout=10, trust_env=False, verify=self.gw.tls_context(self.cfg.get("ca_file")))

    def meta(self):
        if not self._meta or time.time() - self._at > 3600:
            with self._http() as c:
                m = c.get(self.cfg["issuer"].rstrip("/") + "/.well-known/openid-configuration").json()
                self._jwks = c.get(m["jwks_uri"]).json()
            if m.get("issuer", "").rstrip("/") != self.cfg["issuer"].rstrip("/"):
                raise SsoError("issuer ของผู้ให้บริการไม่ตรงกับที่ตั้งค่า")
            self._meta, self._at = m, time.time()
        return self._meta

    def role_of(self, email: str):
        e = (email or "").lower()
        for role, field in (("admin", "admins"), ("viewer", "viewers")):
            if any(fnmatch.fnmatchcase(e, str(p).lower()) for p in self.cfg.get(field) or []):
                return role
        return None

    def begin(self) -> str:
        """-> URL to send the browser to. The state, nonce and PKCE verifier wait in the database for the callback."""
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        self.gw.store.x("DELETE FROM kv WHERE k LIKE 'sso:%' AND CAST(json_extract(v,'$.exp') AS REAL)<?", (time.time(),))
        self.gw.store.x("INSERT INTO kv(k,v) VALUES(?,?)", ("sso:" + state, json.dumps({"nonce": nonce, "verifier": verifier, "exp": time.time() + 600})))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = {"response_type": "code", "client_id": self.cfg["client_id"], "redirect_uri": self.cfg["redirect_url"],
             "scope": self.cfg.get("scope", "openid email profile"), "state": state, "nonce": nonce,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        return self.meta()["authorization_endpoint"] + "?" + urllib.parse.urlencode(q)

    def finish(self, code: str, state: str):
        """Exchange the code, verify the ID token. -> (email, role). Raises SsoError."""
        rows = self.gw.store.q("SELECT v FROM kv WHERE k=?", ("sso:" + (state or ""),))
        self.gw.store.x("DELETE FROM kv WHERE k=?", ("sso:" + (state or ""),))  # one use only
        if not rows:
            raise SsoError("state ไม่ถูกต้องหรือหมดอายุ")
        st = json.loads(rows[0]["v"])
        if st["exp"] < time.time():
            raise SsoError("หมดเวลาเข้าสู่ระบบ ลองใหม่อีกครั้ง")
        m = self.meta()
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.cfg["redirect_url"],
                "client_id": self.cfg["client_id"], "code_verifier": st["verifier"]}
        if "sso.client_secret" in self.gw.secrets.specs:
            data["client_secret"] = self.gw.secrets.get("sso.client_secret")
        elif self.cfg.get("client_secret"):
            data["client_secret"] = self.cfg["client_secret"]
        with self._http() as c:
            r = c.post(m["token_endpoint"], data=data)
        if r.status_code != 200 or "id_token" not in r.json():
            raise SsoError(f"ผู้ให้บริการปฏิเสธ (HTTP {r.status_code})")
        tok = r.json()["id_token"]
        try:
            kid = jwt.get_unverified_header(tok).get("kid")
            jwk = next(k for k in self._jwks["keys"] if kid is None or k.get("kid") == kid)
            claims = jwt.decode(tok, jwt.PyJWK(jwk).key, algorithms=["RS256", "ES256"], audience=self.cfg["client_id"],
                                issuer=m["issuer"], options={"require": ["exp", "iat", "aud", "iss"]})
        except Exception as e:  # noqa: BLE001
            raise SsoError(f"ID token ไม่ผ่านการตรวจสอบ ({type(e).__name__})") from None
        if claims.get("nonce") != st["nonce"]:
            raise SsoError("nonce ไม่ตรง")
        email = claims.get("email") or claims.get("preferred_username") or claims.get("sub")
        if claims.get("email_verified") is False:
            raise SsoError("อีเมลยังไม่ได้ยืนยันกับผู้ให้บริการ")
        role = self.role_of(email)
        if not role:
            raise SsoError(f"{email} ไม่มีสิทธิ์เข้าใช้ console นี้")
        return email, role
