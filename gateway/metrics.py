"""In-process metrics in Prometheus text format: where the time of a request goes
(queue wait, time to first token, generation speed, total) plus gateway state."""
import bisect

BUCKETS = {
    "queue_seconds": [0.005, 0.05, 0.25, 1, 2.5, 5, 10, 30],
    "ttft_seconds": [0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120],
    "duration_seconds": [0.5, 1, 2.5, 5, 10, 20, 40, 80, 160, 320, 900],
    "tokens_per_second": [5, 10, 20, 30, 40, 60, 80, 120, 200],
}
HELP = {"queue_seconds": "Time a request waited for an upstream slot",
        "ttft_seconds": "Time to first token (streaming requests)",
        "duration_seconds": "Total request time",
        "tokens_per_second": "Generation speed per request"}


class Metrics:
    def __init__(self):
        self.requests, self.tokens, self.hist = {}, {}, {}

    def _observe(self, name, model, value):
        h = self.hist.setdefault((name, model), {"counts": [0] * (len(BUCKETS[name]) + 1), "sum": 0.0, "n": 0})
        h["counts"][bisect.bisect_left(BUCKETS[name], value)] += 1
        h["sum"] += value
        h["n"] += 1

    def observe(self, rec: dict):
        model, status = rec.get("model") or "-", rec.get("status") or 0
        outcome = "cancelled" if rec.get("cancelled") else "ok" if status == 200 else "client_error" if status < 500 else "error"
        k = (model, str(status), outcome)
        self.requests[k] = self.requests.get(k, 0) + 1
        for kind, f in (("prompt", "prompt_tokens"), ("completion", "completion_tokens")):
            if rec.get(f):
                self.tokens[(model, kind)] = self.tokens.get((model, kind), 0) + rec[f]
        if rec.get("queue_ms") is not None:
            self._observe("queue_seconds", model, rec["queue_ms"] / 1000)
        if status == 200:
            if rec.get("ttft_ms") is not None:
                self._observe("ttft_seconds", model, rec["ttft_ms"] / 1000)
            if rec.get("total_ms") is not None:
                self._observe("duration_seconds", model, rec["total_ms"] / 1000)
                gen = rec["total_ms"] - (rec.get("ttft_ms") or 0)
                if rec.get("completion_tokens") and gen > 200:
                    self._observe("tokens_per_second", model, rec["completion_tokens"] / gen * 1000)

    def render(self, gw, instance: str) -> str:
        def esc(v):
            return str(v).replace("\\", "\\\\").replace('"', '\\"')

        out = ["# HELP gateway_requests_total Requests handled", "# TYPE gateway_requests_total counter"]
        out += [f'gateway_requests_total{{model="{esc(m)}",status="{s}",outcome="{o}"}} {n}' for (m, s, o), n in sorted(self.requests.items())]
        out += ["# HELP gateway_tokens_total Tokens processed", "# TYPE gateway_tokens_total counter"]
        out += [f'gateway_tokens_total{{model="{esc(m)}",kind="{k}"}} {n}' for (m, k), n in sorted(self.tokens.items())]
        for name in BUCKETS:
            out += [f"# HELP gateway_{name} {HELP[name]}", f"# TYPE gateway_{name} histogram"]
            for (hn, model), h in sorted(self.hist.items()):
                if hn != name:
                    continue
                acc = 0
                for le, c in zip(BUCKETS[name] + ["+Inf"], h["counts"]):
                    acc += c
                    out.append(f'gateway_{name}_bucket{{model="{esc(model)}",le="{le}"}} {acc}')
                out += [f'gateway_{name}_sum{{model="{esc(model)}"}} {h["sum"]:.6f}', f'gateway_{name}_count{{model="{esc(model)}"}} {h["n"]}']
        out += ["# TYPE gateway_inflight_requests gauge", f"gateway_inflight_requests {gw.inflight}"]
        for metric, fn in (("gateway_upstream_active", lambda n: gw.limiters[n].active),
                           ("gateway_upstream_queued", lambda n: gw.limiters[n].queued),
                           ("gateway_upstream_available", lambda n: int(gw.available(n))),
                           ("gateway_breaker_open", lambda n: int(gw.breakers[n].state != "closed"))):
            out.append(f"# TYPE {metric} gauge")
            out += [f'{metric}{{upstream="{esc(n)}"}} {fn(n)}' for n in gw.breakers]
        out += ["# TYPE gateway_degraded_models gauge", f"gateway_degraded_models {len(gw.degraded)}",
                "# TYPE gateway_info gauge", f'gateway_info{{instance="{esc(instance)}"}} 1']
        return "\n".join(out) + "\n"
