"""Agent safety helpers: tool-call validation and repair, call signatures for loop detection."""
import ast
import hashlib
import json
import re

import jsonschema


def repair_json(text: str):
    """Parse tool-call arguments, fixing the usual model slips. -> (object, was_repaired). Raises ValueError."""
    try:
        return json.loads(text), False
    except (ValueError, TypeError):
        pass
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)           # code fences
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]                                         # prose around the object
    elif i >= 0:
        s = s[i:] + "}" * max(1, s.count("{") - s.count("}"))  # cut off before the closing brace
    for cand in (s, re.sub(r",\s*([}\]])", r"\1", s)):         # trailing commas
        try:
            return json.loads(cand), True
        except ValueError:
            pass
    try:                                                       # single quotes / True / None
        obj = ast.literal_eval(s)
        if isinstance(obj, dict):
            json.dumps(obj)
            return obj, True
    except Exception:  # noqa: BLE001
        pass
    raise ValueError("arguments ไม่ใช่ JSON")


def coerce(value, schema: dict):
    """Fix values that are right in meaning but wrong in type ("5" for an integer). -> (value, changed)"""
    if not isinstance(schema, dict):
        return value, False
    t, changed = schema.get("type"), False
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if t == "object" and isinstance(value, dict):
        props = schema.get("properties") or {}
        out = {}
        for k, v in value.items():
            if k not in props and schema.get("additionalProperties") is False:
                changed = True  # drop an argument the tool does not have
                continue
            out[k], ch = coerce(v, props.get(k, {}))
            changed |= ch
        return out, changed
    if t == "array":
        if isinstance(value, list):
            items = [coerce(v, schema.get("items", {})) for v in value]
            return [v for v, _ in items], any(c for _, c in items)
        if value is not None and not isinstance(value, (dict, list)):
            v, _ = coerce(value, schema.get("items", {}))
            return [v], True  # a single value where a list was expected
    if isinstance(value, str):
        s = value.strip()
        try:
            if t == "integer" and re.fullmatch(r"[+-]?\d+(\.0+)?", s):
                return int(float(s)), True
            if t == "number":
                return float(s), True
        except ValueError:
            pass
        if t == "boolean" and s.lower() in ("true", "false"):
            return s.lower() == "true", True
        if t in ("object", "array") and s[:1] in "{[":
            try:
                return coerce(json.loads(s), schema)[0], True  # JSON passed as a string
            except ValueError:
                pass
        if "enum" in schema and value not in schema["enum"]:
            for e in schema["enum"]:
                if isinstance(e, str) and e.lower() == s.lower():
                    return e, True
    if t == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value), True
    if t == "integer" and isinstance(value, float) and value.is_integer():
        return int(value), True
    return value, False


def check_tool_calls(calls: list, schemas: dict):
    """Validate each call against its tool's JSON Schema, repairing when possible.
    calls: [{"name", "arguments"}] - arguments are rewritten in place when repaired.
    -> {"repaired": n, "invalid": [{"tool", "error"}]}"""
    report = {"repaired": 0, "invalid": []}
    for c in calls:
        name = c.get("name") or ""
        if name not in schemas:
            report["invalid"].append({"tool": name, "error": "ไม่มี tool ชื่อนี้ในคำขอ"})
            continue
        try:
            args, fixed = repair_json(c.get("arguments") or "{}")
        except ValueError as e:
            report["invalid"].append({"tool": name, "error": str(e)})
            continue
        schema = schemas[name] or {}
        if not isinstance(args, dict):
            report["invalid"].append({"tool": name, "error": "arguments ต้องเป็น object"})
            continue
        errs = list(jsonschema.Draft202012Validator(schema).iter_errors(args)) if schema else []
        if errs:
            args2, ch = coerce(args, schema)
            if ch and not list(jsonschema.Draft202012Validator(schema).iter_errors(args2)):
                args, fixed, errs = args2, True, []
        if errs:
            e = errs[0]
            report["invalid"].append({"tool": name, "error": f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"[:200]})
            continue
        if fixed:
            c["arguments"] = json.dumps(args, ensure_ascii=False)
            report["repaired"] += 1
    return report


def signature(name: str, arguments: str) -> str:
    """Same tool + same arguments (regardless of key order or spacing) -> same signature."""
    try:
        canon = json.dumps(json.loads(arguments or "{}"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, TypeError):
        canon = (arguments or "").strip()
    return hashlib.sha256(f"{name}\n{canon}".encode()).hexdigest()[:16]


def tail_run(sigs: list) -> int:
    """How many times the last signature repeats at the end of the list."""
    n = 0
    for s in reversed(sigs):
        if s != sigs[-1]:
            break
        n += 1
    return n


def history_signatures(payload: dict) -> list:
    """Signatures of every tool call the model already made in this conversation, in order."""
    out = []
    for m in payload.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                f = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(f, dict):
                    out.append((f.get("name") or "", signature(f.get("name") or "", f.get("arguments") or "")))
    return out


def tool_schemas(payload: dict):
    """{tool name: JSON Schema of its parameters} from an OpenAI request, or None if it has no tools."""
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        return None
    out = {}
    for t in tools:
        f = t.get("function", t) if isinstance(t, dict) else None
        if isinstance(f, dict) and isinstance(f.get("name"), str):
            out[f["name"]] = f.get("parameters") if isinstance(f.get("parameters"), dict) else {}
    return out
