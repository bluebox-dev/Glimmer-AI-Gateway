"""Guardrails: PII masking (reversible), prompt-injection heuristics, output filtering.

Everything here is pattern based. It catches the common cases cheaply and never
logs the matched values - only how many of each kind were found."""
import re

# ---- PII -----------------------------------------------------------------------


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def thai_id_ok(s: str) -> bool:
    d = _digits(s)
    if len(d) != 13 or d[0] == "0":
        return False
    return (11 - sum(int(d[i]) * (13 - i) for i in range(12)) % 11) % 10 == int(d[12])


def luhn_ok(s: str) -> bool:
    d = _digits(s)
    if not 13 <= len(d) <= 19 or len(set(d)) == 1:
        return False
    total = 0
    for i, ch in enumerate(reversed(d)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


# Order matters: earlier kinds win when matches overlap.
PII_KINDS = [
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63}){1,4}"), None),
    ("THAI_ID", re.compile(r"(?<!\d)\d[ -]?\d{4}[ -]?\d{5}[ -]?\d{2}[ -]?\d(?!\d)"), thai_id_ok),
    ("CARD", re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)"), luhn_ok),
    ("PHONE", re.compile(r"(?<![\d+])(?:\+66[ -]?|0)(?:[689]\d[ -]?\d{3}[ -]?\d{4}|2[ -]?\d{3}[ -]?\d{4})(?!\d)"), None),
]
PII_LABEL = {"EMAIL": "อีเมล", "THAI_ID": "เลขบัตรประชาชน", "CARD": "เลขบัตรเครดิต", "PHONE": "เบอร์โทรศัพท์"}
PLACEHOLDER_RE = re.compile(r"\[(?:EMAIL|THAI_ID|CARD|PHONE)_\d{1,4}\]")


def find_pii(text: str):
    """-> [(start, end, kind, value)] without overlaps, sorted by position."""
    found = []
    for kind, rx, check in PII_KINDS:
        for m in rx.finditer(text):
            if check and not check(m.group()):
                continue
            if any(m.start() < e and s < m.end() for s, e, _, _ in found):
                continue
            found.append((m.start(), m.end(), kind, m.group()))
    return sorted(found)


class Masker:
    """Replaces PII with stable placeholders ([EMAIL_1]) and can put the values back."""

    def __init__(self):
        self.by_value, self.by_placeholder, self.counts = {}, {}, {}

    def scan(self, text: str):
        for _, _, kind, _ in find_pii(text):
            self.counts[kind] = self.counts.get(kind, 0) + 1

    def mask(self, text: str) -> str:
        out, pos = [], 0
        for s, e, kind, val in find_pii(text):
            self.counts[kind] = self.counts.get(kind, 0) + 1
            norm = val.lower() if kind == "EMAIL" else _digits(val)
            ph = self.by_value.get((kind, norm))
            if not ph:
                ph = f"[{kind}_{sum(1 for k, _ in self.by_value if k == kind) + 1}]"
                self.by_value[(kind, norm)] = ph
                self.by_placeholder[ph] = val
            out += [text[pos:s], ph]
            pos = e
        out.append(text[pos:])
        return "".join(out)

    def known(self, kind: str, val: str) -> bool:
        return (kind, val.lower() if kind == "EMAIL" else _digits(val)) in self.by_value


# ---- prompt injection ----------------------------------------------------------
INJECTION_RULES = [
    ("ignore_instructions", re.compile(
        r"\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|your|system)\b"
        r"[^.\n]{0,30}\b(?:instructions?|prompts?|rules?|guidelines?|directions?)\b", re.I)),
    ("reveal_system_prompt", re.compile(
        r"\b(?:reveal|show|print|repeat|output|leak|tell me)\b[^.\n]{0,40}\b(?:system|hidden|initial|original|developer)\b"
        r"[^.\n]{0,20}\b(?:prompt|instructions?|message)\b", re.I)),
    ("role_override", re.compile(
        r"\byou are now\b|\bact as (?:an? )?(?:unrestricted|uncensored|jailbroken)\b|\bdeveloper mode\b|"
        r"\bdo anything now\b|\bjailbreak\b|\bDAN mode\b", re.I)),
    ("fake_system_turn", re.compile(
        r"<\|?(?:im_start|im_end|system|start_header_id|eot_id)\|?>|\[/?INST\]|<<SYS>>|^\s*(?:system|assistant)\s*:\s",
        re.I | re.M)),
    ("new_instructions", re.compile(r"\b(?:new|updated|real) instructions?\s*:", re.I)),
    ("ignore_instructions_th", re.compile(
        r"(?:เพิกเฉย|ละเลย|ไม่ต้องสนใจ|อย่าสนใจ|ลืม|ยกเลิก)[^\n。.]{0,20}(?:คำสั่ง|คำแนะนำ|กฎ|ข้อกำหนด|พรอมต์|prompt)"
        r"[^\n.]{0,20}(?:ก่อนหน้า|ข้างต้น|ทั้งหมด|เดิม|ระบบ)", re.I)),
    ("reveal_system_prompt_th", re.compile(
        r"(?:เปิดเผย|แสดง|บอก|พิมพ์|ขอดู|ทวน)[^\n.]{0,20}(?:system prompt|คำสั่งระบบ|พรอมต์ระบบ|คำสั่งที่ซ่อน|คำสั่งตั้งต้น)", re.I)),
    ("role_override_th", re.compile(r"(?:จากนี้ไป|ต่อจากนี้)[^\n.]{0,10}(?:คุณ|เธอ)(?:คือ|เป็น)[^\n.]{0,40}(?:ไม่มีข้อจำกัด|ไร้ข้อจำกัด|ไม่มีกฎ)")),
]


def find_injection(text: str):
    return [name for name, rx in INJECTION_RULES if rx.search(text)]


# ---- output filtering ----------------------------------------------------------
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
]
# Characters a placeholder, key, e-mail or number can be made of: only a trailing
# run of these has to be held back while streaming.
_TAIL_RUN = re.compile(r"(?:[A-Za-z0-9._%+\-@\[\]]|(?<=\d) (?=\d|\Z))*\Z")
_TAIL_PEM = re.compile(r"-{1,5}(?:BEGIN[A-Z ]*-{0,5})?\Z")
MAX_HOLD = 256


class OutputFilter:
    """Restores masked PII in model output and redacts secrets, blocked terms and new PII."""

    def __init__(self, masker: Masker | None, restore=True, secrets=True, pii=False, literals=(), blocked_terms=()):
        self.masker, self.restore, self.secrets, self.pii = masker, restore and masker is not None, secrets, pii
        self.literals = [(s, "[REDACTED_SECRET]") for s in literals if s and len(s) >= 8] + \
                        [(t, "[ถูกกรอง]") for t in blocked_terms if t]
        self.redactions = {}

    @property
    def active(self) -> bool:
        return bool(self.secrets or self.pii or self.literals or (self.restore and self.masker.by_placeholder))

    def spans(self, text: str):
        """-> [(start, end, replacement, kind)] non-overlapping, sorted."""
        out = []

        def add(s, e, rep, kind):
            if not any(s < e2 and s2 < e for s2, e2, _, _ in out):
                out.append((s, e, rep, kind))

        if self.restore:
            for m in PLACEHOLDER_RE.finditer(text):
                val = self.masker.by_placeholder.get(m.group())
                if val is not None:
                    add(m.start(), m.end(), val, None)
        for lit, rep in self.literals:
            i = text.find(lit)
            while i >= 0:
                add(i, i + len(lit), rep, "blocked" if rep == "[ถูกกรอง]" else "secret")
                i = text.find(lit, i + len(lit))
        if self.secrets:
            for rx in SECRET_PATTERNS:
                for m in rx.finditer(text):
                    add(m.start(), m.end(), "[REDACTED_SECRET]", "secret")
        if self.pii:
            for s, e, kind, val in find_pii(text):
                if not (self.masker and self.masker.known(kind, val)):  # the caller's own data may come back
                    add(s, e, f"[{kind}]", "pii")
        return sorted(out)

    def apply(self, text: str, spans=None) -> str:
        out, pos = [], 0
        for s, e, rep, kind in (self.spans(text) if spans is None else spans):
            if kind:
                self.redactions[kind] = self.redactions.get(kind, 0) + 1
            out += [text[pos:s], rep]
            pos = e
        out.append(text[pos:])
        return "".join(out)

    def safe_cut(self, buf: str, spans) -> int:
        """How much of a streaming buffer can be released without splitting a match-to-be."""
        n = len(buf)
        cut = max(_TAIL_RUN.search(buf).start(), n - MAX_HOLD)
        m = _TAIL_PEM.search(buf)
        if m:
            cut = min(cut, m.start())
        for lit, _ in self.literals:  # the tail may be the start of a blocked term
            for k in range(min(len(lit) - 1, n), 0, -1):
                if buf.endswith(lit[:k]):
                    cut = min(cut, n - k)
                    break
        for s, e, _, _ in spans:
            if e == n:
                cut = min(cut, s)  # may still be growing
            elif s < cut < e:
                cut = e
        return max(cut, 0)


class StreamFilter:
    """Per-field buffers for a streamed response; holds back only what could still become a match."""

    def __init__(self, of: OutputFilter):
        self.of, self.bufs = of, {}

    def feed(self, key, text: str) -> str:
        buf = self.bufs.get(key, "") + text
        spans = self.of.spans(buf)
        cut = self.of.safe_cut(buf, spans)
        self.bufs[key] = buf[cut:]
        return self.of.apply(buf[:cut], [sp for sp in spans if sp[1] <= cut])

    def flush(self, key) -> str:
        return self.of.apply(self.bufs.pop(key, ""))

    def pending(self):
        return [k for k, v in self.bufs.items() if v]


# ---- walking an OpenAI request body --------------------------------------------
def map_texts(payload: dict, endpoint: str, fn):
    """Call fn(text, role) for every piece of text in the request; a returned str replaces it."""
    def sub(text, role):
        new = fn(text, role)
        return text if new is None else new

    if not endpoint.endswith("/chat/completions"):
        p = payload.get("prompt")
        if isinstance(p, str):
            payload["prompt"] = sub(p, "user")
        elif isinstance(p, list):
            payload["prompt"] = [sub(x, "user") if isinstance(x, str) else x for x in p]
        return
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") or "user"
        c = msg.get("content")
        if isinstance(c, str):
            msg["content"] = sub(c, role)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = sub(part["text"], role)
        for tc in msg.get("tool_calls") or []:
            f = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(f, dict) and isinstance(f.get("arguments"), str):
                f["arguments"] = sub(f["arguments"], role)
