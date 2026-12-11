"""Secrets: upstream API keys are read from a secret backend, never from config.yaml,
and are re-read while running so a rotated key is picked up without a restart.

Sources (per upstream, under `api_key:`):
  {source: env, name: VAR}                    environment variable (fixed for the process lifetime)
  {source: file, path: /etc/glimmer/x}        whole file, root-only
  {source: envfile, path: ..., name: VAR}     KEY=value file shared with another service
  {source: vault, path: kv/path, field: key}  HashiCorp Vault KV v2 (needs `secrets.vault` in config;
                                              AppRole login via role_id_file + secret_id_file)
"""
import hashlib
import os
import ssl
import time

import httpx


class SecretError(Exception):
    pass


class Secrets:
    def __init__(self, cfg: dict | None):
        self.cfg = cfg or {}
        self.specs, self.values, self.meta = {}, {}, {}
        self._token = None

    def register(self, name: str, spec: dict):
        self.specs[name] = spec
        self.refresh(name)

    def get(self, name: str) -> str:
        return self.values.get(name, "")

    def _vault_http(self, method: str, path: str, **kw):
        v = self.cfg.get("vault") or {}
        addr = v.get("addr") or os.environ.get("VAULT_ADDR")
        if not addr:
            raise SecretError("ยังไม่ได้ตั้งค่า vault (addr)")
        verify = ssl.create_default_context(cafile=v["ca_file"]) if v.get("ca_file") else True
        try:
            return httpx.request(method, f"{addr.rstrip('/')}/v1/{path}", timeout=5, verify=verify, trust_env=False, **kw)
        except httpx.HTTPError as e:
            raise SecretError(f"ติดต่อ vault ไม่ได้ ({type(e).__name__})") from None

    def _vault_token(self, fresh=False) -> str:
        """AppRole login (short-lived token, renewed by logging in again) or a static token file."""
        v = self.cfg.get("vault") or {}
        if v.get("role_id_file"):
            if self._token and not fresh:
                return self._token
            r = self._vault_http("POST", "auth/approle/login", json={
                "role_id": open(v["role_id_file"], encoding="utf-8").read().strip(),
                "secret_id": open(v["secret_id_file"], encoding="utf-8").read().strip()})
            if r.status_code != 200:
                raise SecretError(f"เข้าสู่ระบบ vault ไม่สำเร็จ (HTTP {r.status_code})")
            self._token = r.json()["auth"]["client_token"]
            return self._token
        if v.get("token_file"):
            return open(v["token_file"], encoding="utf-8").read().strip()
        token = os.environ.get("VAULT_TOKEN", "")
        if not token:
            raise SecretError("ยังไม่ได้ตั้งค่า vault (token)")
        return token

    def _vault(self, spec: dict) -> str:
        v = self.cfg.get("vault") or {}
        path = f"{v.get('mount', 'secret')}/data/{spec['path'].strip('/')}"
        r = self._vault_http("GET", path, headers={"X-Vault-Token": self._vault_token()})
        if r.status_code == 403 and v.get("role_id_file"):  # token expired: log in again
            r = self._vault_http("GET", path, headers={"X-Vault-Token": self._vault_token(fresh=True)})
        if r.status_code == 503:
            raise SecretError("vault ถูก seal อยู่ ต้อง unseal ก่อน")
        if r.status_code != 200:
            raise SecretError(f"vault ตอบ HTTP {r.status_code}")
        return str(r.json()["data"]["data"][spec.get("field", "value")])

    def _read(self, spec: dict) -> str:
        src = spec.get("source", "env")
        if src == "env":
            return os.environ.get(spec["name"], "")
        if src == "file":
            return open(spec["path"], encoding="utf-8").read().strip()
        if src == "envfile":
            for line in open(spec["path"], encoding="utf-8"):
                k, sep, val = line.strip().partition("=")
                if sep and k.strip() == spec["name"]:
                    return val.strip().strip("'\"")
            return ""
        if src == "vault":
            return self._vault(spec)
        raise SecretError(f"ไม่รู้จักแหล่ง secret '{src}'")

    @property
    def failing(self) -> bool:
        return any(m.get("error") for m in self.meta.values())

    def refresh(self, name: str | None = None) -> bool:
        """Re-read secrets. Returns True if any value changed. A failed read keeps the last good value."""
        changed = False
        for n in ([name] if name else list(self.specs)):
            spec, now = self.specs[n], time.time()
            m = self.meta.setdefault(n, {"source": spec.get("source", "env"), "loaded_at": None, "changed_at": None,
                                         "error": None, "fingerprint": None})
            try:
                val = self._read(spec)
                m["error"] = None if val else "ค่าว่าง"
            except Exception as e:  # noqa: BLE001 - never let a secret backend take the gateway down
                m["error"] = str(e) if isinstance(e, SecretError) else type(e).__name__
                continue
            m["loaded_at"] = now
            if val != self.values.get(n):
                if n in self.values:
                    changed = True
                m["changed_at"] = now
                self.values[n] = val
                # A short hash lets an operator confirm which key is loaded without showing it.
                m["fingerprint"] = hashlib.sha256(val.encode()).hexdigest()[:8] if val else None
        return changed
