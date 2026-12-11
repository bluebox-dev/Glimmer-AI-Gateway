"""Batch jobs: work that does not need an answer now is queued and run in the off-peak window,
when the GPU would otherwise sit idle. API (gateway-specific, JSON):
  POST /v1/batches {"requests": [{"custom_id": "a", "body": {chat completion body}}], "window": "off_peak" | "now"}
  GET  /v1/batches/{id}            status and counts
  GET  /v1/batches/{id}/results    results per custom_id
  POST /v1/batches/{id}/cancel"""
import asyncio
import datetime
import json
import logging
import secrets
import time
import zoneinfo

log = logging.getLogger("gateway")
RETRYABLE = {429, 502, 503, 504}


def in_window(window: str, tz: str, now: float | None = None) -> bool:
    """window = "HH:MM-HH:MM" in local time; may wrap past midnight (22:00-06:00)."""
    a, b = window.split("-")
    t = datetime.datetime.fromtimestamp(now or time.time(), zoneinfo.ZoneInfo(tz)).strftime("%H:%M")
    return (a <= t < b) if a <= b else (t >= a or t < b)


class Batch:
    def __init__(self, gw):
        self.gw, self.store = gw, gw.store
        self.cfg = {"window": "22:00-06:00", "max_concurrent": 4, "poll_seconds": 5, "max_items": 1000, "max_tries": 3,
                    **(gw.cfg.get("batch") or {})}
        self.tz = gw.cfg.get("timezone", "Asia/Bangkok")
        self.running = set()

    def open_now(self) -> bool:
        return in_window(self.cfg["window"], self.tz)

    def create(self, key, body: dict):
        reqs = body.get("requests")
        if not isinstance(reqs, list) or not reqs:
            raise ValueError("ต้องมี requests เป็นรายการอย่างน้อย 1 รายการ")
        if len(reqs) > self.cfg["max_items"]:
            raise ValueError(f"batch ใหญ่เกิน {self.cfg['max_items']} รายการ")
        window = body.get("window", "off_peak")
        if window not in ("off_peak", "now"):
            raise ValueError("window ต้องเป็น off_peak หรือ now")
        endpoint = body.get("endpoint", "/v1/chat/completions")
        if endpoint not in ("/v1/chat/completions", "/v1/completions"):
            raise ValueError("endpoint ไม่รองรับ")
        seen = set()
        for i, r in enumerate(reqs):
            if not isinstance(r, dict) or not isinstance(r.get("body"), dict):
                raise ValueError(f"requests[{i}] ต้องมี body เป็น object")
            cid = str(r.get("custom_id", i))
            if cid in seen:
                raise ValueError(f"custom_id ซ้ำ: {cid}")
            seen.add(cid)
        bid = "batch_" + secrets.token_hex(12)
        now = time.time()
        with self.store.lock:
            self.store.db.execute("BEGIN")
            self.store.db.execute("INSERT INTO batches(id,key_id,key_name,created_at,window,endpoint,status,total) VALUES(?,?,?,?,?,?,'queued',?)",
                                  (bid, key["id"], key["name"], now, window, endpoint, len(reqs)))
            self.store.db.executemany(
                "INSERT INTO batch_items(batch_id,idx,custom_id,body,status) VALUES(?,?,?,?,'queued')",
                [(bid, i, str(r.get("custom_id", i)), self.gw.seal(json.dumps(r["body"], ensure_ascii=False))) for i, r in enumerate(reqs)])
            self.store.db.execute("COMMIT")
        return self.view(bid, key["id"])

    def view(self, bid, key_id=None):
        rows = self.store.q("SELECT * FROM batches WHERE id=?" + (" AND key_id=?" if key_id is not None else ""),
                            (bid, key_id) if key_id is not None else (bid,))
        if not rows:
            return None
        b = rows[0]
        return {"id": b["id"], "object": "batch", "status": b["status"], "window": b["window"], "endpoint": b["endpoint"],
                "created_at": b["created_at"], "started_at": b["started_at"], "finished_at": b["finished_at"],
                "request_counts": {"total": b["total"], "completed": b["done"], "failed": b["failed"]},
                "off_peak_window": self.cfg["window"], "timezone": self.tz}

    def results(self, bid, key_id):
        if not self.view(bid, key_id):
            return None
        out = []
        for r in self.store.q("SELECT idx,custom_id,status,status_code,result FROM batch_items WHERE batch_id=? ORDER BY idx", (bid,)):
            body = None
            if r["result"] is not None:
                try:
                    body = json.loads(self.gw.unseal(r["result"]))
                except ValueError:
                    body = None
            out.append({"custom_id": r["custom_id"], "status": r["status"], "status_code": r["status_code"], "body": body})
        return out

    def cancel(self, bid, key_id):
        if not self.view(bid, key_id):
            return None
        self.store.x("UPDATE batch_items SET status='cancelled' WHERE batch_id=? AND status='queued'", (bid,))
        self.store.x("UPDATE batches SET status='cancelled',finished_at=? WHERE id=? AND status IN ('queued','running')", (time.time(), bid))
        return self.view(bid, key_id)

    def take(self, n: int):
        """Claim up to n queued items whose batch may run now."""
        allow = "('now','off_peak')" if self.open_now() else "('now')"
        with self.store.lock:
            rows = self.store.db.execute(
                f"""SELECT i.batch_id,i.idx,i.body,i.tries,b.key_id,b.endpoint FROM batch_items i JOIN batches b ON b.id=i.batch_id
                    WHERE i.status='queued' AND b.status IN ('queued','running') AND b.window IN {allow}
                    ORDER BY b.created_at,i.idx LIMIT ?""", (n,)).fetchall()
            for r in rows:
                self.store.db.execute("UPDATE batch_items SET status='running',tries=tries+1 WHERE batch_id=? AND idx=?", (r["batch_id"], r["idx"]))
                self.store.db.execute("UPDATE batches SET status='running',started_at=COALESCE(started_at,?) WHERE id=?", (time.time(), r["batch_id"]))
            return [dict(r) for r in rows]

    async def run_item(self, it):
        gw = self.gw
        try:
            key = await asyncio.to_thread(self.store.key_by_id, it["key_id"])
            if not key:
                status, body = 401, json.dumps({"error": {"message": "API key ของ batch นี้ถูกยกเลิกแล้ว", "code": "invalid_api_key"}}).encode()
            else:
                payload = json.loads(gw.unseal(it["body"]))
                payload["stream"] = False
                payload.pop("stream_options", None)
                status, body = await gw.run_internal(key, it["endpoint"], payload, f"{it['batch_id']}.{it['idx']}")
        except Exception as e:  # noqa: BLE001
            log.exception("batch item failed")
            status, body = 500, json.dumps({"error": {"message": type(e).__name__, "code": "batch_item_error"}}).encode()
        retry = status in RETRYABLE and it["tries"] + 1 < self.cfg["max_tries"]
        st = "queued" if retry else "done" if status == 200 else "failed"
        await asyncio.to_thread(self.finish_item, it, st, status, body)

    def finish_item(self, it, st, status, body):
        s = self.store
        s.x("UPDATE batch_items SET status=?,status_code=?,result=?,finished_at=? WHERE batch_id=? AND idx=? AND status='running'",
            (st, status, self.gw.seal(body.decode("utf-8", "replace")), time.time(), it["batch_id"], it["idx"]))
        c = s.q("SELECT SUM(status='done') d, SUM(status='failed') f, SUM(status IN ('queued','running')) open FROM batch_items WHERE batch_id=?",
                (it["batch_id"],))[0]
        s.x("UPDATE batches SET done=?,failed=? WHERE id=?", (c["d"] or 0, c["f"] or 0, it["batch_id"]))
        if not c["open"]:
            s.x("UPDATE batches SET status='completed',finished_at=? WHERE id=? AND status='running'", (time.time(), it["batch_id"]))

    async def loop(self, owner: str):
        first = True
        while True:
            await asyncio.sleep(self.cfg["poll_seconds"])
            try:
                if not await asyncio.to_thread(self.store.lease, "batch", owner, max(30, self.cfg["poll_seconds"] * 6)):
                    first = True
                    continue
                if first:  # items left "running" by an instance that died go back in the queue
                    await asyncio.to_thread(self.store.x, "UPDATE batch_items SET status='queued' WHERE status='running'")
                    first = False
                self.running = {t for t in self.running if not t.done()}
                free = self.cfg["max_concurrent"] - len(self.running)
                # real-time traffic comes first: batch work steps aside while anything is waiting in a queue
                if free <= 0 or any(lim.queued for lim in self.gw.limiters.values()):
                    continue
                for it in await asyncio.to_thread(self.take, free):
                    self.running.add(asyncio.create_task(self.run_item(it)))
            except Exception:  # noqa: BLE001
                log.exception("batch loop failed")
