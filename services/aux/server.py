"""Rerank, speech-to-text and text-to-speech for the Glimmer gateway, on CPU.
Serves POST /v1/rerank, /v1/audio/transcriptions, /v1/audio/speech and GET /health on loopback; the gateway is its only client.
Models (all permissively licensed): BAAI/bge-reranker-v2-m3 (Apache-2.0), Whisper large-v3-turbo via faster-whisper (MIT),
Kokoro Thai from awslabs/FastThaiG2P (Apache-2.0)."""
import asyncio
import contextlib
import hmac
import io
import os
import subprocess
import threading
import uuid
import warnings

warnings.filterwarnings("ignore", category=SyntaxWarning)

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse, PlainTextResponse, Response  # noqa: E402
from starlette.routing import Route  # noqa: E402

KEY = os.environ["AUX_API_KEY"]
M = os.environ.get("AUX_MODELS", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "models"))
RERANK_DIR, STT_DIR, TTS_DIR = f"{M}/rerank/bge-reranker-v2-m3", f"{M}/stt/faster-whisper-large-v3-turbo", f"{M}/tts/kokoro-thai"
THREADS = int(os.environ.get("AUX_THREADS", "16"))
MAX_DOCS, MAX_DOC_CHARS, MAX_TTS_CHARS, MAX_AUDIO_SECONDS = 200, 8000, 4000, 3600
AUDIO_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac", "opus": "audio/ogg", "aac": "audio/aac", "pcm": "audio/pcm"}
FFMPEG_ARGS = {"mp3": ["-f", "mp3", "-b:a", "96k"], "opus": ["-f", "ogg", "-c:a", "libopus", "-b:a", "48k"], "aac": ["-f", "adts", "-b:a", "96k"]}

_models, _locks = {}, {k: threading.Lock() for k in ("rerank", "stt", "tts")}
_busy = {k: threading.Lock() for k in ("rerank", "stt", "tts")}  # one job per model at a time; the gateway queues the rest


def model(kind):
    """Loaded on first use, then kept; /health reports which ones are in memory."""
    with _locks[kind]:
        if kind not in _models:
            if kind == "rerank":
                import torch
                from sentence_transformers import CrossEncoder
                torch.set_num_threads(THREADS)
                _models[kind] = CrossEncoder(RERANK_DIR, device="cpu", max_length=512)
            elif kind == "stt":
                from faster_whisper import WhisperModel
                _models[kind] = WhisperModel(STT_DIR, device="cpu", compute_type="int8", cpu_threads=THREADS)
            else:
                from fastthaig2p import TTS
                _models[kind] = TTS(f"{TTS_DIR}/kokoro_thai.onnx", f"{TTS_DIR}/thai_som.npy", config_path=f"{TTS_DIR}/config.json", intra_op_threads=THREADS)
        return _models[kind]


def err(status, message, code, param=None):
    return JSONResponse({"error": {"message": message, "type": "invalid_request_error" if status < 500 else "server_error", "param": param, "code": code}}, status_code=status)


def authed(request):
    return hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {KEY}")


# ---- rerank ----------------------------------------------------------------------------------------------
def do_rerank(query, docs):
    with _busy["rerank"]:
        m = model("rerank")
        scores = m.predict([(query, d) for d in docs], batch_size=16, show_progress_bar=False, convert_to_numpy=True)
        scores = np.asarray(scores, dtype=np.float64)
        if scores.min() < 0 or scores.max() > 1:  # raw logits: map to 0..1 (the library already does this for single-label models)
            scores = 1 / (1 + np.exp(-scores))
        tokens = sum(len(x) for x in m.tokenizer([query] + docs, add_special_tokens=False, truncation=True, max_length=512)["input_ids"])
        return [float(s) for s in scores], tokens


async def rerank(request):
    if not authed(request):
        return err(401, "invalid api key", "invalid_api_key")
    try:
        body = await request.json()
        query, raw = body.get("query"), body.get("documents")
        docs = [d if isinstance(d, str) else d.get("text") for d in raw]
        assert isinstance(query, str) and query.strip() and docs and all(isinstance(d, str) for d in docs)
    except Exception:  # noqa: BLE001
        return err(400, "send a query (string) and documents (a list of strings or of objects with a text field)", "invalid_input")
    if len(docs) > MAX_DOCS or any(len(d) > MAX_DOC_CHARS for d in docs) or len(query) > MAX_DOC_CHARS:
        return err(400, f"at most {MAX_DOCS} documents of {MAX_DOC_CHARS} characters", "input_too_large", "documents")
    top_n = body.get("top_n")
    if top_n is not None and (not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1):
        return err(400, "top_n must be a positive integer", "invalid_input", "top_n")
    scores, tokens = await asyncio.to_thread(do_rerank, query, docs)
    order = sorted(range(len(docs)), key=lambda i: -scores[i])[:top_n or len(docs)]
    with_docs = body.get("return_documents", False)
    return JSONResponse({"id": "rerank-" + uuid.uuid4().hex, "object": "list", "model": body.get("model"),
                         "results": [{"index": i, "relevance_score": round(scores[i], 6), **({"document": {"text": docs[i]}} if with_docs else {})} for i in order],
                         "usage": {"prompt_tokens": tokens, "total_tokens": tokens}})


# ---- speech to text --------------------------------------------------------------------------------------
def do_stt(blob, language, prompt, temperature, want_segments):
    with _busy["stt"]:
        # ffmpeg reads any common container and hands back 16 kHz mono samples
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-t", str(MAX_AUDIO_SECONDS + 1), "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
                           input=blob, capture_output=True, timeout=300)
        wave = np.frombuffer(r.stdout, dtype=np.float32)
        if r.returncode or wave.size < 1600:
            raise ValueError("not a readable audio file")
        if wave.size > MAX_AUDIO_SECONDS * 16000:
            raise ValueError(f"audio longer than {MAX_AUDIO_SECONDS} seconds")
        segs, info = model("stt").transcribe(wave, language=language or None, initial_prompt=prompt or None, temperature=temperature,
                                             vad_filter=True, beam_size=5, condition_on_previous_text=False)
        out = [{"id": i, "start": round(s.start, 2), "end": round(s.end, 2), "text": s.text} for i, s in enumerate(segs)]
    text = "".join(s["text"] for s in out).strip()
    return text, info.language, round(info.duration, 2), out if want_segments else None


async def transcriptions(request):
    if not authed(request):
        return err(401, "invalid api key", "invalid_api_key")
    try:
        form = await request.form()
        blob = await form["file"].read()
        assert blob
    except Exception:  # noqa: BLE001
        return err(400, "send multipart/form-data with the audio in the field 'file'", "missing_file", "file")
    fmt = form.get("response_format") or "json"
    if fmt not in ("json", "text", "verbose_json"):
        return err(400, "response_format must be json, text or verbose_json", "invalid_input", "response_format")
    try:
        temperature = float(form.get("temperature") or 0)
        text, lang, dur, segs = await asyncio.to_thread(do_stt, blob, form.get("language"), form.get("prompt"), temperature, fmt == "verbose_json")
    except Exception as e:  # noqa: BLE001  unreadable audio, bad language code, too long
        return err(400, f"could not transcribe this audio: {str(e)[:200]}", "invalid_audio", "file")
    usage = {"type": "duration", "seconds": dur, "total_tokens": int(dur * 50) + len(text) // 3, "prompt_tokens": int(dur * 50), "completion_tokens": len(text) // 3}
    if fmt == "text":
        return PlainTextResponse(text + "\n")
    out = {"text": text, "usage": usage}
    if fmt == "verbose_json":
        out.update(task="transcribe", language=lang, duration=dur, segments=segs)
    return JSONResponse(out)


# ---- text to speech --------------------------------------------------------------------------------------
def do_tts(text, speed, fmt):
    with _busy["tts"]:
        tts = model("tts")
        tts.speed = speed
        parts = [p for p in (x.strip() for x in text.replace("\r", "").split("\n")) if p]
        gap = np.zeros(int(24000 * 0.25), dtype=np.float32)
        audio = []
        for p in parts:
            a = np.asarray(tts.generate(p), dtype=np.float32).reshape(-1)
            audio += [a, gap]
        wave = np.concatenate(audio[:-1]) if audio else np.zeros(1, dtype=np.float32)
    if fmt == "pcm":
        return (np.clip(wave, -1, 1) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    sf.write(buf, wave, 24000, format="FLAC" if fmt == "flac" else "WAV", subtype="PCM_16")
    if fmt in ("wav", "flac"):
        return buf.getvalue()
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "wav", "-i", "pipe:0", *FFMPEG_ARGS[fmt], "pipe:1"], input=buf.getvalue(), capture_output=True, timeout=120)
    if r.returncode or not r.stdout:
        raise RuntimeError("audio encoding failed: " + r.stderr.decode(errors="replace")[:200])
    return r.stdout


async def speech(request):
    if not authed(request):
        return err(401, "invalid api key", "invalid_api_key")
    try:
        body = await request.json()
        text = body.get("input")
        assert isinstance(text, str) and text.strip()
    except Exception:  # noqa: BLE001
        return err(400, "send input (the text to speak)", "invalid_input", "input")
    if len(text) > MAX_TTS_CHARS:
        return err(400, f"input is longer than {MAX_TTS_CHARS} characters", "input_too_large", "input")
    fmt = body.get("response_format") or "mp3"
    if fmt not in AUDIO_TYPES:
        return err(400, "response_format must be one of " + ", ".join(AUDIO_TYPES), "invalid_input", "response_format")
    speed = body.get("speed", 1.0)
    if not isinstance(speed, (int, float)) or isinstance(speed, bool) or not 0.5 <= speed <= 2.0:
        return err(400, "speed must be between 0.5 and 2.0", "invalid_input", "speed")
    try:
        data = await asyncio.to_thread(do_tts, text, float(speed), fmt)
    except Exception as e:  # noqa: BLE001
        return err(500, f"could not synthesize speech: {str(e)[:200]}", "tts_failed")
    return Response(data, media_type=AUDIO_TYPES[fmt])


async def health(_):
    return JSONResponse({"status": "ok", "loaded": sorted(_models), "models": {"rerank": "bge-reranker-v2-m3", "stt": "whisper-large-v3-turbo", "tts": "kokoro-thai"}})


async def warm():  # load in the background so the first real request is not the slow one
    for k in ("tts", "rerank", "stt"):
        try:
            await asyncio.to_thread(model, k)
        except Exception as e:  # noqa: BLE001  a missing model must not stop the others
            print(f"could not load {k}: {e}", flush=True)


@contextlib.asynccontextmanager
async def lifespan(_app):
    task = asyncio.get_running_loop().create_task(warm())
    yield
    task.cancel()


app = Starlette(routes=[Route("/v1/rerank", rerank, methods=["POST"]), Route("/v1/audio/transcriptions", transcriptions, methods=["POST"]),
                        Route("/v1/audio/speech", speech, methods=["POST"]), Route("/health", health)], lifespan=lifespan)
