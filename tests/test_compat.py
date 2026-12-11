"""OpenAI compatibility through the real gateway and model."""
import httpx
from openai import OpenAI

MSG = [{"role": "user", "content": "ตอบสั้นๆ ว่า พร้อม"}]


def sdk(live):
    return OpenAI(base_url=live["base"] + "/v1", api_key=live["key"], timeout=120)


def post(live, body, **kw):
    return httpx.post(live["base"] + "/v1/chat/completions", json=body, headers=kw.pop("headers", live["headers"]),
                      timeout=120, **kw)


def test_models_lists_aliases_only(live):
    ids = [m.id for m in sdk(live).models.list().data]
    assert "glimmer" in ids and not any("Example-Chat" in i for i in ids)


def test_chat_non_stream(live):
    r = sdk(live).chat.completions.create(model="glimmer", messages=MSG, max_tokens=400)
    assert r.choices[0].message.content.strip()
    assert r.model == "glimmer"  # real model name is hidden
    assert r.usage.completion_tokens > 0


def test_chat_stream(live):
    chunks = list(sdk(live).chat.completions.create(model="glimmer", messages=MSG, max_tokens=400, stream=True))
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text.strip()
    assert all(c.model == "glimmer" for c in chunks)
    assert all(c.choices for c in chunks), "usage-only chunk leaked although the app did not ask for it"
    assert chunks[-1].choices[0].finish_reason == "stop"


def test_stream_usage_when_requested(live):
    chunks = list(sdk(live).chat.completions.create(model="glimmer", messages=MSG, max_tokens=400, stream=True,
                                                    stream_options={"include_usage": True}))
    assert chunks[-1].usage and chunks[-1].usage.completion_tokens > 0


def test_legacy_completions(live):
    r = sdk(live).completions.create(model="glimmer", prompt="กรุงเทพมหานครเป็นเมืองหลวงของประเทศ", max_tokens=8)
    assert r.choices[0].text and r.model == "glimmer"


def test_auth_required(live):
    for h in ({}, {"Authorization": "Bearer sk-gw-wrong"}, {"Authorization": "Basic abc"}):
        r = post(live, {"model": "glimmer", "messages": MSG}, headers=h)
        assert r.status_code == 401 and r.json()["error"]["code"] in ("missing_api_key", "invalid_api_key")
    assert httpx.get(live["base"] + "/v1/models").status_code == 401


def test_upstream_key_does_not_work_on_gateway(live):
    import os
    up = os.environ.get("VLLM_API_KEY")
    if up:
        assert post(live, {"model": "glimmer", "messages": MSG}, headers={"Authorization": f"Bearer {up}"}).status_code == 401


def test_unknown_model(live):
    for name in ("gpt-4o", "Example-Chat-30B"):  # the real name is not addressable either
        r = post(live, {"model": name, "messages": MSG})
        assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"


def test_max_tokens_ceiling(live):
    r = post(live, {"model": "glimmer", "messages": MSG, "max_tokens": 999999})
    assert r.status_code == 400 and r.json()["error"]["code"] == "max_tokens_exceeded"
    r = post(live, {"model": "glimmer", "messages": MSG, "max_completion_tokens": -1})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_max_tokens"


def test_body_too_large(live):
    r = post(live, {"model": "glimmer", "messages": [{"role": "user", "content": "x" * (5 * 1024 * 1024)}]})
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


def test_context_length_checked_before_sending(live):
    r = post(live, {"model": "glimmer", "messages": [{"role": "user", "content": "hello world " * 150000}],
                    "max_tokens": 100})
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_length_exceeded"


def test_invalid_json(live):
    r = httpx.post(live["base"] + "/v1/chat/completions", content=b"{not json", headers=live["headers"])
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_json"


def test_request_id_roundtrip_and_logged(live):
    rid = "pytest-trace-0001"
    r = post(live, {"model": "glimmer", "messages": MSG, "max_tokens": 300}, headers={**live["headers"], "X-Request-ID": rid})
    assert r.headers["x-request-id"] == rid
    assert rid in r.json()["id"]  # upstream used the same ID
    row = live["store"].q("SELECT * FROM requests WHERE id=? ORDER BY n DESC LIMIT 1", (rid,))[0]
    assert row["status"] == 200 and row["key_name"] == "pytest-live" and row["completion_tokens"] > 0
    assert row["target"] == "Example-Chat-30B" and row["trace_id"] in r.headers["traceparent"]


def test_generated_request_id_and_error_logged(live):
    r = post(live, {"model": "nope", "messages": MSG})
    rid = r.headers["x-request-id"]
    assert rid.startswith("req_")
    row = live["store"].q("SELECT * FROM requests WHERE id=?", (rid,))[0]
    assert row["status"] == 404 and row["error_type"] == "model_not_found"


def test_stream_logged_with_ttft(live):
    with httpx.stream("POST", live["base"] + "/v1/chat/completions", headers=live["headers"], timeout=120,
                      json={"model": "glimmer", "messages": MSG, "max_tokens": 300, "stream": True}) as r:
        rid = r.headers["x-request-id"]
        body = r.read().decode()
    assert body.rstrip().endswith("data: [DONE]")
    row = live["store"].q("SELECT * FROM requests WHERE id=?", (rid,))[0]
    assert row["stream"] == 1 and row["ttft_ms"] > 0 and row["total_ms"] >= row["ttft_ms"] and row["completion_tokens"] > 0
