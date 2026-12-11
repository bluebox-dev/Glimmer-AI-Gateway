"""Small OpenAI-compatible embeddings server (CPU, ONNX) for the Glimmer gateway.
Serves POST /v1/embeddings and GET /health on loopback; the gateway is its only client."""
import asyncio
import hmac
import os

from fastembed import TextEmbedding
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

NAME = os.environ.get("EMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
KEY = os.environ["EMBED_API_KEY"]
model = TextEmbedding(NAME, cache_dir=os.environ.get("EMBED_CACHE", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "models", "embedding")))
MAX_INPUTS, MAX_CHARS = 256, 20000


def encode(texts):
    vecs = [v.tolist() for v in model.embed(texts)]
    tokens = sum(len(e.ids) for e in model.model.tokenizer.encode_batch(texts))
    return vecs, tokens


async def embeddings(request):
    if not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {KEY}"):
        return JSONResponse({"error": {"message": "invalid api key", "code": "invalid_api_key"}}, status_code=401)
    body = await request.json()
    inp = body.get("input")
    texts = [inp] if isinstance(inp, str) else inp
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        return JSONResponse({"error": {"message": "input must be a string or a list of strings", "code": "invalid_input"}}, status_code=400)
    if len(texts) > MAX_INPUTS or any(len(t) > MAX_CHARS for t in texts):
        return JSONResponse({"error": {"message": f"at most {MAX_INPUTS} inputs of {MAX_CHARS} characters", "code": "input_too_large"}}, status_code=400)
    vecs, tokens = await asyncio.to_thread(encode, texts)
    return JSONResponse({"object": "list", "model": NAME,
                         "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
                         "usage": {"prompt_tokens": tokens, "total_tokens": tokens}})


async def health(_):
    return JSONResponse({"status": "ok", "model": NAME})


app = Starlette(routes=[Route("/v1/embeddings", embeddings, methods=["POST"]), Route("/health", health)])
