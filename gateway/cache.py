"""Semantic cache: when an app asks (nearly) the same question again in the same context, the stored
answer is returned and the GPU does nothing.

Kept deliberately narrow, because a wrong cache hit is a wrong answer:
  - off by default; switched on per app with the `semantic_cache` feature flag
  - an entry is only ever reused by the app (key) that created it
  - the context must be identical (system prompt, earlier turns, sampling settings); only the
    last user message may differ in wording, and only above a high similarity threshold
  - never for requests with tools, images, personal data, or confidential classification"""
import asyncio
import hashlib
import json
import logging
import secrets
import time

import numpy as np

log = logging.getLogger("gateway")
PARAMS = ("temperature", "top_p", "max_tokens", "max_completion_tokens", "response_format", "stop", "seed", "frequency_penalty", "presence_penalty")


def parts(payload: dict):
    """-> (context hash, question text, exact hash) or None if the request is not cacheable."""
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs or payload.get("tools") or payload.get("functions") or payload.get("n") not in (None, 1):
        return None
    last = msgs[-1]
    if not isinstance(last, dict) or last.get("role") != "user" or not isinstance(last.get("content"), str) or not last["content"].strip():
        return None
    if any(not isinstance(m, dict) or not isinstance(m.get("content"), (str, type(None))) for m in msgs):
        return None  # images and other parts: not cached
    ctx = json.dumps([msgs[:-1], {k: payload.get(k) for k in PARAMS}], ensure_ascii=False, sort_keys=True)
    q = " ".join(last["content"].split())
    return hashlib.sha256(ctx.encode()).hexdigest()[:24], q, hashlib.sha256((ctx + "\n" + q).encode()).hexdigest()[:24]


class SemanticCache:
    def __init__(self, gw):
        self.gw, self.store = gw, gw.store
        self.cfg = {"ttl_seconds": 3600, "threshold": 0.92, "max_entries_per_key": 2000, "embedding_model": None,
                    **(gw.cfg.get("cache") or {})}
        self.index = {}  # (key_id, model, ctx) -> {"last": n, "ns": [...], "mat": ndarray, "at": [...]}

    async def embed(self, text: str):
        """Vector for a question, via the configured embeddings model. None = fall back to exact matching."""
        alias = self.cfg["embedding_model"]
        route = self.gw.models.get(alias) if alias else None
        if not route:
            return None
        try:
            c = self.gw.candidates(alias)[0]
            r = await self.gw.clients[c["upstream"]].post(
                "/v1/embeddings", json={"model": c["target"], "input": [text[:4000]]},
                headers=self.gw.upstream_headers(c["upstream"], "cache-" + secrets.token_hex(4), "00-" + secrets.token_hex(16) + "-" + secrets.token_hex(8) + "-01"),
                timeout=5)
            v = np.asarray(r.json()["data"][0]["embedding"], dtype=np.float32)
            return v / (np.linalg.norm(v) or 1.0)
        except Exception:  # noqa: BLE001 - the cache must never break a request
            return None

    def _load(self, kid, model, ctx):
        ix = self.index.setdefault((kid, model, ctx), {"last": 0, "ns": [], "at": [], "mat": None})
        rows = self.store.q("SELECT n,vec,created_at FROM cache WHERE key_id=? AND model=? AND ctx_hash=? AND n>? AND vec IS NOT NULL ORDER BY n",
                            (kid, model, ctx, ix["last"]))
        if rows:  # entries written since the last look, by this or another gateway instance
            new = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
            ix["mat"] = new if ix["mat"] is None else np.vstack([ix["mat"], new])
            ix["ns"] += [r["n"] for r in rows]
            ix["at"] += [r["created_at"] for r in rows]
            ix["last"] = rows[-1]["n"]
        return ix

    def _get(self, n):
        rows = self.store.q("SELECT response FROM cache WHERE n=? AND created_at>?", (n, time.time() - self.cfg["ttl_seconds"]))
        if not rows:
            return None  # deleted or expired since it was indexed
        self.store.x("UPDATE cache SET hits=hits+1,last_hit=? WHERE n=?", (time.time(), n))
        return json.loads(self.gw.unseal(rows[0]["response"]))

    def find(self, kid, model, p, vec):
        ctx, _, exact = p
        cut = time.time() - self.cfg["ttl_seconds"]
        rows = self.store.q("SELECT n FROM cache WHERE key_id=? AND model=? AND exact_hash=? AND created_at>? ORDER BY n DESC LIMIT 1",
                            (kid, model, exact, cut))
        if rows:
            obj = self._get(rows[0]["n"])
            if obj:
                return obj, 1.0
        if vec is None:
            return None, None
        ix = self._load(kid, model, ctx)
        if ix["mat"] is None:
            return None, None
        sims = ix["mat"] @ vec
        sims[np.asarray(ix["at"]) < cut] = -1  # expired entries never match
        i = int(np.argmax(sims))
        if sims[i] >= self.cfg["threshold"]:
            obj = self._get(ix["ns"][i])
            if obj:
                return obj, float(sims[i])
        return None, float(sims[i])

    async def lookup(self, key, model, payload):
        """-> (cached completion or None, similarity or None, state to pass to put())"""
        p = parts(payload)
        if p is None:
            return None, None, None
        vec = await self.embed(p[1])
        obj, sim = await asyncio.to_thread(self.find, key.get("id") or 0, model, p, vec)
        return obj, sim, (p, vec)

    def put(self, key_id, model, state, obj):
        p, vec = state
        now = time.time()
        self.store.x("INSERT INTO cache(key_id,model,ctx_hash,exact_hash,vec,response,created_at,hits) VALUES(?,?,?,?,?,?,?,0)",
                     (key_id, model, p[0], p[2], None if vec is None else vec.astype(np.float32).tobytes(),
                      self.gw.seal(json.dumps(obj, ensure_ascii=False)), now))
        self.store.x("DELETE FROM cache WHERE created_at<?", (now - self.cfg["ttl_seconds"],))
        self.store.x("DELETE FROM cache WHERE key_id=? AND n NOT IN (SELECT n FROM cache WHERE key_id=? ORDER BY n DESC LIMIT ?)",
                     (key_id, key_id, self.cfg["max_entries_per_key"]))

    def stats(self):
        r = self.store.q("SELECT COUNT(*) entries, COALESCE(SUM(hits),0) hits FROM cache")[0]
        return {**r, "ttl_seconds": self.cfg["ttl_seconds"], "threshold": self.cfg["threshold"],
                "embedding_model": self.cfg["embedding_model"], "semantic": bool(self.gw.models.get(self.cfg["embedding_model"] or ""))}
