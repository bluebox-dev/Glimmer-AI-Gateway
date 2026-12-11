"""The Anthropic Messages API door (/v1/messages): what Claude Code, Claude Desktop and the Anthropic SDKs speak."""
import json
import time
import uuid

import httpx

from gateway import anthropic as A


def post(c, body, headers=None, path="/v1/messages"):
    h = {"x-api-key": c["key"], "anthropic-version": "2023-06-01"} if headers is None else headers
    return httpx.post(c["base"] + path, headers=h, json=body, timeout=30)


def events(text):
    out = []
    for block in text.strip().split("\n\n"):
        lines = block.split("\n")
        assert lines[0].startswith("event: ") and lines[1].startswith("data: "), block
        d = json.loads(lines[1][6:])
        assert d["type"] == lines[0][7:]
        out.append(d)
    return out


def fake_state(c):
    return httpx.get(c["fake"] + "/state").json()


# ---- translation, without a server ---------------------------------------------------
def test_request_translation_covers_what_claude_code_sends():
    p = A.to_chat({
        "model": "claude-x", "max_tokens": 64000, "stream": True, "stop_sequences": ["END"], "temperature": 0.2,
        "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=1"},
                   {"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}],
        "tools": [{"name": "Read", "description": "read a file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
                  {"type": "web_search_20250305", "name": "web_search"}],
        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "ดูไฟล์นี้"},
                                         {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": ""},
                                              {"type": "text", "text": "ได้ครับ"},
                                              {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "a.txt"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "เนื้อหา"}]},
                                         {"type": "tool_result", "tool_use_id": "toolu_2", "content": "พัง", "is_error": True},
                                         {"type": "text", "text": "ต่อเลย"}]}]}, "glimmer", cap=16384)
    assert p["model"] == "glimmer" and p["max_tokens"] == 16384 and p["stop"] == ["END"] and p["temperature"] == 0.2
    assert p["stream"] is True and p["stream_options"] == {"include_usage": True}
    assert p["tool_choice"] == "required" and p["parallel_tool_calls"] is False
    assert [t["function"]["name"] for t in p["tools"]] == ["Read"]                       # server tools cannot run here
    assert p["tools"][0]["function"]["parameters"]["properties"] == {"path": {"type": "string"}}
    m = p["messages"]
    assert m[0] == {"role": "system", "content": "You are helpful."}
    assert m[1]["content"][0] == {"type": "text", "text": "ดูไฟล์นี้"}
    assert m[1]["content"][1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    assert m[2]["content"] == "ได้ครับ" and m[2]["tool_calls"][0]["id"] == "toolu_1"
    assert json.loads(m[2]["tool_calls"][0]["function"]["arguments"]) == {"path": "a.txt"}
    assert m[3] == {"role": "tool", "tool_call_id": "toolu_1", "content": "เนื้อหา"}
    assert m[4] == {"role": "tool", "tool_call_id": "toolu_2", "content": "[tool error] พัง"}
    assert m[5] == {"role": "user", "content": "ต่อเลย"} and len(m) == 6
    for bad in ({"messages": []}, {"messages": [{"role": "tool", "content": "x"}]},
                {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
                {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "base64", "data": "x"}}]}]}):
        try:
            A.to_chat(bad, "m")
            raise AssertionError(bad)
        except A.Bad:
            pass


def test_answer_translation_and_thinking_only_when_asked():
    obj = {"choices": [{"finish_reason": "tool_calls", "message": {
        "content": "ขอดูก่อน", "reasoning": "คิด...", "tool_calls": [
            {"id": "call_9", "function": {"name": "Read", "arguments": "{\"path\": \"a\"}"}}]}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
    m = A.from_chat(obj, "claude-x", think=False)
    assert [b["type"] for b in m["content"]] == ["text", "tool_use"]                     # content[0].text keeps working
    assert m["content"][1] == {"type": "tool_use", "id": "call_9", "name": "Read", "input": {"path": "a"}}
    assert m["stop_reason"] == "tool_use" and m["model"] == "claude-x" and m["type"] == "message" and m["role"] == "assistant"
    assert m["usage"]["input_tokens"] == 11 and m["usage"]["output_tokens"] == 7
    assert A.from_chat(obj, "x", think=True)["content"][0] == {"type": "thinking", "thinking": "คิด...", "signature": ""}
    cut = A.from_chat({"choices": [{"finish_reason": "length", "message": {"content": "ครึ่ง"}}]}, "x", False)
    assert cut["stop_reason"] == "max_tokens"
    seq = A.from_chat({"choices": [{"finish_reason": "stop", "stop_reason": "END", "message": {"content": "a"}}]}, "x", False)
    assert (seq["stop_reason"], seq["stop_sequence"]) == ("stop_sequence", "END")


def test_stream_translation_block_by_block():
    def ch(delta, fin=None):
        return ("data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}) + "\n\n").encode()
    tr = A.StreamTranslator("claude-x", think=True)
    raw = tr.start()
    stream = ch({"role": "assistant"}) + ch({"reasoning": "คิด"}) + ch({"reasoning": "ต่อ"}) + b": ping\n\n" + ch({"content": "สวัส"}) \
        + ch({"content": "ดี"}) + ch({"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "Read", "arguments": "{\"a\":"}}]}) \
        + ch({"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}) \
        + ch({"tool_calls": [{"index": 1, "id": "call_2", "function": {"name": "Bash", "arguments": "{}"}}]}) + ch({}, "tool_calls") \
        + b'data: {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 9}}\n\n' + b"data: [DONE]\n\n"
    for i in range(0, len(stream), 7):                                                   # arrives in arbitrary pieces
        raw += tr.feed(stream[i:i + 7])
    ev = events(raw.decode())
    assert [e["type"] for e in ev] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_delta", "ping", "content_block_stop",
        "content_block_start", "content_block_delta", "content_block_delta", "content_block_stop",
        "content_block_start", "content_block_delta", "content_block_delta", "content_block_stop",
        "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"]
    starts = [e for e in ev if e["type"] == "content_block_start"]
    assert [(e["index"], e["content_block"]["type"]) for e in starts] == [(0, "thinking"), (1, "text"), (2, "tool_use"), (3, "tool_use")]
    assert "".join(e["delta"].get("partial_json", "") for e in ev if e["type"] == "content_block_delta" and e["index"] == 2) == '{"a":1}'
    md = ev[-2]
    assert md["delta"] == {"stop_reason": "tool_use", "stop_sequence": None} and md["usage"]["output_tokens"] == 9 and md["usage"]["input_tokens"] == 5
    quiet = A.StreamTranslator("x", think=False)
    out = events((quiet.start() + quiet.feed(ch({"reasoning": "คิด"}) + ch({"content": "a"}, "stop") + b"data: [DONE]\n\n")).decode())
    assert [e["content_block"]["type"] for e in out if e["type"] == "content_block_start"] == ["text"]
    lost = A.StreamTranslator("x", think=False)                                          # the whole answer came as thinking
    out = events((lost.start() + lost.feed(ch({"reasoning": "คำตอบ"}) + ch({"reasoning": "คือ 2"}) + ch({}, "stop") + b"data: [DONE]\n\n")).decode())
    assert "".join(e["delta"]["text"] for e in out if e["type"] == "content_block_delta") == "คำตอบคือ 2"
    assert A.from_chat({"choices": [{"finish_reason": "stop", "message": {"content": None, "reasoning": "คือ 2"}}]}, "x", False)["content"] == [
        {"type": "text", "text": "คือ 2"}]
    broke = A.StreamTranslator("x", think=False)
    out = events((broke.start() + broke.feed(ch({"content": "a"}) + b'data: {"error": {"message": "boom", "code": "upstream_error"}}\n\n'
                                             + b"data: [DONE]\n\n")).decode())
    assert out[-1]["type"] == "error" and out[-1]["error"]["type"] == "api_error" and out[-2]["type"] == "content_block_stop"


def test_system_messages_between_turns_are_accepted():
    p = A.to_chat({"system": "หลัก", "messages": [
        {"role": "system", "content": [{"type": "text", "text": "ก่อนเริ่ม"}]},
        {"role": "user", "content": "สวัสดี"},
        {"role": "assistant", "content": "ครับ"},
        {"role": "user", "content": [{"type": "text", "text": "ต่อ"}]},
        {"role": "system", "content": "เตือน: วันนี้วันพุธ"},
        {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}]}]}, "m")["messages"]
    assert p[0] == {"role": "system", "content": "หลัก\n\nก่อนเริ่ม"}
    assert [x["role"] for x in p] == ["system", "user", "assistant", "user"]                # turns still alternate
    last = p[3]["content"]
    assert last[0] == {"type": "text", "text": "ต่อ\n\n<system>\nเตือน: วันนี้วันพุธ\n</system>"} and last[1]["type"] == "image_url"
    only = A.to_chat({"messages": [{"role": "user", "content": "a"}, {"role": "system", "content": "b"}]}, "m")["messages"]
    assert only == [{"role": "user", "content": "a\n\n<system>\nb\n</system>"}]


# ---- through the gateway ---------------------------------------------------------------
def test_messages_endpoint_answers_in_the_anthropic_shape(chaos):
    said = "สวัสดี " + uuid.uuid4().hex[:6]
    r = post(chaos, {"model": "claude-sonnet-5-5", "max_tokens": 64000, "system": "be brief",
                     "messages": [{"role": "user", "content": [{"type": "text", "text": said}]}]})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["type"] == "message" and m["role"] == "assistant" and m["id"].startswith("msg_")
    assert m["model"] == "claude-sonnet-5-5"                                             # the name the app asked for
    assert m["content"] == [{"type": "text", "text": "ตอบกลับ: " + said}] and m["stop_reason"] == "end_turn"
    assert m["usage"]["input_tokens"] == 3 and m["usage"]["output_tokens"] == 1
    rid = r.headers["request-id"]
    assert rid == r.headers["x-request-id"]
    sent = fake_state(chaos)["last_body"]
    assert sent["max_tokens"] == 1024                                                    # Claude-sized request, model-sized answer
    assert sent["messages"] == [{"role": "system", "content": "be brief"}, {"role": "user", "content": said}]
    for _ in range(40):
        rows = chaos["store"].q("SELECT * FROM requests WHERE id=?", (rid,))
        if rows:
            break
        time.sleep(0.1)
    assert rows[0]["endpoint"] == "/v1/messages" and rows[0]["model"] == "echo" and rows[0]["status"] == 200
    # the gateway's own model names work as they are, and a Bearer key is as good as x-api-key
    r = post(chaos, {"model": "ok", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}, headers=chaos["headers"])
    assert r.status_code == 200 and r.json()["content"][0]["text"] == "ok" and r.json()["model"] == "ok"


def test_messages_endpoint_streams_anthropic_events(chaos):
    with httpx.stream("POST", chaos["base"] + "/v1/messages?beta=true", headers={"x-api-key": chaos["key"]}, timeout=30,
                      json={"model": "claude-haiku-4-5", "max_tokens": 50, "stream": True,
                            "messages": [{"role": "user", "content": "hi"}]}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        ev = events(r.read().decode())
    assert ev[0]["type"] == "message_start" and ev[0]["message"]["model"] == "claude-haiku-4-5"
    assert [e["type"] for e in ev[-2:]] == ["message_delta", "message_stop"]
    assert "".join(e["delta"]["text"] for e in ev if e["type"] == "content_block_delta") == "hello world"
    assert ev[-2]["delta"]["stop_reason"] == "end_turn" and ev[-2]["usage"]["output_tokens"] == 2


def test_tool_calls_come_back_as_tool_use(chaos):
    httpx.post(chaos["fake"] + "/set", json={"tool_call": {"name": "get_weather", "arguments": "{\"city\": \"Bangkok\"}"}})
    tools = [{"name": "get_weather", "description": "weather", "input_schema": {
        "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
    body = {"model": "tool", "max_tokens": 100, "tools": tools, "messages": [{"role": "user", "content": "อากาศ"}]}
    m = post(chaos, body).json()
    assert m["stop_reason"] == "tool_use"
    assert m["content"] == [{"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {"city": "Bangkok"}}]
    sent = fake_state(chaos)["last_body"]["tools"]
    assert sent == [{"type": "function", "function": {"name": "get_weather", "description": "weather", "parameters": tools[0]["input_schema"]}}]
    ev = events(post(chaos, {**body, "stream": True}).text)
    start = next(e for e in ev if e["type"] == "content_block_start")
    assert start["content_block"] == {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {}}
    assert json.loads("".join(e["delta"]["partial_json"] for e in ev if e["type"] == "content_block_delta")) == {"city": "Bangkok"}
    assert ev[-2]["delta"]["stop_reason"] == "tool_use"
    httpx.post(chaos["fake"] + "/set", json={"tool_call": {"name": "get_weather", "arguments": "{}"}})


def test_errors_use_the_anthropic_error_shape_and_the_same_rules(chaos):
    msg = [{"role": "user", "content": "hi"}]
    r = post(chaos, {"model": "ok", "messages": msg}, headers={})
    assert r.status_code == 401 and r.json()["type"] == "error" and r.json()["error"]["type"] == "authentication_error"
    r = post(chaos, {"model": "ok", "messages": msg}, headers={"x-api-key": "sk-gw-wrong"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    r = post(chaos, {"model": "gpt-9", "max_tokens": 5, "messages": msg})
    assert r.status_code == 404 and r.json()["error"]["type"] == "not_found_error" and r.json()["request_id"].startswith("req_")
    r = post(chaos, {"model": "ok", "max_tokens": 5, "messages": "hi"})
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"
    r = post(chaos, {"model": "gone", "max_tokens": 5, "messages": msg})
    assert r.status_code == 410
    kid, key = chaos["store"].create_key("pytest-anth-" + uuid.uuid4().hex[:5], allowed_models=["ok"])
    r = post(chaos, {"model": "claude-opus-5", "max_tokens": 5, "messages": msg}, headers={"x-api-key": key})
    assert r.status_code == 403 and r.json()["error"]["type"] == "permission_error"       # mapped to echo, which this key may not use
    assert post(chaos, {"model": "claude-haiku-4-5", "max_tokens": 5, "messages": msg}, headers={"x-api-key": key}).status_code == 200
    chaos["store"].revoke_key(kid)


def test_count_tokens_models_list_and_startup_probe(chaos):
    r = post(chaos, {"model": "claude-sonnet-5-5", "messages": [{"role": "user", "content": "นับให้หน่อย " * 20}]},
             path="/v1/messages/count_tokens")
    assert r.status_code == 200 and isinstance(r.json()["input_tokens"], int) and r.json()["input_tokens"] > 20
    assert post(chaos, {"model": "nope", "messages": [{"role": "user", "content": "x"}]}, path="/v1/messages/count_tokens").status_code == 404
    assert post(chaos, {"model": "ok", "messages": [{"role": "user", "content": "x"}]}, headers={},
                path="/v1/messages/count_tokens").status_code == 401
    r = httpx.get(chaos["base"] + "/v1/models?limit=1000", headers={"x-api-key": chaos["key"]})
    one = next(m for m in r.json()["data"] if m["id"] == "ok")
    assert one["type"] == "model" and one["display_name"] == "ok" and one["object"] == "model" and r.json()["has_more"] is False
    assert httpx.head(chaos["base"] + "/api/hello").status_code == 200


def test_conversation_log_covers_the_anthropic_door(chaos):
    kid, key = chaos["store"].create_key("pytest-anthcv-" + uuid.uuid4().hex[:5], limits={"log_conversations": 1})
    said = "หลักฐาน " + uuid.uuid4().hex[:6]
    r = post(chaos, {"model": "claude-sonnet-5-5", "max_tokens": 20, "messages": [{"role": "user", "content": said}]}, headers={"x-api-key": key})
    rid = r.headers["request-id"]
    for _ in range(40):
        rows = chaos["store"].q("SELECT * FROM conversations WHERE request_id=?", (rid,))
        if rows:
            break
        time.sleep(0.1)
    assert rows and bytes(rows[0]["body"]).startswith(b"gw1:")
    chaos["store"].revoke_key(kid)
