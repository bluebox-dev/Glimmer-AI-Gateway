"""Model library: keep models on disk, and run a chosen one on chosen GPUs.

A stored model is a folder under `hub.dir` (downloaded from Hugging Face by this module, or copied there by hand).
Running one means: a transient systemd unit that serves it with vLLM (or llama.cpp, for a GGUF file) on the selected GPUs, plus an upstream and a
model alias written to the managed file that config.load() lays on top of config.yaml - so apps can call it at once.
After a reboot the gateway starts the models that were running again (`ensure`).

The gateway service is sandboxed: it can write only its own data folder. So everything this module writes lives
there (the managed file, download notes, the per-model key files), and work on the model folders themselves
(downloading, deleting) is handed to systemd as a separate job. Nothing is kept in memory: both gateway instances
see the same folders, units and files.
"""
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import time
import urllib.request
from pathlib import Path

import yaml

REPO = re.compile(r"[A-Za-z0-9][\w.-]{0,95}/[A-Za-z0-9][\w.-]{0,95}")
WARMUP = 900  # a model that has not answered after 15 minutes is reported as down, not as loading
ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{1,39}")
SAFE_ARG = re.compile(r"[\w@%+=:,./-]+")  # extra vLLM arguments are passed as a list, never through a shell
BLOCKED_ARGS = ("--host", "--port", "--ssl-keyfile", "--ssl-certfile", "--api-key", "--served-model-name", "--tensor-parallel-size",
                # llama.cpp's own names for the same things, and the model file itself
                "-m", "--model", "-a", "--alias", "--ssl-key-file", "--ssl-cert-file", "--api-key-file", "--path", "-mu", "--model-url", "-hf", "-hfr", "--hf-repo")
GGUF_SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")
GGUF_SKIP = re.compile(r"(^|/)(mmproj|imatrix)[^/]*$|^(mtp|draft)/", re.I)  # vision projectors, calibration data and speed-up helpers (MTP) are not the model
AUTO_CTX = "-1"  # no context chosen: vLLM uses the model's own length, shrunk only if the cards cannot hold one such request
GGUF_SLOTS = 4  # requests llama.cpp answers at the same time; each gets the full context length
ROOT = Path(__file__).resolve().parents[1]  # the installed repository, e.g. /opt/glimmer; every path below can be set under `hub:` in config.yaml
DEFAULTS = {
    "dir": str(ROOT / "models" / "hub"), "builtin_dir": str(ROOT / "models"),
    "vllm": str(ROOT / ".venv-vllm" / "bin" / "vllm"), "llama_server": str(ROOT / "llama.cpp" / "bin" / "llama-server"), "hf": str(ROOT / ".venv" / "bin" / "hf"),
    "workdir": str(ROOT), "cuda_home": "/usr/local/cuda", "cxx": "/usr/bin/g++-10",
    "path": f"{ROOT}/.venv-vllm/bin:{ROOT}/.venv-vllm/lib/python3.12/site-packages/nvidia/cu13/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "tls_key": "/etc/glimmer/tls/vllm.key", "tls_cert": "/etc/glimmer/tls/vllm.crt", "ca_file": "/etc/glimmer/tls/ca.crt",
    "ports": [8100, 8149], "builtin_units": [],  # systemd units you run yourself for a main model, e.g. ["glimmer-vllm"]
    # vLLM builds in Docker images already on this machine (never pulled by the library): used for a model whose
    # architecture the installed vLLM does not know yet but an image does. Asked once per image, by its ID.
    "vllm_images": [], "docker": "/usr/bin/docker", "gpu_busy_mib": 2048, "unit_dir": "/etc/systemd/system",
}
# Recommendations: recent chat models on Hugging Face, narrowed to what this machine can run. Three of its lists are read (trending, most
# liked, most downloaded) so that both a model released last week and one that is simply used a lot are in the pool.
TOP_URLS = ["https://huggingface.co/api/models?pipeline_tag=text-generation&sort=" + order + "&limit=300&"
            + "&".join("expand[]=" + f for f in ("safetensors", "gated", "downloads", "likes", "tags", "library_name", "createdAt", "config"))
            for order in ("trendingScore", "likes", "downloads")]
TOP_TTL, TOP_VERSION = 24 * 3600, 2   # refreshed once a day, by the gateway itself (main.hub_top_loop) or by the first visit after that
TOP_RECENT_DAYS, TOP_MIN_LIKES = 365, 50   # "recent" is the last twelve months; the newest list also asks for a little proof that people use the model
DTYPE_BYTES = {"F64": 8, "I64": 8, "U64": 8, "F32": 4, "I32": 4, "U32": 4, "F16": 2, "BF16": 2, "I16": 2, "U16": 2, "I8": 1, "U8": 1, "F8_E4M3": 1, "F8_E5M2": 1, "BOOL": 1}
OTHER_FORMATS = {"gguf", "mlx", "onnx", "openvino", "exl2", "exl3"}
REWORK = ("base_model:finetune:", "base_model:merge:", "base_model:adapter:")  # someone else's model reworked: listed only under its own maker
HELPER_ARCH = re.compile(r"(DraftModel|MTPModel|MTP|DSparkModel|AssistantModel)$")  # speed-up companions of another model, not models to chat with
ARCHS_SNIPPET = "import json;from vllm.model_executor.models.registry import ModelRegistry as R;print('ARCHS'+json.dumps(sorted(R.get_supported_archs())))"


def gguf_quants(siblings) -> dict:
    """The quants a GGUF repository offers: {quant: {"files": [...], "size": bytes}}. A quant is a folder of shards
    (UD-Q4_K_XL/…-00001-of-00004.gguf) or one file at the top (Model-Q4_K_M.gguf, or its shards)."""
    out = {}
    for s in siblings or []:
        f = s.get("rfilename") or ""
        if not f.endswith(".gguf") or GGUF_SKIP.search(f):
            continue
        if "/" in f:
            q = f.rsplit("/", 1)[0]
        else:
            stem = GGUF_SHARD.sub("", f).removesuffix(".gguf")
            parts = re.split(r"[-.]", stem)
            q = next((stem[stem.index(t):] for t in parts if re.fullmatch(r"(UD-)?I?Q\d.*|BF16|F16|F32|MXFP4.*|TQ\d.*", t, re.I) or t == "UD"), stem)
        g = out.setdefault(q, {"files": [], "size": 0})
        g["files"].append(f)
        g["size"] += s.get("size") or 0
    return out


def gguf_meta(path) -> dict:
    """A few keys from a GGUF file's header (architecture, context length, name). Only the header is read; arrays
    (the tokenizer's vocabulary) are skipped over, and reading stops once the keys are found."""
    want, out = {"general.architecture", "general.name"}, {}
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    fmts = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            _ver, _n_tensors, n_kv = struct.unpack("<IQQ", f.read(20))
            rd_str = lambda: f.read(struct.unpack("<Q", f.read(8))[0]).decode("utf-8", "replace")  # noqa: E731

            def value(t):
                if t == 8:
                    return rd_str()
                if t == 9:
                    et, n = struct.unpack("<IQ", f.read(12))
                    if et in sizes:
                        f.seek(sizes[et] * n, 1)
                    else:
                        for _ in range(n):
                            value(et)
                    return None
                return struct.unpack(fmts[t], f.read(sizes[t]))[0]
            for _ in range(min(n_kv, 100000)):
                key = rd_str()
                v = value(struct.unpack("<I", f.read(4))[0])
                if key in want or key.endswith(".context_length"):
                    out[key] = v
                arch = out.get("general.architecture")
                if arch and f"{arch}.context_length" in out and "general.name" in out:
                    break
    except (OSError, struct.error, KeyError, ValueError):
        return out
    arch = out.get("general.architecture")
    return {"architecture": arch, "name": out.get("general.name"), "context_length": out.get(f"{arch}.context_length") if arch else None}


class HubError(ValueError):
    """A request the library refuses; the message is shown to the administrator as is."""


def managed_path(database: str) -> str:
    """The file this module owns, next to the database: data/gateway.db -> data/gateway-models.yaml."""
    p = Path(database)
    return str(p.with_name(p.stem + "-models.yaml"))


def read_managed(database: str) -> dict:
    try:
        with open(managed_path(database), encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48]


def run(cmd, timeout=30, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except FileNotFoundError:  # e.g. no nvidia-smi on a server without GPUs: an ordinary failure, not a crash
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not found")


class Hub:
    def __init__(self, cfg: dict, runner=run, fetch=None):
        self.c = {**DEFAULTS, **(cfg.get("hub") or {})}
        self.database = cfg["database"]
        self.base_models = set(cfg.get("_base_models") or [])  # aliases that config.yaml itself defines
        self.tag = "" if Path(self.database).stem == "gateway" else slug(Path(self.database).stem) + "-"  # staging gets its own units
        self.dir, self.run, self.fetch = Path(self.c["dir"]), runner, fetch or self._fetch
        self.data = Path(self.database).parent
        self.notes = self.data / (Path(self.database).stem + "-hub.json")   # what this gateway knows about stored models: source, licence, download state
        self.env_dir = self.data / (Path(self.database).stem + "-hub-env")   # one private key file per running model
        self._sizes = {}

    # ---- small helpers ---------------------------------------------------------------------------------
    def _lock(self):
        Path(self.database).parent.mkdir(parents=True, exist_ok=True)
        f = open(managed_path(self.database) + ".lock", "w")
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def _state(self) -> dict:
        m = read_managed(self.database)
        return {"upstreams": m.get("upstreams") or {}, "models": m.get("models") or {}, "hub": m.get("hub") or {},
                "aliases": m.get("aliases") or {}}

    def _save(self, st: dict):
        tmp = managed_path(self.database) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# Written by the model library (gateway/modelhub.py). Do not edit: use the console.\n")
            yaml.safe_dump({k: v for k, v in st.items() if v}, f, allow_unicode=True, sort_keys=True)
        os.replace(tmp, managed_path(self.database))

    def _unit(self, kind: str, name: str) -> str:
        return f"glimmer-{kind}-{self.tag}{slug(name)}"

    def _active(self, unit: str) -> dict:
        """{"active": ..., "sub": ..., "result": ...} of a unit. systemd prints properties in its own order, so they are read by name."""
        out = dict(line.split("=", 1) for line in self.run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "SubState", "-p", "Result", "-p", "NRestarts"]).stdout.splitlines() if "=" in line)
        n = out.get("NRestarts", "")
        return {"active": out.get("ActiveState", ""), "sub": out.get("SubState", ""), "result": out.get("Result", ""), "restarts": int(n) if n.isdigit() else 0}

    @staticmethod
    def _fetch(url: str, token: str | None = None) -> dict:
        req = urllib.request.Request(url, headers={"User-Agent": "model-library", **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310  fixed https host below
            return json.loads(r.read())

    def _size(self, path: Path, fresh=False) -> int:
        hit = self._sizes.get(str(path))
        if hit and not fresh and time.time() - hit[0] < 30:
            return hit[1]
        total = 0
        for root, _dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += os.lstat(os.path.join(root, fn)).st_size
                except OSError:
                    pass
        self._sizes[str(path)] = (time.time(), total)
        return total

    def _notes(self) -> dict:
        try:
            return json.loads(self.notes.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _meta(self, path: Path) -> dict:
        return self._notes().get(path.name) or {}

    def _set_meta(self, name: str, meta: dict | None):
        notes = self._notes()
        if meta is None:
            notes.pop(name, None)
        else:
            notes[name] = meta
        tmp = str(self.notes) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(notes, f, ensure_ascii=False)
        os.replace(tmp, self.notes)

    def _job(self, *cmd, timeout=120):
        """Run a short command outside the gateway's sandbox and wait for it (used for work inside the model folders)."""
        return self.run(["systemd-run", "--wait", "--collect", "--quiet", "--pipe", *cmd], timeout=timeout)

    def _model_info(self, path: Path) -> dict:
        """What the model's own config.json says: enough to prefill the start dialog."""
        try:
            c = json.loads((path / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            first = self._gguf_first(path)
            if first is None:
                return {"servable": False}
            g = gguf_meta(first)
            return {"servable": True, "format": "gguf", "gguf": str(first.relative_to(path)), "context_length": g.get("context_length"),
                    "architecture": g.get("architecture"), "model_type": g.get("architecture")}
        ctx = next((c[k] for k in ("max_position_embeddings", "n_positions", "max_sequence_length") if isinstance(c.get(k), int)), None)
        if ctx is None and isinstance(c.get("text_config"), dict):
            ctx = c["text_config"].get("max_position_embeddings")
        return {"servable": True, "context_length": ctx, "architecture": (c.get("architectures") or [None])[0], "model_type": c.get("model_type"),
                "vision": isinstance(c.get("vision_config"), dict)}  # vLLM loads the vision encoder with the model, so images work

    @staticmethod
    def _gguf_first(path: Path):
        """The file llama.cpp is pointed at: the only .gguf in the folder, or the first shard of a split one (it finds the rest)."""
        try:
            files = sorted(f for f in path.rglob("*.gguf") if f.is_file() and not GGUF_SKIP.search(f.name))
        except OSError:
            return None
        firsts = [f for f in files if (m := GGUF_SHARD.search(f.name)) is None or m.group(1) == "00001"]
        if len(firsts) != 1:
            return None  # none, or several quants in one folder: which one to run is not ours to guess
        m = GGUF_SHARD.search(firsts[0].name)
        if m and sum(1 for f in files if GGUF_SHARD.sub("", f.name) == GGUF_SHARD.sub("", firsts[0].name)) != int(m.group(2)):
            return None  # a shard is missing
        return firsts[0]

    # How a model writes a tool call, and how it marks its thinking, is in its chat template; vLLM needs to be told
    # which parser reads that, or tool calls arrive as plain text and thinking is mixed into the answer.
    TOOL_PARSERS = (("<minimax:tool_call>", "minimax_m2"), ("<|tool_calls_section_begin|>", "kimi_k2"), ("<arg_key>", "glm45"),
                    ("<｜tool▁calls▁begin｜>", "deepseek_v3"), ("[TOOL_CALLS]", "mistral"), ("<|python_tag|>", "llama3_json"),
                    ("<function=", "qwen3_xml"), ("<tool_call>", "hermes"))
    THINK_PARSERS = (("minimax", "minimax_m2"), ("kimi", "kimi_k2"), ("glm", "glm45"), ("qwen", "qwen3"))

    def _template(self, d: Path) -> str:
        try:
            return (d / "chat_template.jinja").read_text(encoding="utf-8")
        except OSError:
            pass
        try:
            t = json.loads((d / "tokenizer_config.json").read_text(encoding="utf-8")).get("chat_template")
        except (OSError, ValueError):
            return ""
        if isinstance(t, list):
            t = "\n".join(str(x.get("template", "")) for x in t if isinstance(x, dict))
        return t if isinstance(t, str) else ""

    @staticmethod
    def _own_code(d: Path) -> bool:
        for fn in ("tokenizer_config.json", "config.json"):
            try:
                if json.loads((d / fn).read_text(encoding="utf-8")).get("auto_map"):
                    return True
            except (OSError, ValueError, AttributeError):
                pass
        return False

    def _auto_args(self, d: Path, given=()) -> list:
        """The parser options this model needs, read from its chat template. Anything the admin set by hand is left alone."""
        tpl, out, given = self._template(d), [], [g.split("=")[0] for g in given]
        mtype = str(self._model_info(d).get("model_type") or "")
        if not tpl and mtype.startswith("qwen4"):  # Qwen4 formats messages in its own tokenizer code, not a template
            if "--tool-call-parser" not in given and "--enable-auto-tool-choice" not in given:
                out += ["--enable-auto-tool-choice", "--tool-call-parser", "qwen4"]
            if "--reasoning-parser" not in given:
                out += ["--reasoning-parser", "qwen4"]
        if self._own_code(d) and "--trust-remote-code" not in given:
            out.append("--trust-remote-code")  # the model ships its own tokenizer code; without it vLLM cannot load it
        if mtype.startswith("nemotron_h"):  # NVIDIA's serving recipe for Nemotron 3.5 (hybrid Mamba-MoE, vision + video)
            for flag, value in (("--tool-call-parser", "qwen3_coder"), ("--reasoning-parser", "nemotron_v3")):
                if flag not in given:
                    out += ([] if flag != "--tool-call-parser" or "--enable-auto-tool-choice" in given else ["--enable-auto-tool-choice"]) + [flag, value]
            for flag, value in (("--media-io-kwargs.video.num_frames", "256"), ("--media-io-kwargs.video.fps", "2"),  # memory is sized for the longest
                                ("--video-pruning-rate", "0.5"), ("--mamba-cache-mode", "align"),             # video it accepts: uncapped = 8192 frames
                                ("--prefix-match-unit", "64"), ("--enable-mamba-shared-prefix-checkpoint", None),
                                ("--max-num-batched-tokens", "16384"),
                                # its built-in MTP head: +67% speed for one user, +24% at 64 users on 2x A100 (measured 2026-12-10)
                                ("--speculative-config.method", "mtp"), ("--speculative-config.num_speculative_tokens", "3")):
                if flag not in given and not any(g.startswith(flag.split(".")[0]) for g in given if flag.split(".")[0] in ("--media-io-kwargs", "--speculative-config")):
                    out += [f"{flag}={value}"] if value else [flag]
            given = given + ["--tool-call-parser", "--reasoning-parser"]
        if not tpl:
            return out
        if "--tool-call-parser" not in given and "--enable-auto-tool-choice" not in given:
            parser = next((p for mark, p in self.TOOL_PARSERS if mark in tpl), None)
            if parser:
                out += ["--enable-auto-tool-choice", "--tool-call-parser", parser]
        if "--reasoning-parser" not in given:
            who = (d.name + " " + str(self._model_info(d).get("model_type") or "")).lower()
            if "[THINK]" in tpl:
                out += ["--reasoning-parser", "mistral"]
            elif "<think>" in tpl or "</think>" in tpl:
                out += ["--reasoning-parser", next((p for mark, p in self.THINK_PARSERS if mark in who), "deepseek_r1")]
        return out

    # ---- the main service(s): not started by this library, but the page may take their model off its card and put it back
    def _exec(self, unit: str) -> list:
        """The words of a unit's ExecStart."""
        m = re.search(r"^ExecStart=((?:.*\\\n)*.*)", self.run(["systemctl", "cat", unit]).stdout or "", re.M)
        try:
            return shlex.split(m.group(1).replace("\\\n", " ")) if m else []
        except ValueError:
            return []

    def mains(self) -> list:
        out, base = [], Path(self.c["builtin_dir"])
        for unit in self.c["builtin_units"]:
            env = self.run(["systemctl", "show", unit, "-p", "Environment", "-p", "ActiveState"]).stdout or ""
            g = (re.findall(r"CUDA_VISIBLE_DEVICES=([\d,]+)", env) or [None])[-1]  # a GPU drop-in comes after the unit's own line and wins
            state = next((line.split("=", 1)[1] for line in env.splitlines() if line.startswith("ActiveState=")), "")
            words = self._exec(unit)
            model = next((Path(t).name for t in words if t.startswith("/") and Path(t).parent == base), None)
            port = next((words[i + 1] for i, t in enumerate(words[:-1]) if t == "--port"), None) or next((t.split("=", 1)[1] for t in words if t.startswith("--port=")), None)
            out.append({"unit": unit, "gpus": [int(i) for i in g.split(",")] if g else [], "state": state, "model": model, "port": int(port) if port and port.isdigit() else None})
        return out

    def _main(self, name: str) -> dict:
        m = next((m for m in self.mains() if m["model"] and m["model"] == name), None)
        if m is None:
            raise HubError("โมเดลนี้ไม่ใช่โมเดลหลักของระบบ")
        return m

    def main_stop(self, name: str) -> dict:
        m = self._main(name)
        if m["state"] not in ("active", "activating"):
            raise HubError("โมเดลหลักไม่ได้ทำงานอยู่")
        r = self.run(["systemctl", "stop", m["unit"]], timeout=90)
        if r.returncode:
            raise HubError("หยุดโมเดลหลักไม่ได้: " + (r.stderr or "").strip()[:200])
        return m

    def main_start(self, name: str) -> dict:
        m = self._main(name)
        if m["state"] in ("active", "activating"):
            raise HubError("โมเดลหลักทำงานอยู่แล้ว")
        have = {g["index"]: g for g in self.gpus()}
        for i in m["gpus"]:
            if i in have and have[i]["busy"]:
                who = (have[i]["used_by"] or {}).get("alias") or (have[i]["used_by"] or {}).get("name") or "โปรแกรมอื่น"
                raise HubError(f"การ์ดจอ {i} ของโมเดลหลักถูกใช้อยู่โดย {who} — เอาออกจากการ์ดก่อน")
        self.run(["systemctl", "reset-failed", m["unit"]])
        r = self.run(["systemctl", "start", "--no-block", m["unit"]], timeout=30)
        if r.returncode:
            raise HubError("เปิดโมเดลหลักไม่ได้: " + (r.stderr or "").strip()[:200])
        return m

    def _free_for(self, gpus: list, owner: str) -> list:
        """The chosen cards, checked: they exist, and nothing but `owner` (the model being moved) holds them."""
        try:
            gpus = sorted({int(g) for g in gpus})
        except (TypeError, ValueError):
            raise HubError("รายการการ์ดจอไม่ถูกต้อง") from None
        have = {g["index"]: g for g in self.gpus()}
        for g in gpus:
            if g not in have:
                raise HubError(f"ไม่มีการ์ดจอหมายเลข {g}")
            u = have[g]["used_by"] or {}
            mine = u.get("name") == owner or u.get("model") == owner
            if have[g]["busy"] and not mine:
                raise HubError(f"การ์ดจอ {g} ถูกใช้อยู่โดย {u.get('alias') or u.get('name') or 'โปรแกรมอื่น'}")
        return gpus

    def move(self, name: str, gpus: list, main: bool = False) -> dict:
        """Put a running model (the main one, or one started here) on other cards: same name for apps, same settings; it is down while it reloads."""
        st = self._state()["hub"]
        if not main and name not in st:
            raise HubError("โมเดลนี้ไม่ได้อยู่บนการ์ดจอ")
        main = self._main(name) if main else None
        old = st[name]["gpus"] if main is None else main["gpus"]
        gpus = self._free_for(gpus, main["unit"] if main else name)
        if len(gpus) != len(old):
            raise HubError(f"ย้ายได้ไปยังการ์ดจำนวนเท่าเดิมเท่านั้น ({len(old)} ใบ)")
        if main:
            unit, cards = main["unit"], ",".join(map(str, gpus))
            drop = Path(self.c["unit_dir"]) / f"{unit}.service.d"
            r = self._job("/bin/sh", "-c", 'mkdir -p "$1" && printf "[Service]\\nEnvironment=CUDA_VISIBLE_DEVICES=%s\\n" "$3" > "$2"', "sh", str(drop), str(drop / "50-gpu.conf"), cards)
            if r.returncode:
                raise HubError("ตั้งการ์ดจอใหม่ให้โมเดลหลักไม่ได้: " + (r.stderr or "").strip()[:200])
            self.run(["systemctl", "daemon-reload"])
            self.run(["systemctl", "stop", unit], timeout=90)
            self.run(["systemctl", "reset-failed", unit])
            r = self.run(["systemctl", "start", "--no-block", unit], timeout=30)
            if r.returncode:
                raise HubError("เปิดโมเดลหลักบนการ์ดใหม่ไม่ได้: " + (r.stderr or "").strip()[:200])
            return {**main, "gpus": gpus, "from": old}
        with self._lock():
            st = self._state()
            h = st["hub"][name]
            cards = ",".join(map(str, gpus))
            h["launch"] = [f"CUDA_VISIBLE_DEVICES={cards}" if a.startswith("CUDA_VISIBLE_DEVICES=") else f'"device={cards}"' if a.startswith('"device=') else re.sub(r" on GPU [\d,]+$", f" on GPU {cards}", a) if a.startswith("Model library: ") else a for a in h["launch"]]
            self.run(["systemctl", "stop", h["unit"]], timeout=90)
            self.run(["systemctl", "reset-failed", h["unit"]])
            r = self.run(h["launch"], timeout=60)
            if r.returncode:
                raise HubError("เปิดโมเดลบนการ์ดใหม่ไม่ได้: " + (r.stderr or "").strip()[:200])
            h["gpus"], h["started_at"] = gpus, time.time()
            self._warming(st, h)
            alias = h["alias"]
            if alias in st["models"]:
                st["models"][alias]["description"] = re.sub(r"GPU [\d,]+$", f"GPU {cards}", st["models"][alias].get("description") or "")
            self._save(st)
        return {**h, "from": old}

    # ---- GPUs ------------------------------------------------------------------------------------------
    def gpus(self) -> list:
        r = self.run(["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used,utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"])
        out = []
        for line in (r.stdout or "").splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 6 and p[0].isdigit():
                num = lambda v: int(float(v)) if re.fullmatch(r"[\d.]+", v) else None  # noqa: E731
                out.append({"index": int(p[0]), "name": p[1], "memory_total": num(p[2]), "memory_used": num(p[3]), "utilization": num(p[4]), "temperature": num(p[5]), "used_by": None})
        owners = {}
        for m in self.mains():
            if m["state"] in ("active", "activating"):
                for i in m["gpus"]:
                    owners[i] = {"name": m["unit"], "builtin": True, **({"model": m["model"]} if m["model"] else {})}
        for name, h in self._state()["hub"].items():
            for i in h.get("gpus") or []:
                owners[int(i)] = {"name": name, "alias": h.get("alias"), "builtin": False}
        for g in out:
            g["used_by"] = owners.get(g["index"])
            g["busy"] = bool(g["used_by"]) or (g["memory_used"] or 0) > self.c["gpu_busy_mib"]
        return out

    # ---- library ---------------------------------------------------------------------------------------
    def downloads(self) -> dict:
        """Download jobs by model name; a job that ended is settled here (note updated, unit cleared)."""
        out = {}
        for name, meta in list(self._notes().items()):
            if not meta.get("downloading"):
                continue
            d, unit = self.dir / name, self._unit("dl", name)
            state = self._active(unit)
            if state["active"] in ("active", "activating") and state["sub"] != "exited":
                out[name] = {"state": "downloading", "bytes": self._size(d, fresh=True) if d.is_dir() else 0, "total": meta.get("size"), "started_at": meta.get("started_at")}
                continue
            ok = state["active"] == "active" and state["sub"] == "exited" and state["result"] == "success"
            log = "" if ok else self.log(name, kind="dl", lines=6)
            self.run(["systemctl", "stop", unit]); self.run(["systemctl", "reset-failed", unit])  # noqa: E702
            meta.update(downloading=False, complete=ok, finished_at=time.time(), error=None if ok else (log.strip().splitlines() or ["ดาวน์โหลดไม่สำเร็จ"])[-1][:300])
            with self._lock():
                self._set_meta(name, meta)
            self._sizes.pop(str(d), None)  # the size seen while it was still arriving is stale now
        return out

    # ---- extra names apps may call a model by ---------------------------------------------------------
    def add_alias(self, name: str, target: str, models: dict, by: str | None = None) -> dict:
        """Another name for a model the gateway already serves. It is kept with the library's own names, so a name
        for a library model rests while that model is stopped and is back when it starts again."""
        name = (name or "").strip().lower()
        if not ALIAS.fullmatch(name):
            raise HubError("ชื่อต้องเป็น a-z 0-9 . _ - ยาว 2-40 ตัว และขึ้นต้นด้วยตัวอักษรหรือตัวเลข")
        m = models.get(target)
        if not isinstance(m, dict):
            raise HubError(f"ไม่มีโมเดลชื่อ “{target}”")
        target = m.get("alias_of") or target  # a name for a name points at the model itself
        with self._lock():
            st = self._state()
            if name in models or name in st["aliases"] or name in st["models"] or name in self.base_models:
                raise HubError(f"มีชื่อ “{name}” อยู่แล้ว")
            st["aliases"][name] = {"target": target, "created_at": round(time.time()), **({"by": by} if by else {})}
            self._save(st)
        return {"name": name, "target": target}

    def remove_alias(self, name: str) -> dict:
        with self._lock():
            st = self._state()
            a = st["aliases"].pop(name, None)
            if a is None:
                raise HubError("ชื่อนี้ไม่ได้เพิ่มจากหน้านี้ จึงลบจากที่นี่ไม่ได้")
            self._save(st)
        return {"name": name, **a}

    def _auto_alias(self, name: str, builtin: bool, taken) -> str:
        """The name apps call, picked by itself: the model's own name in lower case, plus -2, -3 … when that is taken (a copy of the main model always gets one)."""
        parts = name.split("--")
        word = parts[-1] if len(parts) < 3 else re.sub(r"[-_.]gguf$", "", parts[1], flags=re.I) + "-" + parts[-1]  # owner--Repo-GGUF--QUANT
        base = re.sub(r"[^a-z0-9._-]+", "-", word.lower()).strip("-._")[:36] or "model"
        if not base[0].isalnum():
            base = "m" + base[:35]
        taken = set(taken) | self.base_models | set(self._state()["aliases"])
        for i in range(2 if builtin else 1, 1000):
            a = base if i == 1 else f"{base}-{i}"
            if a not in taken:
                return a
        raise HubError("ตั้งชื่อเรียกให้อัตโนมัติไม่ได้")

    def library(self) -> list:
        state = self._state()
        dl, st, rows, taken = self.downloads(), state["hub"], [], state["models"]
        mains = {m["model"]: m for m in self.mains() if m["model"]}
        builtin = Path(self.c["builtin_dir"])
        for d in sorted(builtin.iterdir()) if builtin.is_dir() else []:  # the model the main vLLM service runs: listed, never managed here
            if d.is_dir() and d != self.dir and (d / "config.json").is_file():
                row = {"name": d.name, "path": str(d), "size": self._size(d), "builtin": True, "state": "builtin", **self._model_info(d)}
                if d.name in mains:
                    row["main"] = mains[d.name]
                if d.name in st and not (self.dir / d.name).is_dir():  # a second copy of it, started from this page on another card
                    row["run"] = self._run_status(d.name, st[d.name])
                else:
                    row["auto_alias"] = self._auto_alias(d.name, True, taken)
                rows.append(row)
        notes = self._notes()
        names = sorted({d.name for d in (self.dir.iterdir() if self.dir.is_dir() else []) if d.is_dir()} | {n for n, m in notes.items() if m.get("downloading") or m.get("complete") is False})
        for name in names:
            d = self.dir / name
            meta, info, run_ = notes.get(name) or {}, self._model_info(d), st.get(name)
            row = {"name": name, "path": str(d), "size": self._size(d) if d.is_dir() else 0, "builtin": False, "repo": meta.get("repo"), "license": meta.get("license"),
                   **({"quant": meta["quant"]} if meta.get("quant") else {}),
                   "added_at": meta.get("started_at") or (d.stat().st_mtime if d.is_dir() else None), **info}
            if d.name in dl:
                row.update(state="downloading", download=dl[d.name])
            elif meta.get("complete") is False and "repo" in meta:
                row.update(state="failed", error=meta.get("error"))
            elif run_:
                row.update(state="running", run=self._run_status(d.name, run_))
            else:
                row.update(state="stored" if info["servable"] else "unusable", auto_alias=self._auto_alias(name, False, taken))
                if meta.get("recipe"):
                    try:
                        r = self._recipe(meta)
                        row.update(image=r["image"], recipe=r["label"] or True, auto_args=r["args"], recipe_ctx=r["context_length"])
                    except HubError as e:
                        row.update(unsupported=True, error=str(e))
                elif info["servable"] and info.get("format") != "gguf":
                    row["auto_args"] = self._auto_args(d)
                    known = self._cached_archs()
                    if known and info.get("architecture") and info["architecture"] not in known:
                        image = self._image_for(info["architecture"], ask=False)
                        if image:
                            row["image"] = image  # runs from a newer vLLM build in Docker
                        else:
                            row["unsupported"] = True  # vLLM here cannot run it: shown in the list, refused at start
            rows.append(row)
        return rows

    @staticmethod
    def _repo(repo: str) -> str:
        repo = (repo or "").strip().removeprefix("https://huggingface.co/").strip("/")
        if not REPO.fullmatch(repo):
            raise HubError("ชื่อโมเดลต้องอยู่ในรูป เจ้าของ/ชื่อโมเดล เช่น Qwen/Qwen2.5-7B-Instruct")
        return repo

    def _repo_info(self, repo: str, token: str | None) -> dict:
        try:
            return self.fetch(f"https://huggingface.co/api/models/{repo}?blobs=true", token or None)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            raise HubError({401: "ไม่พบโมเดลชื่อนี้บน Hugging Face หรือเป็นโมเดลปิดที่ต้องใส่ token", 403: "token นี้ไม่มีสิทธิ์เข้าถึงโมเดลนี้ — ยอมรับเงื่อนไขของโมเดลที่หน้า Hugging Face ก่อน",
                            404: "ไม่พบโมเดลชื่อนี้บน Hugging Face"}.get(code, f"ติดต่อ Hugging Face ไม่ได้: {str(e)[:120]}")) from None

    def inspect(self, repo: str, token: str | None = None) -> dict:
        """What a download of this repository would fetch: the whole repository, or - for GGUF files - one quant of the admin's choice."""
        repo = self._repo(repo)
        info = self._repo_info(repo, token)
        quants = gguf_quants(info.get("siblings"))
        return {"repo": repo, "size": sum((s.get("size") or 0) for s in info.get("siblings") or []), "gguf": bool(quants),
                "quants": [{"name": q, "size": g["size"], "files": len(g["files"])} for q, g in sorted(quants.items())]}

    def download(self, repo: str, token: str | None = None, quant: str | None = None) -> dict:
        repo = self._repo(repo)
        info = self._repo_info(repo, token)
        quants, files = gguf_quants(info.get("siblings")), []
        if quants:  # a repository of GGUF files holds many quants of one model; only the chosen one is fetched
            if not quant:
                raise HubError("โมเดลนี้เป็นไฟล์ GGUF ที่มีหลายขนาด เลือกขนาด (quant) ที่ต้องการก่อน")
            if quant not in quants:
                raise HubError(f"ไม่มีขนาด “{quant}” ในโมเดลนี้")
            if not re.fullmatch(r"[\w.-]{1,60}", quant):
                raise HubError("ชื่อขนาดนี้ใช้เป็นชื่อโฟลเดอร์ไม่ได้")
            files = quants[quant]["files"]
        name = repo.replace("/", "--") + (f"--{quant}" if quants else "")
        target = self.dir / name
        if self._meta(target).get("downloading") or (self._meta(target).get("complete") is not False and self._model_info(target)["servable"]):
            raise HubError("โมเดลนี้อยู่ในคลังแล้ว หรือกำลังดาวน์โหลดอยู่")
        size = quants[quant]["size"] if quants else sum((s.get("size") or 0) for s in info.get("siblings") or [])
        free = shutil.disk_usage(self.dir if self.dir.exists() else self.dir.parent).free
        if size and size > free - 20 * 2**30:
            raise HubError(f"พื้นที่ไม่พอ: โมเดลนี้ {size / 2**30:.0f} GB เหลือพื้นที่ {free / 2**30:.0f} GB")
        with self._lock():
            lic = next((t.split(":", 1)[1] for t in info.get("tags") or [] if t.startswith("license:")), None)
            unit = self._unit("dl", name)
            self.run(["systemctl", "reset-failed", unit])
            env = ["-E", "HF_HUB_DISABLE_TELEMETRY=1", "-E", f"PATH={self.c['path']}"] + (["-E", f"HF_TOKEN={token}"] if token else [])
            r = self.run(["systemd-run", "--unit", unit, "--description", f"Model library: download {repo}", "-p", "RemainAfterExit=yes", "-p", "Type=exec", *env,
                          self.c["hf"], "download", repo, *files, "--local-dir", str(target)])
            if r.returncode:
                raise HubError("เริ่มดาวน์โหลดไม่ได้: " + (r.stderr or "").strip()[:200])
            self._set_meta(name, {"repo": repo, "size": size, "license": lic, "started_at": time.time(), "downloading": True, "complete": False,
                                  **({"quant": quant, "format": "gguf"} if quants else {})})
        return {"name": name, "size": size, "license": lic, **({"quant": quant} if quants else {})}

    def _path(self, name: str) -> Path:
        """The folder of a library model, by name only - never a path the caller chose."""
        d = self.dir / name
        if not name or "/" in name or name.startswith(".") or d.resolve().parent != self.dir.resolve():
            raise HubError("ไม่พบโมเดลนี้ในคลัง")
        return d

    def _dir(self, name: str) -> Path:
        d = self._path(name)
        if not d.is_dir():
            raise HubError("ไม่พบโมเดลนี้ในคลัง")
        return d

    def _source(self, name: str) -> tuple:
        """(folder, is the system's own model) of a model that may be started: one in the library, or the one the main service runs."""
        if (self.dir / name).is_dir():
            return self._dir(name), False
        base = Path(self.c["builtin_dir"])
        d = base / name
        if not name or "/" in name or name.startswith(".") or d.resolve().parent != base.resolve() or d.resolve() == self.dir.resolve() or not (d / "config.json").is_file():
            raise HubError("ไม่พบโมเดลนี้ในคลัง")
        return d, True

    def _builtin_args(self, d: Path) -> list:
        """The serving options the main service gives this model (its tool and reasoning parsers), so that a second copy answers the same way."""
        for unit in self.c["builtin_units"]:
            toks = self._exec(unit)
            if str(d) not in toks:
                continue
            out, keep = [], False
            for t in toks[toks.index(str(d)) + 1:]:
                if t.startswith("--"):
                    keep = t.split("=")[0] not in BLOCKED_ARGS
                if keep and SAFE_ARG.fullmatch(t):
                    out.append(t)
            return out
        return []

    def _remove(self, name: str):
        d = self._path(name)
        if d.exists():
            r = self._job("rm", "-rf", "--", str(d))
            if r.returncode:
                raise HubError("ลบไฟล์โมเดลไม่ได้: " + (r.stderr or "").strip()[:200])
        with self._lock():
            self._set_meta(name, None)
        self._sizes.pop(str(d), None)

    def cancel(self, name: str):
        """Stop a download (or clear one that failed) and remove what it fetched."""
        self._path(name)
        if name in self._state()["hub"]:
            raise HubError("โมเดลนี้กำลังทำงานอยู่ — ปิดการใช้งานก่อน")
        unit = self._unit("dl", name)
        self.run(["systemctl", "stop", unit]); self.run(["systemctl", "reset-failed", unit])  # noqa: E702
        self._remove(name)

    def delete(self, name: str):
        self._dir(name)
        if name in self._state()["hub"]:
            raise HubError("โมเดลนี้กำลังทำงานอยู่ — ปิดการใช้งานก่อนแล้วจึงลบ")
        if self._meta(self.dir / name).get("downloading"):
            raise HubError("โมเดลนี้กำลังดาวน์โหลด — ยกเลิกการดาวน์โหลดแทน")
        self._remove(name)

    # ---- running a model -------------------------------------------------------------------------------
    def _run_status(self, name: str, h: dict) -> dict:
        state = self._active(h["unit"])
        active = state["active"] == "active"
        ready = False
        if active:
            url = f"http://127.0.0.1:{h['port']}/health" if h.get("engine") == "llama.cpp" else f"https://127.0.0.1:{h['port']}/health"
            ready = self.run(["curl", "-s", "-o", "/dev/null", "-m", "2", "--cacert", self.c["ca_file"], "-w", "%{http_code}", url]).stdout.strip() == "200"
        looping = not ready and state.get("restarts", 0) >= 3  # it keeps dying while loading: it will not come up by waiting
        return {"engine": h.get("engine") or "vllm", **({"image": h["image"]} if h.get("image") else {}), **({"recipe": h["recipe"]} if h.get("recipe") else {}), "alias": h["alias"], "gpus": h["gpus"], "port": h["port"], "started_at": h.get("started_at"), "context_length": h.get("context_length"),
                "phase": "ready" if ready else "failed" if looping else "loading" if active or state["active"] == "activating" else "failed", "unit": h["unit"],
                **({"restarts": state["restarts"]} if looping else {})}

    def start(self, name: str, gpus: list, alias: str, context_length=None, gpu_memory=None, extra_args: str = "") -> dict:
        d, builtin = self._source(name)
        if builtin and any(m["model"] == name and m["state"] not in ("active", "activating") for m in self.mains()):
            raise HubError("โมเดลหลักหยุดอยู่ — แอปยังเรียกชื่อเดิมของมัน จึงต้องย้ายโมเดลหลักไปการ์ดนี้ ไม่ใช่เปิดสำเนาชื่อใหม่")
        info, meta = self._model_info(d), {} if builtin else self._meta(d)
        if not re.fullmatch(r"[\w.-]+", name):
            raise HubError("ชื่อโฟลเดอร์ของโมเดลต้องมีแต่ตัวอักษร ตัวเลข . _ - (ไม่มีช่องว่าง) — เปลี่ยนชื่อโฟลเดอร์ก่อน")
        if not info["servable"] or meta.get("downloading") or meta.get("complete") is False:
            raise HubError("โมเดลนี้ยังเปิดใช้ไม่ได้: ดาวน์โหลดยังไม่เสร็จ หรือโฟลเดอร์ไม่มี config.json / ไฟล์ GGUF ครบชุด")
        gguf, image = info.get("format") == "gguf", None
        recipe = self._recipe(meta) if not builtin else None
        if recipe:  # an administrator's recipe for this one model: its own image, files mounted over it, settings
            image = recipe["image"]
        elif not gguf and info.get("architecture"):
            archs = self._archs()
            if archs and info["architecture"] not in archs:
                image = None if builtin else self._image_for(info["architecture"])
                if not image:
                    raise HubError(f"vLLM ที่ติดตั้งในเครื่องนี้ยังไม่รองรับสถาปัตยกรรม {info['architecture']} ของโมเดลนี้ "
                                   "จึงเปิดใช้ไม่ได้ — ต้องอัปเดต vLLM ให้รุ่นที่รองรับก่อน")
        alias = (alias or "").strip().lower()
        if alias and not ALIAS.fullmatch(alias):
            raise HubError("ชื่อเรียกต้องเป็น a-z 0-9 . _ - ยาว 2-40 ตัว และขึ้นต้นด้วยตัวอักษรหรือตัวเลข")
        try:
            gpus = sorted({int(g) for g in gpus})
        except (TypeError, ValueError):
            raise HubError("รายการการ์ดจอไม่ถูกต้อง") from None
        if not gpus:
            raise HubError("เลือกการ์ดจออย่างน้อยหนึ่งใบ")
        have = {g["index"]: g for g in self.gpus()}
        for g in gpus:
            if g not in have:
                raise HubError(f"ไม่มีการ์ดจอหมายเลข {g}")
            if have[g]["busy"]:
                who = (have[g]["used_by"] or {}).get("name") or "โปรแกรมอื่น"
                raise HubError(f"การ์ดจอ {g} ถูกใช้อยู่โดย {who}")
        if len(gpus) not in (1, 2, 4, 8) and not gguf:  # llama.cpp spreads layers over any number of cards
            raise HubError("จำนวนการ์ดจอต้องเป็น 1, 2, 4 หรือ 8 ใบ (ข้อกำหนดของการแบ่งโมเดลข้ามการ์ด)")
        try:
            ctx = int(context_length) if context_length else None
            mem = float(gpu_memory) if gpu_memory else None
        except (TypeError, ValueError):
            raise HubError("ความยาว context และสัดส่วนหน่วยความจำต้องเป็นตัวเลข") from None
        if ctx is not None and not 256 <= ctx <= 2_000_000:
            raise HubError("ความยาว context ต้องอยู่ระหว่าง 256 ถึง 2,000,000")
        if mem is not None and not 0.1 <= mem <= 0.99:
            raise HubError("สัดส่วนหน่วยความจำการ์ดจอต้องอยู่ระหว่าง 0.1 ถึง 0.99")
        extra = (extra_args or "").split() or (self._builtin_args(d) if builtin else [])
        for a in extra:
            if not SAFE_ARG.fullmatch(a) or a.split("=")[0] in BLOCKED_ARGS:
                raise HubError(f"ตัวเลือกเพิ่มเติมไม่ถูกต้องหรือไม่อนุญาต: {a[:40]}")
        if recipe:
            extra = extra + [x for x in recipe["args"] if x.split("=")[0] not in {y.split("=")[0] for y in extra}]
        elif not builtin and not gguf:
            extra = extra + self._auto_args(d, extra)
        with self._lock():
            st = self._state()
            if name in st["hub"]:
                raise HubError("โมเดลนี้เปิดใช้งานอยู่แล้ว")
            alias = alias or self._auto_alias(name, builtin, st["models"])
            if alias in self.base_models or alias in st["models"] or alias in st["aliases"]:
                raise HubError(f"มีโมเดลชื่อเรียก “{alias}” อยู่แล้ว")
            used = {h["port"] for h in st["hub"].values()}
            port = next((p for p in range(self.c["ports"][0], self.c["ports"][1] + 1) if p not in used and self._port_free(p)), None)
            if port is None:
                raise HubError("ไม่มีพอร์ตว่างสำหรับโมเดลเพิ่ม")
            unit, served = self._unit("model", name), slug(name)
            self.env_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            env_file = self.env_dir / f"{slug(name)}.env"
            fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                key = secrets.token_urlsafe(32)
                f.write(f"VLLM_API_KEY={key}\n" + (f"LLAMA_API_KEY={key}\n" if gguf else ""))  # one key; each server reads its own variable
            if gguf:  # llama.cpp: the whole model on the cards (-ngl 999), the chat template's tool calls (--jinja), vLLM-like metrics
                n_ctx = ctx or min(info.get("context_length") or 131072, 131072)
                # This llama.cpp build has no TLS (the system's OpenSSL is too old for it): it listens on loopback only, behind its key.
                cmd = [self.c["llama_server"], "-m", str(d / info["gguf"]), "--host", "127.0.0.1", "--port", str(port), "--alias", served, "-ngl", "999", "--jinja", "--metrics", "--no-webui",
                       "-np", str(GGUF_SLOTS), "-c", str(n_ctx * GGUF_SLOTS)] + extra
                ctx = n_ctx
            elif image:  # vLLM from a Docker image: same TLS, key and name as a local one; only this port, only on loopback
                cards, tls = ",".join(map(str, gpus)), str(Path(self.c["tls_key"]).parent)
                ctx = ctx or (recipe or {}).get("context_length")
                cmd = [self.c["docker"], "run", "--rm", "--name", unit, "--gpus", f'"device={cards}"', "--ipc=host", "-p", f"127.0.0.1:{port}:8000",
                       "-v", f"{d}:/model:ro", "-v", f"{tls}:/tls:ro", "--env-file", str(env_file), "-e", "HF_HUB_OFFLINE=1", "-e", "VLLM_USE_RUST_FRONTEND=1",
                       *[w for host, inner in (recipe or {}).get("mounts", []) for w in ("-v", f"{host}:{inner}:ro")],
                       *[w for k, v in (recipe or {}).get("env", {}).items() for w in ("-e", f"{k}={v}")],
                       image, "/model", "--host", "0.0.0.0", "--port", "8000", "--ssl-keyfile", f"/tls/{Path(self.c['tls_key']).name}",
                       "--ssl-certfile", f"/tls/{Path(self.c['tls_cert']).name}", "--served-model-name", served] \
                    + (["--tensor-parallel-size", str(len(gpus))] if len(gpus) > 1 else []) + ["--max-model-len", str(ctx or AUTO_CTX)] \
                    + (["--gpu-memory-utilization", str(mem)] if mem else []) + extra
            else:
                cmd = [self.c["vllm"], "serve", str(d), "--host", "127.0.0.1", "--port", str(port), "--ssl-keyfile", self.c["tls_key"], "--ssl-certfile", self.c["tls_cert"],
                       "--served-model-name", served] + (["--tensor-parallel-size", str(len(gpus))] if len(gpus) > 1 else []) + ["--max-model-len", str(ctx or AUTO_CTX)] \
                    + (["--gpu-memory-utilization", str(mem)] if mem else []) + extra
            launch = ["systemd-run", "--unit", unit, "--description", f"Model library: {name} as {alias} on GPU {','.join(map(str, gpus))}",
                      "-p", "Restart=on-failure", "-p", "RestartSec=15", "-p", "TimeoutStopSec=60", "-p", "LimitNOFILE=65535", "-p", f"WorkingDirectory={self.c['workdir']}",
                      *(["-p", f"ExecStopPost={self.c['docker']} rm -f {unit}"] if image else []),  # a container left behind would hold the cards
                      "-p", f"EnvironmentFile={env_file}", "-E", "CUDA_DEVICE_ORDER=PCI_BUS_ID", "-E", f"CUDA_VISIBLE_DEVICES={','.join(map(str, gpus))}", "-E", "HF_HUB_OFFLINE=1",
                      "-E", f"CUDA_HOME={self.c['cuda_home']}", "-E", f"PATH={self.c['path']}",
                      # torch compiles some CPU code (e.g. video resizing) and needs C++20; the system g++ 9 is too old
                      *(["-E", f"CXX={self.c['cxx']}"] if self.c.get("cxx") and os.path.exists(self.c["cxx"]) else []), *cmd]
            self.run(["systemctl", "reset-failed", unit])
            r = self.run(launch, timeout=60)
            if r.returncode:
                env_file.unlink(missing_ok=True)
                raise HubError("เริ่มบริการของโมเดลไม่ได้: " + (r.stderr or "").strip()[:200])
            ctx_eff = ctx or info.get("context_length") or 8192
            up = f"hub-{self.tag}{slug(name)}"
            st["upstreams"][up] = {"base_url": f"http://127.0.0.1:{port}", "location": "local"} if gguf else {"base_url": f"https://127.0.0.1:{port}", "ca_file": self.c["ca_file"], "location": "local"}
            st["upstreams"][up].update({
                                   "api_key": {"source": "envfile", "path": str(env_file), "name": "VLLM_API_KEY"}, "health_path": "/health", "metrics_path": "/metrics"})
            st["models"][alias] = {"upstream": up, "target": served, "context_length": ctx_eff, "max_tokens_cap": max(256, min(16384, ctx_eff // 2)),
                                   "default_max_tokens": max(128, min(2048, ctx_eff // 4)), "price": {"input": 0, "output": 0}, "status": "active", "structured_output": "prompt",
                                   "modalities": ["text", "image"] if info.get("vision") and not gguf else ["text"], "license": meta.get("license"), "description": (f"สำเนาของ {name}" if builtin else f"{meta.get('repo') or name}"
                                   + (f" ({meta['quant']}, llama.cpp)" if gguf and meta.get("quant") else " (llama.cpp)" if gguf else f" ({recipe['label'] or 'vLLM แบบมีสูตรเฉพาะ'})" if recipe else f" (vLLM {image.split(':')[-1]})" if image else "") + " จากคลังโมเดล") + f" บน GPU {','.join(map(str, gpus))}"}
            st["hub"][name] = {**({"engine": "llama.cpp"} if gguf else {"engine": "docker", "image": image, **({"recipe": recipe["label"] or True} if recipe else {})} if image else {}), "alias": alias, "gpus": gpus, "port": port, "unit": unit, "upstream": up, "env_file": str(env_file), "context_length": ctx_eff, "started_at": time.time(), "args": extra, "launch": launch}
            self._warming(st, st["hub"][name])
            self._save(st)
        return st["hub"][name]

    def _port_free(self, port: int) -> bool:
        import socket
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    def forget(self, name: str) -> dict | None:
        """Step 1 of stopping: take the alias out of the managed file (the caller reloads the gateway, then calls stop_unit)."""
        with self._lock():
            st = self._state()
            h = st["hub"].pop(name, None)
            if h is None:
                raise HubError("โมเดลนี้ไม่ได้เปิดใช้งานอยู่")
            st["models"].pop(h["alias"], None); st["upstreams"].pop(h["upstream"], None)  # noqa: E702
            self._save(st)
        return h

    def stop_unit(self, h: dict):
        self.run(["systemctl", "stop", h["unit"]], timeout=90)
        self.run(["systemctl", "reset-failed", h["unit"]])
        Path(h["env_file"]).unlink(missing_ok=True)

    def ensure(self) -> list:
        """Start again every model that should be running and is not (after a reboot, or after its process gave up)."""
        started = []
        with self._lock():
            st = self._state()
            for name, h in st["hub"].items():
                if self._active(h["unit"])["active"] in ("active", "activating") or not h.get("launch") or not Path(h["env_file"]).is_file():
                    continue
                self.run(["systemctl", "reset-failed", h["unit"]])
                if self.run(h["launch"], timeout=60).returncode == 0:
                    started.append(name)
                    h["started_at"] = time.time()
                    self._warming(st, h)
            if started:
                self._save(st)
        return started

    def _warming(self, st: dict, h: dict):
        """Tell the gateway the model was just (re)started: until its first passing health check (or WARMUP seconds) it is loading, not down."""
        if h.get("upstream") in st["upstreams"]:
            st["upstreams"][h["upstream"]]["warmup_until"] = round(time.time() + WARMUP)

    def log(self, name: str, kind="model", lines=40) -> str:
        return self.run(["journalctl", "-u", self._unit(kind, name), "-n", str(min(int(lines), 200)), "--no-pager", "-o", "cat"]).stdout[-12000:]

    # ---- recommendations ---------------------------------------------------------------------------------
    def _archs(self) -> list | None:
        """Model architectures the installed vLLM can serve (asked from vLLM itself); None when that cannot be found out.
        Asking takes vLLM a minute to import, so the answer is kept next to the database until vLLM itself changes."""
        cache = self.data / (Path(self.database).stem + "-vllm-archs.json")
        try:
            stamp = os.stat(self.c["vllm"]).st_mtime
        except OSError:
            stamp = None
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            if stamp is not None and c.get("stamp") == stamp and c.get("archs"):
                return c["archs"]
        except (OSError, ValueError):
            pass
        archs = self._ask_archs()
        if archs and stamp is not None:
            try:
                tmp = str(cache) + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"stamp": stamp, "archs": archs}, f)
                os.replace(tmp, cache)
            except OSError:
                pass
        return archs

    def _cached_archs(self) -> list | None:
        """The architectures list if it has been asked for already (never waits for vLLM)."""
        try:
            c = json.loads((self.data / (Path(self.database).stem + "-vllm-archs.json")).read_text(encoding="utf-8"))
            return c["archs"] if c.get("stamp") == os.stat(self.c["vllm"]).st_mtime else None
        except (OSError, ValueError, KeyError):
            return None

    def _image_archs(self, ask=True) -> dict:
        """{image: [architectures]} for the configured vLLM images present on this machine. Docker is reached through
        a systemd job (the gateway's sandbox cannot use its socket); the answer is kept per image ID."""
        cache_f = self.data / (Path(self.database).stem + "-image-archs.json")
        try:
            cache = json.loads(cache_f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
        out, changed = {}, False
        for image in self.c.get("vllm_images") or []:
            r = self._job(self.c["docker"], "image", "inspect", "--format", "{{.Id}}", image, timeout=30)
            iid = (r.stdout or "").strip()
            if r.returncode or not iid.startswith("sha256:"):
                continue  # not on this machine
            hit = cache.get(image)
            if hit and hit.get("id") == iid:
                out[image] = hit["archs"]
                continue
            if not ask:
                continue
            r = self._job(self.c["docker"], "run", "--rm", "--network", "none", "--entrypoint", "python3", image, "-c", ARCHS_SNIPPET, timeout=300)
            line = next((x for x in (r.stdout or "").splitlines() if x.startswith("ARCHS")), None)
            if line:
                out[image] = json.loads(line[5:])
                cache[image] = {"id": iid, "archs": out[image]}
                changed = True
        if changed:
            try:
                tmp = str(cache_f) + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(cache, f)
                os.replace(tmp, cache_f)
            except OSError:
                pass
        return out

    def _recipe(self, meta: dict) -> dict | None:
        """How to serve one model that needs more than vLLM as it ships (e.g. patched files for older cards).
        It is kept in the gateway's own notes, never in the model folder, so a download cannot bring its own."""
        r = meta.get("recipe")
        if not r:
            return None
        image = r.get("image")
        if not isinstance(image, str) or not re.fullmatch(r"[\w./:@-]+", image):
            raise HubError("สูตรเปิดของโมเดลนี้ระบุ image ไม่ถูกต้อง")
        mounts = []
        for m in r.get("mounts") or []:
            host, inner = (list(m) + [None, None])[:2]
            if not (isinstance(host, str) and isinstance(inner, str) and host.startswith("/") and inner.startswith("/")
                    and ":" not in host + inner and ".." not in host + inner and Path(host).exists()):
                raise HubError(f"สูตรเปิดของโมเดลนี้อ้างไฟล์ที่ไม่มีหรือไม่ถูกต้อง: {str(host)[:80]}")
            mounts.append((host, inner))
        env = r.get("env") or {}
        if not all(re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", k) and re.fullmatch(r"[\w./:,=-]{0,200}", str(v)) for k, v in env.items()):
            raise HubError("สูตรเปิดของโมเดลนี้มีตัวแปรที่ไม่ถูกต้อง")
        args = [str(a) for a in r.get("args") or []]
        for a in args:
            if not SAFE_ARG.fullmatch(a) or a.split("=")[0] in BLOCKED_ARGS:
                raise HubError(f"สูตรเปิดของโมเดลนี้มีตัวเลือกที่ไม่อนุญาต: {a[:40]}")
        ctx = r.get("context_length")
        return {"image": image, "mounts": mounts, "env": {k: str(v) for k, v in env.items()}, "args": args,
                "context_length": int(ctx) if ctx else None, "label": str(r.get("label") or "")[:80]}

    def _image_for(self, arch: str, ask=True) -> str | None:
        return next((img for img, archs in self._image_archs(ask).items() if arch in archs), None)

    def _ask_archs(self) -> list | None:
        try:
            out = self.run([str(Path(self.c["vllm"]).with_name("python")), "-c", ARCHS_SNIPPET], timeout=120).stdout or ""
            line = next((x for x in out.splitlines() if x.startswith("ARCHS")), None)
            return json.loads(line[5:]) if line else None
        except Exception:  # noqa: BLE001
            return None

    def _candidates(self) -> dict:
        archs, seen, items, errors = self._archs(), set(), [], []
        known = set(archs or [])
        for url in TOP_URLS:
            try:
                raw = self.fetch(url)
            except Exception as e:  # noqa: BLE001  one list missing is not the end: the others still fill the pool
                errors.append(e)
                continue
            for m in raw if isinstance(raw, list) else []:
                tags, repo = set(m.get("tags") or []), str(m.get("id") or "")
                params = (m.get("safetensors") or {}).get("parameters") or {}
                arch = ((m.get("config") or {}).get("architectures") or [None])[0]
                own_code = "custom_code" in tags   # fine when vLLM has the architecture built in; otherwise it would mean running code shipped with the model
                owner = repo.split("/")[0]
                if (repo in seen or m.get("library_name") != "transformers" or not params or not REPO.fullmatch(repo) or "conversational" not in tags or tags & OTHER_FORMATS
                        or "nvfp4" in repo.lower() or not arch or HELPER_ARCH.search(arch) or (archs is not None and arch not in known) or (own_code and archs is None)
                        or any(t.startswith(REWORK) and t.split(":")[2].split("/")[0] != owner for t in tags)):
                    continue
                seen.add(repo)
                floats = set(params) <= {"BF16", "F16", "F32"}
                items.append({"repo": repo, "bytes": sum(n * DTYPE_BYTES.get(k, 2) for k, n in params.items()), "params": sum(params.values()) if floats else None,
                              "quantized": not floats, "architecture": arch, "license": next((t.split(":", 1)[1] for t in m.get("tags") or [] if t.startswith("license:")), None),
                              "gated": bool(m.get("gated")), "own_code": own_code, "downloads": m.get("downloads") or 0, "likes": m.get("likes") or 0, "created_at": str(m.get("createdAt") or "")})
        if not items and errors:
            raise errors[0]
        return {"v": TOP_VERSION, "fetched_at": time.time(), "checked": archs is not None, "items": items}

    def top(self, refresh=False, limit=10) -> dict:
        """Recent chat models this machine can run, in two orders: the newest, and the most downloaded. "Can run" is measured against every GPU
        of the machine (a model that needs them all means stopping what runs now, and says so). The pool is kept for a day in one file shared
        by both gateway instances; when Hugging Face cannot be reached the last pool is used and the reason is given."""
        cache, c, error = self.data / (Path(self.database).stem + "-hub-top.json"), None, None
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
            c = c if c.get("v") == TOP_VERSION else None
        except (OSError, ValueError):
            pass
        age = time.time() - c["fetched_at"] if c else None
        if c is None or age > TOP_TTL or (refresh and age > 60):
            try:
                fresh = self._candidates()
                if not fresh["items"]:
                    raise ValueError("Hugging Face ไม่ได้ส่งรายการโมเดลกลับมา")
                c = fresh
                with open(str(cache) + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(c, f)
                os.replace(str(cache) + ".tmp", cache)
            except Exception as e:  # noqa: BLE001
                error = f"ติดต่อ Hugging Face ไม่ได้: {str(e)[:120]}"
                if c is None:
                    return {"newest": [], "popular": [], "fetched_at": None, "error": error, "checked": False}
        gpus = self.gpus()
        card = min((g["memory_total"] or 0) for g in gpus) * 2**20 if gpus else 80 * 2**30
        cards, free = (len(gpus), sum(1 for g in gpus if not g["busy"])) if gpus else (1, 1)
        notes, since, pool = self._notes(), time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - TOP_RECENT_DAYS * 86400)), []
        for m in c["items"]:
            # weights plus about 15% for the working memory vLLM needs, within the 90% of a card it takes by default
            need = next((n for n in (1, 2, 4, 8) if n <= cards and m["bytes"] * 1.15 <= n * card * 0.9), None)
            if need is None or m["created_at"] < since:
                continue
            name = m["repo"].replace("/", "--")
            state = "downloading" if (notes.get(name) or {}).get("downloading") else "stored" if (self.dir / name / "config.json").is_file() else None
            pool.append({**m, "name": name, "gpus_needed": need, "fits_now": need <= free, "state": state})
        rank = lambda rows: [{**m, "rank": i + 1} for i, m in enumerate(rows[:limit])]  # noqa: E731
        return {"newest": rank(sorted((m for m in pool if m["likes"] >= TOP_MIN_LIKES), key=lambda m: m["created_at"], reverse=True)),
                "popular": rank(sorted(pool, key=lambda m: m["downloads"], reverse=True)),
                "fetched_at": c["fetched_at"], "checked": c.get("checked", False), "error": error, "card_bytes": card, "cards": cards, "recent_days": TOP_RECENT_DAYS, "min_likes": TOP_MIN_LIKES}

    def overview(self) -> dict:
        base = self.dir if self.dir.exists() else self.dir.parent
        du = shutil.disk_usage(base) if base.exists() else None
        return {"gpus": self.gpus(), "models": self.library(), "dir": str(self.dir), "disk": {"free": du.free, "total": du.total} if du else None, "now": time.time()}
