"""Encryption at rest for stored content (AES-256-GCM). The key comes from the secret store (Vault).

What is sealed: anything that can contain what a user or the model wrote - idempotency results,
approval details (tool arguments), batch requests and results, dataset samples, error messages.
Request metadata (time, app, model, token counts) stays readable so it can be searched and reported."""
import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"gw1:"


class Sealer:
    def __init__(self, get_key, get_old=lambda: []):
        self._get_key, self._get_old = get_key, get_old

    def _keys(self):
        out = []
        for k in [self._get_key(), *self._get_old()]:
            if k:
                try:
                    raw = base64.b64decode(k)
                    if len(raw) == 32:
                        out.append(raw)
                except Exception:  # noqa: BLE001
                    pass
        return out

    @property
    def enabled(self) -> bool:
        return bool(self._keys())

    def seal(self, data) -> bytes:
        raw = data.encode() if isinstance(data, str) else bytes(data)
        keys = self._keys()
        if not keys:
            return raw  # no key configured: stored as is
        nonce = os.urandom(12)
        return MAGIC + nonce + AESGCM(keys[0]).encrypt(nonce, raw, None)

    def unseal_bytes(self, blob) -> bytes:
        if blob is None:
            return b""
        raw = blob.encode() if isinstance(blob, str) else bytes(blob)
        if not raw.startswith(MAGIC):
            return raw  # written before encryption was switched on
        for key in self._keys():  # current key first, then retired keys
            try:
                return AESGCM(key).decrypt(raw[4:16], raw[16:], None)
            except Exception:  # noqa: BLE001
                continue
        raise ValueError("ถอดรหัสไม่ได้: ไม่มีกุญแจที่ตรงกัน")

    def unseal(self, blob) -> str:
        return self.unseal_bytes(blob).decode("utf-8", "replace")

    def seal_text(self, text):
        """For TEXT columns: base64 of the sealed bytes, or the text itself when encryption is off."""
        if text is None or not self.enabled:
            return text
        return "enc:" + base64.b64encode(self.seal(text)).decode()

    def unseal_text(self, text):
        if isinstance(text, str) and text.startswith("enc:"):
            try:
                return self.unseal(base64.b64decode(text[4:]))
            except Exception:  # noqa: BLE001
                return "(ถอดรหัสไม่ได้)"
        return text
