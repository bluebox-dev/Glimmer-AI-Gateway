"""SQLite storage: API keys (hashed), request log, admin password and sessions."""
import hashlib
import json
import hmac
import secrets
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, prefix TEXT NOT NULL,
  key_hash TEXT NOT NULL UNIQUE, created_at REAL NOT NULL,
  revoked_at REAL, last_used_at REAL);
CREATE TABLE IF NOT EXISTS requests(
  n INTEGER PRIMARY KEY, id TEXT, trace_id TEXT, ts REAL,
  key_id INTEGER, key_name TEXT, client_ip TEXT, endpoint TEXT,
  model TEXT, upstream TEXT, target TEXT, stream INTEGER, status INTEGER,
  error_type TEXT, error_msg TEXT, prompt_tokens INTEGER,
  completion_tokens INTEGER, max_tokens INTEGER, ttft_ms REAL, total_ms REAL,
  finish_reason TEXT, tool_calls INTEGER, heartbeats INTEGER, cancelled INTEGER);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS requests_id ON requests(id);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS events(
  n INTEGER PRIMARY KEY, ts REAL, kind TEXT, upstream TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS cache(
  n INTEGER PRIMARY KEY, key_id INTEGER, model TEXT, ctx_hash TEXT, exact_hash TEXT, vec BLOB, response BLOB,
  created_at REAL, hits INTEGER DEFAULT 0, last_hit REAL);
CREATE INDEX IF NOT EXISTS cache_lookup ON cache(key_id, model, ctx_hash);
CREATE INDEX IF NOT EXISTS cache_exact ON cache(key_id, model, exact_hash);
CREATE TABLE IF NOT EXISTS audit(
  n INTEGER PRIMARY KEY, ts REAL, actor TEXT, ip TEXT, action TEXT, target TEXT, detail TEXT, prev_hash TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS dataset(
  n INTEGER PRIMARY KEY, ts REAL, key_id INTEGER, key_name TEXT, model TEXT, request_id TEXT, sample BLOB);
CREATE TABLE IF NOT EXISTS conversations(
  n INTEGER PRIMARY KEY, ts REAL, request_id TEXT, key_id INTEGER, key_name TEXT, model TEXT, status INTEGER, body BLOB);
CREATE INDEX IF NOT EXISTS conversations_rid ON conversations(request_id);
CREATE INDEX IF NOT EXISTS conversations_ts ON conversations(ts);
CREATE TABLE IF NOT EXISTS teams(name TEXT PRIMARY KEY, monthly_tokens INTEGER, monthly_budget REAL, note TEXT);
CREATE TABLE IF NOT EXISTS rl(key_id INTEGER NOT NULL, ts REAL NOT NULL, tokens INTEGER NOT NULL DEFAULT 0, req INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS rl_key_ts ON rl(key_id, ts);
CREATE TABLE IF NOT EXISTS batches(
  id TEXT PRIMARY KEY, key_id INTEGER, key_name TEXT, created_at REAL, window TEXT, endpoint TEXT, status TEXT,
  total INTEGER, done INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, started_at REAL, finished_at REAL);
CREATE TABLE IF NOT EXISTS batch_items(
  batch_id TEXT NOT NULL, idx INTEGER NOT NULL, custom_id TEXT, body BLOB, status TEXT, tries INTEGER DEFAULT 0,
  status_code INTEGER, result BLOB, finished_at REAL, PRIMARY KEY(batch_id, idx));
CREATE TABLE IF NOT EXISTS alerts(
  n INTEGER PRIMARY KEY, ts REAL, rule TEXT, key TEXT, severity TEXT, title TEXT, detail TEXT, state TEXT,
  last_seen REAL, resolved_at REAL, notified_at REAL);
CREATE INDEX IF NOT EXISTS alerts_state ON alerts(state);
CREATE INDEX IF NOT EXISTS requests_key_ts ON requests(key_id, ts);
CREATE TABLE IF NOT EXISTS agent_sessions(
  key_id INTEGER NOT NULL, session_id TEXT NOT NULL, key_name TEXT, started_at REAL, last_at REAL,
  steps INTEGER DEFAULT 0, prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0,
  tool_calls INTEGER DEFAULT 0, status TEXT DEFAULT 'active', stop_reason TEXT, recent_sigs TEXT,
  PRIMARY KEY(key_id, session_id));
CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, created_at REAL, expires_at REAL, key_id INTEGER, key_name TEXT, session_id TEXT,
  request_id TEXT, source TEXT, tools TEXT, detail BLOB, status TEXT, decided_at REAL, decided_by TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS tool_calls(
  n INTEGER PRIMARY KEY, ts REAL, request_id TEXT, trace_id TEXT, key_id INTEGER, key_name TEXT, session_id TEXT,
  server TEXT, tool TEXT, args_hash TEXT, args_bytes INTEGER, status TEXT, error TEXT, duration_ms REAL,
  result_bytes INTEGER);
CREATE INDEX IF NOT EXISTS tool_calls_ts ON tool_calls(ts);
CREATE TABLE IF NOT EXISTS idempotency(
  key_id INTEGER NOT NULL, idem_key TEXT NOT NULL, req_hash TEXT NOT NULL, state TEXT NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL, media_type TEXT, body BLOB,
  PRIMARY KEY(key_id, idem_key));
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, created_at REAL, expires_at REAL);
CREATE TABLE IF NOT EXISTS admins(
  username TEXT PRIMARY KEY, pw_hash TEXT, totp TEXT, created_at REAL, created_by TEXT, last_login REAL, disabled_at REAL);
"""

# Columns added after phase 1; applied with ALTER TABLE on existing databases.
MIGRATIONS = {"api_keys": {"allowed_models": "TEXT", "allowed_tools": "TEXT", "classification": "TEXT",
                           "expires_at": "REAL", "rotated_from": "INTEGER", "team": "TEXT", "rpm": "INTEGER", "tpm": "INTEGER",
                           "monthly_tokens": "INTEGER", "monthly_budget": "REAL", "collect_dataset": "INTEGER",
                           "log_conversations": "INTEGER"},
              "sessions": {"user": "TEXT", "role": "TEXT"},
              "requests": {"classification": "TEXT", "guard": "TEXT", "attempts": "INTEGER", "fallback": "INTEGER",
                           "queue_ms": "REAL", "idem": "TEXT", "session_id": "TEXT", "team": "TEXT", "cost": "REAL", "cascade": "TEXT",
                           "cache": "TEXT"}}

LOG_COLS = ("id trace_id ts key_id key_name client_ip endpoint model upstream target "
            "stream status error_type error_msg prompt_tokens completion_tokens max_tokens "
            "ttft_ms total_ms finish_reason tool_calls heartbeats cancelled classification guard "
            "attempts fallback queue_ms idem session_id team cost cascade cache").split()


LIMIT_FIELDS = ("team", "rpm", "tpm", "monthly_tokens", "monthly_budget", "collect_dataset", "log_conversations")


def _dump(v):
    return None if v is None else json.dumps(list(v), ensure_ascii=False)


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    try:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                    except sqlite3.OperationalError:  # another process added it first
                        pass

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).lastrowid

    # ---- API keys: only the SHA-256 hash is stored --------------------------
    # allowed_models / allowed_tools: NULL = everything, otherwise a JSON list of names.
    def create_key(self, name: str, allowed_models=None, allowed_tools=None, classification=None, rotated_from=None,
                   limits=None):
        key = "sk-gw-" + secrets.token_hex(24)
        prefix = key[:10] + "…" + key[-4:]
        kid = self.x("""INSERT INTO api_keys(name,prefix,key_hash,created_at,allowed_models,allowed_tools,
                        classification,rotated_from) VALUES(?,?,?,?,?,?,?,?)""",
                     (name, prefix, sha256(key), time.time(), _dump(allowed_models), _dump(allowed_tools),
                      classification, rotated_from))
        if limits:
            self.set_limits(kid, limits)
        return kid, key

    def set_limits(self, kid: int, limits: dict):
        """team, rpm, tpm, monthly_tokens, monthly_budget, collect_dataset - a missing or empty value means no limit."""
        vals = [limits.get(f) or None for f in LIMIT_FIELDS]
        self.x(f"UPDATE api_keys SET {','.join(f + '=?' for f in LIMIT_FIELDS)} WHERE id=?", (*vals, kid))

    @staticmethod
    def _perms(row: dict) -> dict:
        for f in ("allowed_models", "allowed_tools"):
            row[f] = json.loads(row[f]) if row.get(f) else None
        return row

    def find_key(self, key: str):
        rows = self.q("""SELECT id,name,revoked_at,expires_at,allowed_models,allowed_tools,classification,
                         team,rpm,tpm,monthly_tokens,monthly_budget,collect_dataset,log_conversations
                         FROM api_keys WHERE key_hash=?""", (sha256(key),))
        if not rows or rows[0]["revoked_at"] is not None:
            return None
        if rows[0]["expires_at"] is not None and rows[0]["expires_at"] < time.time():
            return None
        return self._perms(rows[0])

    def key_by_id(self, kid: int):
        rows = self.q("""SELECT id,name,revoked_at,expires_at,allowed_models,allowed_tools,classification,
                         team,rpm,tpm,monthly_tokens,monthly_budget,collect_dataset,log_conversations FROM api_keys WHERE id=?""", (kid,))
        if not rows or rows[0]["revoked_at"] is not None:
            return None
        return self._perms(rows[0])

    def list_keys(self):
        return [self._perms(r) for r in self.q(
            """SELECT k.id,k.name,k.prefix,k.created_at,k.revoked_at,k.last_used_at,k.expires_at,k.rotated_from,
               k.allowed_models,k.allowed_tools,k.classification,k.team,k.rpm,k.tpm,k.monthly_tokens,k.monthly_budget,
               k.collect_dataset,k.log_conversations,
               (SELECT COUNT(*) FROM requests r WHERE r.key_id=k.id) AS requests
               FROM api_keys k ORDER BY k.id DESC""")]

    def revoke_key(self, kid: int):
        self.x("UPDATE api_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (time.time(), kid))

    def delete_key(self, kid: int) -> str | None:
        """Remove a key that no longer works (revoked or expired). Its past requests stay in the log under its name.
        Returns "missing", "active", or None when it was removed."""
        rows = self.q("SELECT revoked_at, expires_at FROM api_keys WHERE id=?", (kid,))
        if not rows:
            return "missing"
        if rows[0]["revoked_at"] is None and not (rows[0]["expires_at"] and rows[0]["expires_at"] < time.time()):
            return "active"
        for t in ("rl", "cache", "idempotency", "agent_sessions"):
            self.x(f"DELETE FROM {t} WHERE key_id=?", (kid,))
        self.x("DELETE FROM api_keys WHERE id=?", (kid,))
        return None

    def update_key(self, kid: int, allowed_models, allowed_tools, classification):
        self.x("UPDATE api_keys SET allowed_models=?,allowed_tools=?,classification=? WHERE id=?",
               (_dump(allowed_models), _dump(allowed_tools), classification, kid))

    def rotate_key(self, kid: int, grace_seconds: float):
        """Issue a replacement with the same permissions; the old key keeps working for the grace period."""
        rows = self.q("SELECT * FROM api_keys WHERE id=? AND revoked_at IS NULL", (kid,))
        if not rows:
            return None
        old = self._perms(rows[0])
        new_id, key = self.create_key(old["name"], old["allowed_models"], old["allowed_tools"],
                                      old["classification"], rotated_from=kid, limits={f: old[f] for f in LIMIT_FIELDS})
        self.x("UPDATE api_keys SET expires_at=? WHERE id=?", (time.time() + grace_seconds, kid))
        return new_id, key

    # ---- request log ---------------------------------------------------------
    def log_request(self, rec: dict):
        self.x(f"INSERT INTO requests({','.join(LOG_COLS)}) VALUES({','.join('?' * len(LOG_COLS))})",
               tuple(rec.get(c) for c in LOG_COLS))
        if rec.get("key_id"):
            self.x("UPDATE api_keys SET last_used_at=? WHERE id=?", (rec["ts"], rec["key_id"]))

    def rl_admit(self, key_id: int, rpm, tpm, tokens: int):
        """Sliding 60-second window, shared by all gateway instances. Counts the request only if admitted."""
        now = time.time()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")  # check-and-insert must be atomic across processes
            try:
                r = self.db.execute("SELECT COALESCE(SUM(req),0) c, COALESCE(SUM(tokens),0) t, MIN(ts) first FROM rl "
                                    "WHERE key_id=? AND ts>?", (key_id, now - 60)).fetchone()
                out = {"count": r["c"], "tokens": r["t"], "denied": None, "retry_after": 0}
                if rpm and r["c"] >= rpm:
                    out["denied"] = "rpm"
                elif tpm and r["t"] + tokens > tpm and r["c"] > 0:  # one request larger than the limit still gets a turn when idle
                    out["denied"] = "tpm"
                if out["denied"]:
                    out["retry_after"] = max(0.0, (r["first"] or now) + 60 - now)
                else:
                    self.db.execute("INSERT INTO rl(key_id,ts,tokens,req) VALUES(?,?,?,1)", (key_id, now, tokens))
                    out["count"], out["tokens"] = r["c"] + 1, r["t"] + tokens
                    if int(now * 1000) % 50 == 0:
                        self.db.execute("DELETE FROM rl WHERE ts<?", (now - 300,))
                self.db.execute("COMMIT")
                return out
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def rl_add_tokens(self, key_id: int, tokens: int):
        """Completion tokens count toward the per-minute token limit once they are known."""
        self.x("INSERT INTO rl(key_id,ts,tokens,req) VALUES(?,?,?,0)", (key_id, time.time(), tokens))

    # ---- audit log: who did what in the admin console; rows are hash-chained so edits show --
    @staticmethod
    def _audit_hash(prev, ts, actor, ip, action, target, detail):
        return hashlib.sha256(json.dumps([prev, ts, actor, ip, action, target, detail], ensure_ascii=False).encode()).hexdigest()

    def audit_add(self, actor, ip, action, target=None, detail=None):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")  # the chain must not fork when two instances write at once
            try:
                r = self.db.execute("SELECT hash FROM audit ORDER BY n DESC LIMIT 1").fetchone()
                prev, ts = (r["hash"] if r else ""), time.time()
                h = self._audit_hash(prev, ts, actor, ip, action, target, detail)
                self.db.execute("INSERT INTO audit(ts,actor,ip,action,target,detail,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                                (ts, actor, ip, action, target, detail, prev, h))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def audit_verify(self):
        """-> (rows checked, n of the first row that does not match or None)"""
        prev, count = None, 0
        for r in self.q("SELECT * FROM audit ORDER BY n"):
            if prev is not None and r["prev_hash"] != prev:
                return count, r["n"]
            if self._audit_hash(r["prev_hash"], r["ts"], r["actor"], r["ip"], r["action"], r["target"], r["detail"]) != r["hash"]:
                return count, r["n"]
            prev, count = r["hash"], count + 1
        return count, None

    # ---- retention (PDPA): data is deleted when it is older than its purpose needs ---------
    RETENTION = {"requests": ("requests", "ts"), "audit": ("audit", "ts"), "events": ("events", "ts"), "alerts": ("alerts", "ts"),
                 "tool_calls": ("tool_calls", "ts"), "dataset": ("dataset", "ts"), "conversations": ("conversations", "ts"), "sessions": ("agent_sessions", "last_at"),
                 "approvals": ("approvals", "created_at"), "batches": ("batches", "created_at")}

    def purge(self, days: dict):
        """days = {"requests": 90, ...}. -> {name: rows deleted}"""
        now, out = time.time(), {}
        for name, (table, col) in self.RETENTION.items():
            d = days.get(name)
            if not d:
                continue
            cut = now - d * 86400
            if name == "batches":
                self.x("DELETE FROM batch_items WHERE batch_id IN (SELECT id FROM batches WHERE created_at<?)", (cut,))
            with self.lock:
                out[name] = self.db.execute(f"DELETE FROM {table} WHERE {col}<?", (cut,)).rowcount
        self.x("DELETE FROM idempotency WHERE expires_at<?", (now,))
        self.x("DELETE FROM rl WHERE ts<?", (now - 300,))
        return out

    def erase_key_data(self, key_id: int):
        """Right to erasure: remove everything recorded about one app key. -> {table: rows deleted}"""
        out = {}
        with self.lock:
            self.db.execute("DELETE FROM batch_items WHERE batch_id IN (SELECT id FROM batches WHERE key_id=?)", (key_id,))
            for table in ("requests", "agent_sessions", "tool_calls", "dataset", "conversations", "idempotency", "batches", "rl", "approvals"):
                out[table] = self.db.execute(f"DELETE FROM {table} WHERE key_id=?", (key_id,)).rowcount
        return out

    def lease(self, name: str, owner: str, ttl: float) -> bool:
        """Leader election between gateway instances sharing this database: True if `owner` holds the lease."""
        now = time.time()
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", ("lease:" + name,)).fetchone()
            if r is not None:
                cur_owner, _, exp = r["v"].rpartition("|")
                if cur_owner != owner and float(exp) > now:
                    return False
            self.db.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", ("lease:" + name, f"{owner}|{now + ttl}"))
            return True

    # ---- events (breaker, health, degraded mode) ------------------------------
    def add_event(self, kind: str, upstream: str | None, detail: str):
        self.x("INSERT INTO events(ts,kind,upstream,detail) VALUES(?,?,?,?)", (time.time(), kind, upstream, detail))

    # ---- idempotency: one stored result per (app key, Idempotency-Key) ---------
    def idem_begin(self, key_id: int, idem_key: str, req_hash: str, ttl: float, stale_after: float):
        """-> ("new", None) | ("replay", row) | ("in_progress", None) | ("mismatch", None)"""
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM idempotency WHERE expires_at<?", (now,))
            row = self.db.execute("SELECT * FROM idempotency WHERE key_id=? AND idem_key=?", (key_id, idem_key)).fetchone()
            if row is not None:
                if row["req_hash"] != req_hash:
                    return "mismatch", None
                if row["state"] == "done":
                    return "replay", dict(row)
                if now - row["created_at"] < stale_after:
                    return "in_progress", None
                # the process that owned it died: take it over
            self.db.execute("INSERT OR REPLACE INTO idempotency(key_id,idem_key,req_hash,state,created_at,expires_at) "
                            "VALUES(?,?,?,'running',?,?)", (key_id, idem_key, req_hash, now, now + ttl))
            return "new", None

    def idem_finish(self, key_id: int, idem_key: str, media_type: str, body: bytes):
        self.x("UPDATE idempotency SET state='done',media_type=?,body=? WHERE key_id=? AND idem_key=?",
               (media_type, body, key_id, idem_key))

    def idem_release(self, key_id: int, idem_key: str):
        self.x("DELETE FROM idempotency WHERE key_id=? AND idem_key=? AND state='running'", (key_id, idem_key))

    # ---- agent sessions: every request of one agent run is tied together -------
    @staticmethod
    def _limit_raised(stop_reason, max_steps, max_tokens, max_seconds) -> bool:
        """A session stopped by a limit that is now higher (or off) may carry on; a loop stop stays."""
        name, _, old = (stop_reason or "").partition(":")
        now = {"max_steps": max_steps, "max_total_tokens": max_tokens, "max_seconds": max_seconds}
        if name not in now or not old.isdigit():
            return False
        return not now[name] or now[name] > int(old)

    def session_step(self, key_id, key_name, sid, max_steps, max_tokens, max_seconds):
        """Count one more step for the session. -> None if allowed, else the reason it is stopped."""
        now = time.time()
        with self.lock:
            r = self.db.execute("SELECT * FROM agent_sessions WHERE key_id=? AND session_id=?", (key_id, sid)).fetchone()
            if r is None:
                self.db.execute("INSERT INTO agent_sessions(key_id,session_id,key_name,started_at,last_at,steps) "
                                "VALUES(?,?,?,?,?,1)", (key_id, sid, key_name, now, now))
                return None
            if r["status"] != "active" and not self._limit_raised(r["stop_reason"], max_steps, max_tokens, max_seconds):
                return r["stop_reason"] or "stopped"
            reason = None
            if max_steps and r["steps"] >= max_steps:
                reason = f"max_steps:{max_steps}"
            elif max_tokens and r["prompt_tokens"] + r["completion_tokens"] >= max_tokens:
                reason = f"max_total_tokens:{max_tokens}"
            elif max_seconds and now - r["started_at"] >= max_seconds:
                reason = f"max_seconds:{max_seconds}"
            if reason:
                self.db.execute("UPDATE agent_sessions SET status='stopped',stop_reason=?,last_at=? "
                                "WHERE key_id=? AND session_id=?", (reason, now, key_id, sid))
                return reason
            self.db.execute("UPDATE agent_sessions SET steps=steps+1,last_at=?,status='active',stop_reason=NULL WHERE key_id=? AND session_id=?",
                            (now, key_id, sid))
            return None

    def session_usage(self, key_id, sid, prompt, completion, tools):
        self.x("UPDATE agent_sessions SET prompt_tokens=prompt_tokens+?,completion_tokens=completion_tokens+?,"
               "tool_calls=tool_calls+?,last_at=? WHERE key_id=? AND session_id=?",
               (prompt or 0, completion or 0, tools or 0, time.time(), key_id, sid))

    def session_tools(self, key_id, sid, sigs, max_repeats):
        """Record tool-call signatures; if the same call now repeats max_repeats times in a row, stop the session.
        -> True when a loop was detected."""
        with self.lock:
            r = self.db.execute("SELECT recent_sigs FROM agent_sessions WHERE key_id=? AND session_id=?",
                                (key_id, sid)).fetchone()
            if r is None:
                return False
            recent = (json.loads(r["recent_sigs"]) if r["recent_sigs"] else []) + list(sigs)
            run = 0
            for sg in reversed(recent):
                if sg != recent[-1]:
                    break
                run += 1
            loop = bool(max_repeats) and run >= max_repeats
            self.db.execute("UPDATE agent_sessions SET recent_sigs=?" + (",status='stopped',stop_reason='loop'" if loop else "")
                            + " WHERE key_id=? AND session_id=?", (json.dumps(recent[-50:]), key_id, sid))
            return loop

    def session_stop(self, key_id, sid, reason):
        self.x("UPDATE agent_sessions SET status='stopped',stop_reason=? WHERE key_id=? AND session_id=? AND status='active'",
               (reason, key_id, sid))

    # ---- approvals ----------------------------------------------------------------
    def approval_create(self, key, sid, request_id, source, tools, detail, ttl):
        tok = secrets.token_urlsafe(24)
        now = time.time()
        self.x("INSERT INTO approvals(id,created_at,expires_at,key_id,key_name,session_id,request_id,source,tools,detail,status)"
               " VALUES(?,?,?,?,?,?,?,?,?,?,'pending')",
               (tok, now, now + ttl, key.get("id"), key.get("name"), sid, request_id, source, tools, detail))
        return tok

    def approval_get(self, tok):
        rows = self.q("SELECT * FROM approvals WHERE id=?", (tok,))
        return rows[0] if rows else None

    def approval_decide(self, tok, status, by, reason=None):
        """-> True if this call made the decision (a request can only be decided once, and not after it expired)."""
        with self.lock:
            cur = self.db.execute("UPDATE approvals SET status=?,decided_at=?,decided_by=?,reason=? "
                                  "WHERE id=? AND status='pending' AND (expires_at>? OR ?='expired' OR ?='cancelled')",
                                  (status, time.time(), by, reason, tok, time.time(), status, status))
            return cur.rowcount == 1

    def log_tool_call(self, row: dict):
        cols = "ts request_id trace_id key_id key_name session_id server tool args_hash args_bytes status error duration_ms result_bytes".split()
        self.x(f"INSERT INTO tool_calls({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(row.get(c) for c in cols))

    # ---- admin password (scrypt) and sessions -------------------------------
    @staticmethod
    def _pw_hash(password: str) -> str:
        salt = secrets.token_bytes(16)
        return salt.hex() + ":" + hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()

    def _adopt_legacy_admin(self):
        """Before there were named administrators there was one password; it becomes the account "admin"."""
        if self.q("SELECT 1 FROM admins LIMIT 1"):
            return
        old = self.q("SELECT v FROM kv WHERE k='admin_pw'")
        if old:
            self.x("INSERT OR IGNORE INTO admins(username,pw_hash,created_at,created_by) VALUES('admin',?,?,'system')", (old[0]["v"], time.time()))

    def set_admin_password(self, password: str, user: str = "admin", by: str = "cli"):
        """Create the administrator if missing, set the password, and end that person's sessions."""
        self._adopt_legacy_admin()
        if self.q("SELECT 1 FROM admins WHERE username=?", (user,)):
            self.x("UPDATE admins SET pw_hash=? WHERE username=?", (self._pw_hash(password), user))
        else:
            self.x("INSERT INTO admins(username,pw_hash,created_at,created_by) VALUES(?,?,?,?)", (user, self._pw_hash(password), time.time(), by))
        self.x("DELETE FROM sessions WHERE user=? OR (user IS NULL AND ?='admin')", (user, user))

    def check_admin(self, user: str, password: str) -> bool:
        self._adopt_legacy_admin()
        rows = self.q("SELECT pw_hash FROM admins WHERE username=? AND disabled_at IS NULL", (user,))
        salt, h = (rows[0]["pw_hash"] if rows else "00:00").split(":")  # hash a dummy too: the answer takes as long either way
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1)
        return bool(rows) and hmac.compare_digest(got.hex(), h)

    def check_admin_password(self, password: str) -> bool:
        return self.check_admin("admin", password)

    def list_admins(self):
        self._adopt_legacy_admin()
        return self.q("SELECT username,totp,created_at,created_by,last_login,disabled_at FROM admins ORDER BY created_at, username")

    def new_session(self, ttl=12 * 3600, user="admin", role="admin") -> str:
        tok = secrets.token_urlsafe(32)
        now = time.time()
        self.x("DELETE FROM sessions WHERE expires_at<?", (now,))
        self.x("INSERT INTO sessions(token_hash,created_at,expires_at,user,role) VALUES(?,?,?,?,?)", (sha256(tok), now, now + ttl, user, role))
        return tok

    def session_get(self, tok: str):
        """-> {"user", "role"} for a live console session, else None."""
        if not tok:
            return None
        rows = self.q("SELECT user,role FROM sessions WHERE token_hash=? AND expires_at>?", (sha256(tok), time.time()))
        return {"user": rows[0]["user"] or "admin", "role": rows[0]["role"] or "admin"} if rows else None

    def session_ok(self, tok: str) -> bool:
        return self.session_get(tok) is not None

    def end_session(self, tok: str):
        self.x("DELETE FROM sessions WHERE token_hash=?", (sha256(tok),))
