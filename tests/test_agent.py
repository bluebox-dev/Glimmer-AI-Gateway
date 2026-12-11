"""Phase 4: tool-call validation/repair, sessions, step limits, loop detection, approvals, MCP gateway."""
import concurrent.futures
import json
import time
import uuid

import httpx
import pytest

from gateway import agent as A

WEATHER = {"type": "function", "function": {"name": "get_weather", "parameters": {
    "type": "object", "properties": {"city": {"type": "string"}, "days": {"type": "integer"},
                                     "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}},
    "required": ["city"], "additionalProperties": False}}}
TRANSFER = {"type": "function", "function": {"name": "transfer_money", "parameters": {
    "type": "object", "properties": {"to": {"type": "string"}, "amount": {"type": "number"}}, "required": ["to", "amount"]}}}


def url(c):
    return c["base"] + "/v1/chat/completions"


def state(c):
    return httpx.get(c["fake"] + "/state").json()


def fake_set(c, **kw):
    httpx.post(c["fake"] + "/set", json=kw)


def ask(c, content="hi", headers=None, stream=False, tools=(WEATHER,), messages=None, timeout=30, model="tool"):
    body = {"model": model, "messages": messages or [{"role": "user", "content": content}], "stream": stream}
    if tools:
        body["tools"] = list(tools)
    return httpx.post(url(c), headers={**c["headers"], **(headers or {})}, json=body, timeout=timeout)


def tool_args(r, stream):
    """-> (tool name, arguments string, content) from a response."""
    if not stream:
        m = r.json()["choices"][0]["message"]
        tc = (m.get("tool_calls") or [None])[0]
        return (tc["function"]["name"], tc["function"]["arguments"], m.get("content")) if tc else (None, None, m.get("content"))
    name, args, text, chunks = None, "", "", 0
    for line in r.text.splitlines():
        if line.startswith("data: {"):
            for ch in json.loads(line[6:]).get("choices", []):
                d = ch.get("delta", {})
                text += d.get("content") or ""
                for tc in d.get("tool_calls") or []:
                    chunks += 1
                    name = (tc.get("function") or {}).get("name") or name
                    args += (tc.get("function") or {}).get("arguments") or ""
    assert chunks <= 1, "tool call must arrive whole, after it was checked"
    return name, args or None, text or None


def log_row(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("request was not logged")


def sid():
    return {"X-Session-ID": "task-" + uuid.uuid4().hex[:12]}


# ---- 26: validate and repair tool calls -------------------------------------------------
@pytest.mark.parametrize("stream", [False, True])
def test_broken_tool_call_is_repaired(chaos, stream):
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": "```json\n{'city': 'Bangkok', 'days': '3', 'unit': 'Celsius', 'mood': 1,}\n```"})
    r = ask(chaos, stream=stream)
    name, args, _ = tool_args(r, stream)
    assert name == "get_weather" and json.loads(args) == {"city": "Bangkok", "days": 3, "unit": "celsius"}
    assert json.loads(log_row(chaos, r.headers["x-request-id"])["guard"])["tool_repaired"] == 1
    if not stream:
        assert r.headers["x-tool-calls-repaired"] == "1"


@pytest.mark.parametrize("stream", [False, True])
def test_valid_tool_call_is_untouched(chaos, stream):
    good = '{"city": "เชียงใหม่", "days": 2}'
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": good})
    r = ask(chaos, stream=stream)
    assert tool_args(r, stream)[:2] == ("get_weather", good)
    assert "tool_repaired" not in (log_row(chaos, r.headers["x-request-id"])["guard"] or "")


def test_unrepairable_tool_call_is_flagged(chaos):
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": '{"days": 2}'})  # required "city" missing
    r = ask(chaos)
    assert r.status_code == 200 and r.headers["x-tool-calls-invalid"] == "1"
    bad = json.loads(log_row(chaos, r.headers["x-request-id"])["guard"])["tool_invalid"][0]
    assert bad["tool"] == "get_weather" and "city" in bad["error"]
    fake_set(chaos, tool_call={"name": "format_disk", "arguments": "{}"})  # a tool the app never offered
    r = ask(chaos)
    assert "ไม่มี tool" in json.loads(log_row(chaos, r.headers["x-request-id"])["guard"])["tool_invalid"][0]["error"]


def test_repair_units():
    assert A.repair_json('{"a": 1}') == ({"a": 1}, False)
    assert A.repair_json('Sure! {"a": [1, 2,], } hope it helps')[0] == {"a": [1, 2]}
    assert A.repair_json("{'ok': True, 'n': None}")[0] == {"ok": True, "n": None}
    assert A.repair_json('{"q": "x"')[0] == {"q": "x"}
    with pytest.raises(ValueError):
        A.repair_json("not json at all")
    schema = {"type": "object", "properties": {"n": {"type": "integer"}, "ok": {"type": "boolean"}, "tags": {"type": "array", "items": {"type": "string"}},
                                                "o": {"type": "object", "properties": {"x": {"type": "number"}}}}}
    assert A.coerce({"n": "42", "ok": "TRUE", "tags": "a", "o": '{"x": "1.5"}'}, schema)[0] == {"n": 42, "ok": True, "tags": ["a"], "o": {"x": 1.5}}
    assert A.signature("f", '{"a": 1, "b": 2}') == A.signature("f", '{ "b":2, "a":1 }') != A.signature("g", '{"a": 1, "b": 2}')
    calls = [{"name": "get_weather", "arguments": '{"city": 5}'}]
    assert A.check_tool_calls(calls, A.tool_schemas({"tools": [WEATHER]})) == {"repaired": 1, "invalid": []}


# ---- 27/28: sessions and per-task limits ---------------------------------------------------
def test_session_ties_requests_together_and_enforces_step_limit(chaos):
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": '{"city": "A"}'})
    h = sid()
    for i in range(4):  # max_steps = 4; arguments differ each time so this is not a loop
        fake_set(chaos, tool_call={"name": "get_weather", "arguments": json.dumps({"city": f"city-{i}"})})
        assert ask(chaos, headers=h).status_code == 200
    before = state(chaos)["started"]
    r = ask(chaos, headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "session_limit_exceeded"
    assert r.headers["x-session-stopped"] == "max_steps" and state(chaos)["started"] == before  # no GPU time spent
    s = chaos["store"].q("SELECT * FROM agent_sessions WHERE session_id=?", (h["X-Session-ID"],))[0]
    assert (s["steps"], s["tool_calls"], s["status"], s["stop_reason"]) == (4, 4, "stopped", "max_steps:4")
    assert s["prompt_tokens"] == 12 and s["completion_tokens"] == 4
    rows = chaos["store"].q("SELECT COUNT(*) n FROM requests WHERE session_id=?", (h["X-Session-ID"],))
    assert rows[0]["n"] == 5  # every request of the task, including the refused one, is findable by session
    assert ask(chaos, headers=sid()).status_code == 200  # other sessions are unaffected
    assert ask(chaos, headers={"X-Session-ID": "bad id!"}).status_code == 400


def test_session_token_and_time_limits(chaos):
    store = chaos["store"]
    for field, value, reason in (("prompt_tokens", 100000, "max_total_tokens"), ("started_at", time.time() - 4000, "max_seconds")):
        h = sid()
        assert ask(chaos, headers=h, model="ok", tools=None).status_code == 200
        store.x(f"UPDATE agent_sessions SET {field}=? WHERE session_id=?", (value, h["X-Session-ID"]))
        r = ask(chaos, headers=h, model="ok", tools=None)
        assert r.status_code == 403 and r.headers["x-session-stopped"] == reason


def test_session_stopped_by_a_lower_limit_resumes_after_the_limit_is_raised(chaos):
    store = chaos["store"]
    assert store.session_step(1, "k", "s1", 2, 0, 0) is None
    assert store.session_step(1, "k", "s1", 2, 0, 0) is None
    assert store.session_step(1, "k", "s1", 2, 0, 0) == "max_steps:2"
    assert store.session_step(1, "k", "s1", 2, 0, 0) == "max_steps:2"  # same limit: still stopped
    assert store.session_step(1, "k", "s1", 5, 0, 0) is None  # limit raised: the task carries on
    s = store.q("SELECT status, stop_reason, steps FROM agent_sessions WHERE session_id='s1'")[0]
    assert (s["status"], s["stop_reason"], s["steps"]) == ("active", None, 3)
    store.session_stop(1, "s1", "loop")
    assert store.session_step(1, "k", "s1", 50, 0, 0) == "loop"  # a loop stop never resumes on its own


# ---- 29: loop detection ----------------------------------------------------------------------
def test_loop_detected_from_conversation_history(chaos):
    call = {"id": "c", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Bangkok"}'}}
    msgs = [{"role": "user", "content": "อากาศเป็นไง"}]
    for _ in range(3):
        msgs += [{"role": "assistant", "content": None, "tool_calls": [call]}, {"role": "tool", "tool_call_id": "c", "content": "error"}]
    before = state(chaos)["started"]
    r = ask(chaos, messages=msgs)
    assert r.status_code == 409 and r.json()["error"]["code"] == "agent_loop_detected" and state(chaos)["started"] == before
    assert ask(chaos, messages=msgs[:-2]).status_code == 200  # two repeats are still fine
    other = dict(call, function={"name": "get_weather", "arguments": '{"city": "Phuket"}'})
    msgs[3] = {"role": "assistant", "content": None, "tool_calls": [other]}
    assert ask(chaos, messages=msgs).status_code == 200  # same tool, different arguments in between: not a loop


@pytest.mark.parametrize("stream", [False, True])
def test_loop_stops_the_session_before_the_third_identical_call(chaos, stream):
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": '{"city": "Bangkok"}'})
    h = sid()
    assert tool_args(ask(chaos, headers=h, stream=stream), stream)[0] == "get_weather"
    assert tool_args(ask(chaos, headers=h, stream=stream), stream)[0] == "get_weather"
    r = ask(chaos, headers=h, stream=stream)  # the model asks for the very same call a third time
    assert "agent_loop_detected" in r.text and "get_weather" in r.text
    assert tool_args(r, True)[0] is None if stream else r.status_code == 409  # the call never reaches the app
    r = ask(chaos, headers=h, stream=stream)
    assert r.status_code == 409 and r.headers["x-session-stopped"] == "loop"  # and the session stays stopped


# ---- 30: human approval -----------------------------------------------------------------------
def pending(c):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM approvals WHERE status='pending' ORDER BY created_at DESC LIMIT 1")
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("no approval request was created")


@pytest.mark.parametrize("stream", [False, True])
def test_risky_tool_waits_for_approval(chaos, stream):
    fake_set(chaos, tool_call={"name": "transfer_money", "arguments": '{"to": "123-4-56789-0", "amount": 50000}'}, notifications=[])
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        fut = ex.submit(ask, chaos, "โอนเงิน", sid(), stream, (TRANSFER,))
        a = pending(chaos)
        time.sleep(0.6)
        assert not fut.done()  # held back until a human decides
        page = httpx.get(f"{chaos['base']}/approve/{a['id']}")
        assert page.status_code == 200 and "transfer_money" in page.text and "50000" in page.text
        done = httpx.post(f"{chaos['base']}/approve/{a['id']}", data={"decision": "approve", "reason": "ตรวจแล้ว"})
        assert "อนุมัติแล้ว" in done.text
        r = fut.result()
    name, args, _ = tool_args(r, stream)
    assert name == "transfer_money" and json.loads(args)["amount"] == 50000
    notes = [n for n in state(chaos)["notifications"] if "/approve/" in json.dumps(n["body"])]  # sent to Slack and LINE with the link
    assert {n["path"] for n in notes} == {"/slack", "/line/v2/bot/message/push"}
    assert all(f"/approve/{a['id']}" in json.dumps(n["body"]) and "transfer_money" in json.dumps(n["body"]) for n in notes)
    assert [n for n in notes if n["path"].startswith("/line")][0]["auth"] == "Bearer upstream-secret-key"
    row = chaos["store"].approval_get(a["id"])
    assert row["status"] == "approved" and row["decided_by"].startswith("link:") and row["reason"] == "ตรวจแล้ว"
    assert httpx.post(f"{chaos['base']}/approve/{a['id']}", data={"decision": "reject"}).text.count("ถูกตัดสินไปแล้ว") == 1


@pytest.mark.parametrize("decision", ["reject", "timeout"])
def test_rejected_or_unanswered_call_never_reaches_the_app(chaos, decision):
    fake_set(chaos, tool_call={"name": "transfer_money", "arguments": '{"to": "x", "amount": 1}'})
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        fut = ex.submit(ask, chaos, "โอนเงิน", None, False, (TRANSFER,))
        a = pending(chaos)
        if decision == "reject":
            assert chaos["store"].approval_decide(a["id"], "rejected", "pytest", "ยอดสูงเกิน")
        r = fut.result()
    name, _, content = tool_args(r, False)
    assert r.status_code == 200 and name is None and "transfer_money" in content
    assert r.json()["choices"][0]["finish_reason"] == "stop"
    assert ("ยอดสูงเกิน" in content) if decision == "reject" else ("หมดเวลา" in content)
    assert r.headers["x-approval"] == ("rejected" if decision == "reject" else "expired")
    assert chaos["store"].approval_get(a["id"])["status"] == ("rejected" if decision == "reject" else "expired")


def test_safe_tool_needs_no_approval(chaos):
    fake_set(chaos, tool_call={"name": "get_weather", "arguments": '{"city": "x"}'})
    t0 = time.time()
    assert ask(chaos).status_code == 200 and time.time() - t0 < 1


# ---- 31: MCP gateway ----------------------------------------------------------------------------
def rpc(c, method, params=None, server="tools", headers=None, mid=1):
    return httpx.post(f"{c['base']}/mcp/{server}", headers={**c["headers"], **(headers or {})}, timeout=30,
                      json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def last_tool_log(c, rid):
    for _ in range(40):
        rows = c["store"].q("SELECT * FROM tool_calls WHERE request_id=?", (rid,))
        if rows:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError("tool call was not logged")


def test_mcp_call_is_proxied_checked_and_logged(chaos):
    assert rpc(chaos, "initialize").json()["result"]["serverInfo"]["name"] == "fake"
    assert [t["name"] for t in rpc(chaos, "tools/list").json()["result"]["tools"]] == ["add", "delete_file", "echo"]
    r = rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 2, "b": "40"}}, headers=sid())  # "40" is coerced to 40
    assert r.json()["result"]["content"][0]["text"] == "42" and r.headers["mcp-session-id"] == "sess-1"
    seen = state(chaos)["mcp_calls"][-1]
    assert seen["arguments"] == {"a": 2, "b": 40} and seen["request_id"] == r.headers["x-request-id"]
    assert seen["auth"] == "Bearer upstream-secret-key"  # the server's credential stays at the gateway
    row = last_tool_log(chaos, r.headers["x-request-id"])
    assert (row["server"], row["tool"], row["status"], row["key_name"]) == ("tools", "add", "ok", "pytest-chaos")
    assert row["args_bytes"] > 0 and row["duration_ms"] >= 0 and not any("arg" in k and k not in ("args_hash", "args_bytes") for k in row)  # arguments are not stored
    r = rpc(chaos, "tools/call", {"name": "echo", "arguments": {"text": "fail"}})
    assert last_tool_log(chaos, r.headers["x-request-id"])["status"] == "tool_error"


def test_mcp_rejects_bad_arguments_and_unknown_tools(chaos):
    n = len(state(chaos)["mcp_calls"])
    r = rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 1}})
    assert r.json()["error"]["code"] == -32602 and "b" in r.json()["error"]["message"]
    assert rpc(chaos, "tools/call", {"name": "rm_rf", "arguments": {}}).json()["error"]["code"] == -32602
    assert len(state(chaos)["mcp_calls"]) == n  # neither reached the server
    assert last_tool_log(chaos, r.headers["x-request-id"])["status"] == "invalid"
    assert rpc(chaos, "tools/list", server="nope").status_code == 404
    assert httpx.post(chaos["base"] + "/mcp/tools", json={}).status_code == 401


def test_mcp_permissions_and_classification(chaos):
    kid, key = chaos["store"].create_key("pytest-mcp", allowed_tools=["tools.add", "echo"])
    h = {"Authorization": f"Bearer {key}"}
    assert [t["name"] for t in rpc(chaos, "tools/list", headers=h).json()["result"]["tools"]] == ["add", "echo"]
    assert rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}}, headers=h).status_code == 200
    r = rpc(chaos, "tools/call", {"name": "delete_file", "arguments": {"path": "/x"}}, headers=h)
    assert r.status_code == 403 and last_tool_log(chaos, r.headers["x-request-id"])["status"] == "denied"
    chaos["store"].revoke_key(kid)
    # confidential data may not go to an MCP server outside
    r = rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}}, server="ext-tools",
            headers={"X-Data-Classification": "confidential"})
    assert r.status_code == 403 and "ภายนอก" in r.json()["error"]["message"]
    assert rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}}, server="ext-tools").status_code == 200


def test_mcp_loop_and_sse_reply(chaos):
    h = sid()
    fake_set(chaos, mcp_sse=True)
    try:
        for _ in range(2):
            assert rpc(chaos, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}}, headers=h).json()["result"]["content"][0]["text"] == "2"
        n = len(state(chaos)["mcp_calls"])
        r = rpc(chaos, "tools/call", {"name": "add", "arguments": {"b": 1, "a": 1}}, headers=h)  # third identical call
        assert r.json()["result"]["isError"] and "วน" in r.json()["result"]["content"][0]["text"]
        assert len(state(chaos)["mcp_calls"]) == n and last_tool_log(chaos, r.headers["x-request-id"])["status"] == "loop"
    finally:
        fake_set(chaos, mcp_sse=False)


def test_mcp_risky_tool_needs_approval(chaos):
    n = len(state(chaos)["mcp_calls"])
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        fut = ex.submit(rpc, chaos, "tools/call", {"name": "delete_file", "arguments": {"path": "/data/report.xlsx"}})
        a = pending(chaos)
        assert a["source"] == "mcp:tools" and len(state(chaos)["mcp_calls"]) == n  # nothing deleted yet
        chaos["store"].approval_decide(a["id"], "rejected", "pytest", "ห้ามลบ")
        r = fut.result()
    assert r.json()["result"]["isError"] and "ห้ามลบ" in r.json()["result"]["content"][0]["text"]
    assert len(state(chaos)["mcp_calls"]) == n and last_tool_log(chaos, r.headers["x-request-id"])["status"] == "rejected"
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        fut = ex.submit(rpc, chaos, "tools/call", {"name": "delete_file", "arguments": {"path": "/tmp/old.log"}})
        chaos["store"].approval_decide(pending(chaos)["id"], "approved", "pytest")
        assert fut.result().json()["result"]["content"][0]["text"] == "deleted /tmp/old.log"


# ---- the real model ------------------------------------------------------------------------------
def test_live_tool_call_passes_validation_and_is_tracked(live):
    h = {**live["headers"], "X-Session-ID": "live-" + uuid.uuid4().hex[:10]}
    r = httpx.post(live["base"] + "/v1/chat/completions", headers=h, timeout=120, json={
        "model": "glimmer", "max_tokens": 1500, "tools": [WEATHER], "tool_choice": "auto",
        "messages": [{"role": "user", "content": "ขอพยากรณ์อากาศเชียงใหม่ 3 วันข้างหน้า ใช้ tool"}]})
    assert r.status_code == 200, r.text
    tc = r.json()["choices"][0]["message"]["tool_calls"][0]["function"]
    args = json.loads(tc["arguments"])
    assert tc["name"] == "get_weather" and isinstance(args["city"], str) and "x-tool-calls-invalid" not in r.headers
    s = live["store"].q("SELECT * FROM agent_sessions WHERE session_id=?", (h["X-Session-ID"],))[0]
    assert s["steps"] == 1 and s["tool_calls"] == 1 and s["completion_tokens"] > 0
