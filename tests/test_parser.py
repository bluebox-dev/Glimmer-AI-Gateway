"""Tool-call and reasoning parsing must survive the trip through the gateway."""
import json

from openai import OpenAI

TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Get the current weather for a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"},
                   "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}}, "required": ["city"]}}}]
ASK = [{"role": "user", "content": "ตอนนี้อากาศที่เชียงใหม่เป็นยังไง ขอเป็นองศาเซลเซียส"}]
RAW = ("<atem:", "<|start|>", "<|message|>", "to=self")


def sdk(live):
    return OpenAI(base_url=live["base"] + "/v1", api_key=live["key"], timeout=180)


def test_tool_call_non_stream(live):
    r = sdk(live).chat.completions.create(model="glimmer", messages=ASK, tools=TOOLS, max_tokens=1024)
    ch = r.choices[0]
    assert ch.finish_reason == "tool_calls"
    tc = ch.message.tool_calls[0]
    assert tc.function.name == "get_weather"
    assert json.loads(tc.function.arguments)["city"]
    assert not any(m in (ch.message.content or "") for m in RAW)


def test_tool_call_stream_reassembles(live):
    name, args, finish, content = "", "", None, ""
    for c in sdk(live).chat.completions.create(model="glimmer", messages=ASK, tools=TOOLS, max_tokens=1024, stream=True):
        if not c.choices:
            continue
        d = c.choices[0].delta
        content += d.content or ""
        for tc in d.tool_calls or []:
            name += tc.function.name or ""
            args += tc.function.arguments or ""
        finish = c.choices[0].finish_reason or finish
    assert finish == "tool_calls" and name == "get_weather"
    assert json.loads(args)["city"]
    assert not any(m in content for m in RAW)


def test_tool_result_roundtrip(live):
    c = sdk(live)
    first = c.chat.completions.create(model="glimmer", messages=ASK, tools=TOOLS, max_tokens=1024).choices[0].message
    tc = first.tool_calls[0]
    msgs = ASK + [{"role": "assistant", "content": None, "tool_calls": [
        {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments}}]},
        {"role": "tool", "tool_call_id": tc.id, "content": json.dumps({"temp_c": 24, "condition": "ฝนตกเล็กน้อย"})}]
    r = c.chat.completions.create(model="glimmer", messages=msgs, tools=TOOLS, max_tokens=1024)
    assert r.choices[0].finish_reason == "stop" and "24" in r.choices[0].message.content


def test_reasoning_is_separated_from_answer(live):
    r = sdk(live).chat.completions.create(
        model="glimmer", max_tokens=2048,
        messages=[{"role": "user", "content": "17 × 23 เท่ากับเท่าไร ตอบเป็นตัวเลขอย่างเดียว"}])
    m = r.choices[0].message
    reasoning = getattr(m, "reasoning", None) or getattr(m, "reasoning_content", None)
    assert reasoning and "391" in m.content
    assert not any(x in m.content for x in RAW)


def test_thai_text_intact_in_stream(live):
    text = ""
    for c in sdk(live).chat.completions.create(
            model="glimmer", stream=True, max_tokens=1024,
            messages=[{"role": "user", "content": "พิมพ์ประโยคนี้ซ้ำให้เหมือนเดิมทุกตัวอักษร: น้ำใจไมตรีคือสิ่งล้ำค่า"}]):
        if c.choices:
            text += c.choices[0].delta.content or ""
    assert "น้ำใจไมตรีคือสิ่งล้ำค่า" in text and "�" not in text
