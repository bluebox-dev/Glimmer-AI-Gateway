"""Load test: N streaming requests at fixed concurrency, through the gateway or direct to the upstream.
usage: loadtest.py BASE_URL API_KEY MODEL CONCURRENCY REQUESTS"""
import asyncio
import json
import statistics
import sys
import time

import httpx

base, key, model, conc, total = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
PROMPT = "อธิบายหลักการทำงานของ API gateway สำหรับโมเดลภาษาอย่างละเอียด " * 40  # ~1k tokens
OUT = 256


async def one(client, sem, res):
    async with sem:
        t0 = time.monotonic()
        ttft, tokens, ok = None, 0, False
        try:
            async with client.stream("POST", base + "/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                     json={"model": model, "stream": True, "max_tokens": OUT, "ignore_eos": True,
                                           "stream_options": {"include_usage": True},
                                           "messages": [{"role": "user", "content": PROMPT}]}) as r:
                async for line in r.aiter_lines():
                    if not line.startswith("data: {"):
                        continue
                    o = json.loads(line[6:])
                    if o.get("error"):
                        break
                    if o.get("usage"):
                        tokens, ok = o["usage"]["completion_tokens"], True
                    elif ttft is None and o["choices"] and any(o["choices"][0]["delta"].get(k) for k in
                                                               ("content", "reasoning", "reasoning_content")):
                        ttft = time.monotonic() - t0
        except httpx.HTTPError:
            pass
        res.append((ok, ttft, time.monotonic() - t0, tokens))


async def main():
    sem, res = asyncio.Semaphore(conc), []
    async with httpx.AsyncClient(timeout=600, limits=httpx.Limits(max_connections=conc + 8)) as client:
        t0 = time.monotonic()
        await asyncio.gather(*(one(client, sem, res) for _ in range(total)))
        wall = time.monotonic() - t0
    good = [r for r in res if r[0]]
    ttft = sorted(r[1] for r in good if r[1] is not None)
    e2e = sorted(r[2] for r in good)
    p = lambda v, q: v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))] if v else float("nan")  # noqa: E731
    print(json.dumps({"concurrency": conc, "requests": total, "ok": len(good), "failed": total - len(good),
                      "wall_s": round(wall, 1), "req_s": round(len(good) / wall, 2),
                      "out_tok_s": round(sum(r[3] for r in good) / wall, 1),
                      "ttft_p50_ms": round(p(ttft, .5) * 1000), "ttft_p95_ms": round(p(ttft, .95) * 1000),
                      "e2e_p50_ms": round(p(e2e, .5) * 1000), "e2e_p95_ms": round(p(e2e, .95) * 1000),
                      "e2e_mean_ms": round(statistics.mean(e2e) * 1000) if e2e else None}))


asyncio.run(main())
