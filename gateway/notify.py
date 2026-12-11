"""Outbound notifications to people: Slack webhook, LINE Messaging API push, e-mail (SMTP).

Used by approval requests (phase 4) and alerts (phase 5). Every channel is optional; with none
configured a notification is only written to the log and shown in the admin console."""
import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

import httpx

log = logging.getLogger("gateway")


class Notifier:
    def __init__(self, cfg: dict | None, secrets):
        self.cfg = cfg or {}
        self.channels = self.cfg.get("channels") or {}
        self.secrets = secrets
        self.public_url = (self.cfg.get("public_url") or "").rstrip("/")
        for name, ch in self.channels.items():
            for field in ("webhook", "token", "password"):
                if isinstance(ch.get(field), dict):
                    secrets.register(f"notify.{name}.{field}", ch[field])
        self.http = httpx.AsyncClient(timeout=10, trust_env=False)
        self.last = {}  # channel -> {"ok", "at", "error"} for the admin console

    def _secret(self, name, field):
        v = self.channels[name].get(field)
        return self.secrets.get(f"notify.{name}.{field}") if isinstance(v, dict) else (v or "")

    async def close(self):
        await self.http.aclose()

    def names(self):
        return list(self.channels)

    async def send(self, title: str, text: str, link: str | None = None, only=None) -> dict:
        """Send to every configured channel (or those in `only`). -> {channel: error or None}"""
        import time
        body = f"{title}\n{text}" + (f"\n{link}" if link else "")
        results = {}
        for name, ch in self.channels.items():
            if only is not None and name not in only:
                continue
            kind = ch.get("type", name)
            try:
                if kind == "slack":
                    r = await self.http.post(self._secret(name, "webhook"), json={"text": f"*{title}*\n{text}" + (f"\n<{link}>" if link else "")})
                    r.raise_for_status()
                elif kind == "line":
                    r = await self.http.post(ch.get("api_base", "https://api.line.me") + "/v2/bot/message/push",
                                             headers={"Authorization": f"Bearer {self._secret(name, 'token')}"},
                                             json={"to": ch["to"], "messages": [{"type": "text", "text": body[:4900]}]})
                    r.raise_for_status()
                elif kind == "email":
                    await asyncio.to_thread(self._email, name, ch, title, body)
                else:
                    raise ValueError(f"unknown channel type {kind}")
                results[name] = None
            except Exception as e:  # noqa: BLE001 - a broken channel must never break the request path
                results[name] = f"{type(e).__name__}: {str(e)[:120]}"
                log.warning("notify %s failed: %s", name, results[name])
            self.last[name] = {"ok": results[name] is None, "at": time.time(), "error": results[name]}
        if not results:
            log.warning("NOTIFY (no channel configured) %s | %s", title, text.replace("\n", " | "))
        return results

    def _email(self, name, ch, title, body):
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = f"[Glimmer Gateway] {title}", ch["from"], ", ".join(ch["to"])
        msg.set_content(body)
        ctx = ssl.create_default_context()
        if ch.get("ssl"):
            s = smtplib.SMTP_SSL(ch["host"], ch.get("port", 465), timeout=10, context=ctx)
        else:
            s = smtplib.SMTP(ch["host"], ch.get("port", 587), timeout=10)
            if ch.get("starttls", True):
                s.starttls(context=ctx)
        with s:
            if ch.get("username"):
                s.login(ch["username"], self._secret(name, "password"))
            s.send_message(msg)
