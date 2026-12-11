"""Time-based one-time codes (RFC 6238) for the admin sign-in: the six digits an authenticator app
(Google Authenticator, Microsoft Authenticator, Authy ...) shows, changing every 30 seconds.

State lives with each administrator in the database, so every gateway instance sees it: the secret is
stored sealed, a code is accepted once only, and eight single-use recovery codes cover a lost phone."""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import urllib.parse

STEP, DIGITS, WINDOW = 30, 6, 1  # a code is valid for its own 30 s and one step either side (clock drift)


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def code_at(secret: str, counter: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[off:off + 4])[0] & 0x7FFFFFFF) % 10 ** DIGITS:0{DIGITS}d}"


def match(secret: str, code: str, now: float | None = None):
    """The time step the code belongs to, or None."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != DIGITS:
        return None
    cur = int((now or time.time()) // STEP)
    for c in range(cur - WINDOW, cur + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, c), code):
            return c
    return None


def uri(secret: str, account: str, issuer: str) -> str:
    label = urllib.parse.quote(f"{issuer}:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={urllib.parse.quote(issuer)}&algorithm=SHA1&digits={DIGITS}&period={STEP}"


def _hash(code: str) -> str:
    return hashlib.sha256(code.replace("-", "").lower().encode()).hexdigest()


class Totp:
    """The second sign-in step of one administrator; its state is the JSON in admins.totp."""

    def __init__(self, store, sealer, user: str):
        self.store, self.sealer, self.user = store, sealer, user

    def _get(self) -> dict:
        row = self.store.q("SELECT totp FROM admins WHERE username=?", (self.user,))
        try:
            return json.loads(row[0]["totp"]) if row and row[0]["totp"] else {}
        except ValueError:
            return {}

    def _put(self, v: dict):
        self.store.x("UPDATE admins SET totp=? WHERE username=?", (json.dumps(v), self.user))

    def state(self) -> dict:
        s = self._get()
        return {"enabled": bool(s.get("enabled")), "recovery_left": len(s.get("recovery") or []), "since": s.get("since")}

    @property
    def enabled(self) -> bool:
        return bool(self._get().get("enabled"))

    def begin(self, issuer: str) -> dict:
        """Start enrolment: a secret that takes effect once a code from it is confirmed. Asking again within
        15 minutes returns the same one, so the QR on screen stays valid while the person is scanning it."""
        s = self._get()
        p = s.get("pending")
        if p and time.time() - p.get("ts", 0) < 900:
            secret = self.sealer.unseal_text(p["secret"])
        else:
            secret = new_secret()
            s["pending"] = {"secret": self.sealer.seal_text(secret), "ts": time.time()}
            self._put(s)
        return {"secret": secret, "uri": uri(secret, self.user, issuer)}

    def confirm(self, code: str):
        """Finish enrolment. -> recovery codes (shown once) or None when the code is wrong."""
        p = self._get().get("pending")
        if not p or time.time() - p.get("ts", 0) > 900:
            return None
        c = match(self.sealer.unseal_text(p["secret"]), code)
        if c is None:
            return None
        codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(8)]
        self._put({"enabled": True, "secret": p["secret"], "last": c, "recovery": [_hash(x) for x in codes], "since": time.time()})
        return codes

    def verify(self, code: str) -> bool:
        """One sign-in attempt: a current code not used before, or an unused recovery code."""
        s = self._get()
        if not s.get("enabled"):
            return False
        code = str(code or "").strip()
        c = match(self.sealer.unseal_text(s["secret"]), code)
        if c is not None:
            if c <= s.get("last", 0):
                return False  # already used: a code seen over a shoulder cannot be replayed
            s["last"] = c
            self._put(s)
            return True
        h = _hash(code)
        if len(code.replace("-", "")) == 12 and h in (s.get("recovery") or []):
            s["recovery"].remove(h)
            self._put(s)
            return True
        return False

    def reset(self):
        self.store.x("UPDATE admins SET totp=NULL WHERE username=?", (self.user,))
