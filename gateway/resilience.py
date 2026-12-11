"""Resilience building blocks: circuit breaker and bounded queue per upstream."""
import asyncio
import collections
import time


class Breaker:
    """Stops sending to an upstream that keeps failing, then lets one probe through to test it."""

    def __init__(self, name, threshold=5, open_seconds=30, on_change=None):
        self.name, self.threshold, self.open_seconds, self.on_change = name, threshold, open_seconds, on_change
        self.state, self.fails, self.opened_at, self.probing = "closed", 0, 0.0, False

    def _set(self, state, detail=""):
        if state != self.state:
            self.state = state
            if self.on_change:
                self.on_change("breaker_" + state, self.name, detail)

    def available(self) -> bool:
        """Would a request be let through right now? (does not reserve the probe)"""
        if self.state == "closed":
            return True
        if self.state == "open":
            return time.monotonic() - self.opened_at >= self.open_seconds
        return not self.probing

    def retry_after(self) -> float:
        return max(0.0, self.open_seconds - (time.monotonic() - self.opened_at)) if self.state == "open" else 0.0

    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            if time.monotonic() - self.opened_at < self.open_seconds:
                return False
            self._set("half_open", "ลองส่งคำขอทดสอบ 1 รายการ")
        if self.probing:
            return False
        self.probing = True
        return True

    def success(self):
        self.fails, self.probing = 0, False
        self._set("closed", "ปลายทางกลับมาตอบปกติ")

    def failure(self, detail=""):
        self.probing = False
        self.fails += 1
        if self.state == "half_open" or self.fails >= self.threshold:
            self.opened_at = time.monotonic()
            self._set("open", detail or f"ล้มติดกัน {self.fails} ครั้ง")

    def neutral(self):
        """The attempt ended without telling us anything about the upstream (e.g. the app left)."""
        self.probing = False


class QueueFull(Exception):
    pass


class QueueTimeout(Exception):
    pass


class ClientGone(Exception):
    pass


class Limiter:
    """At most `max_concurrent` requests in flight; up to `max_queue` more wait in FIFO order."""

    def __init__(self, max_concurrent=64, max_queue=128):
        self.max_concurrent, self.max_queue = max_concurrent, max_queue
        self.active, self.waiters = 0, collections.deque()

    @property
    def queued(self) -> int:
        return sum(1 for f in self.waiters if not f.done())

    async def acquire(self, timeout: float, is_disconnected) -> float:
        """Take a slot, waiting in the queue if needed. Returns seconds spent waiting."""
        if self.active < self.max_concurrent and not self.queued:
            self.active += 1
            return 0.0
        if self.queued >= self.max_queue:
            raise QueueFull
        fut = asyncio.get_running_loop().create_future()
        self.waiters.append(fut)
        t0 = time.monotonic()
        try:
            while True:
                left = t0 + timeout - time.monotonic()
                if left <= 0:
                    raise QueueTimeout
                done, _ = await asyncio.wait({fut}, timeout=min(0.25, left))
                if done:
                    return time.monotonic() - t0
                if await is_disconnected():
                    raise ClientGone
        except BaseException:
            if fut.done() and not fut.cancelled():
                self.release()  # a slot was handed to us at the same moment: give it back
            else:
                fut.cancel()
            raise

    def release(self):
        while self.waiters:
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_result(None)  # the slot passes straight to the next in line
                return
        self.active -= 1
