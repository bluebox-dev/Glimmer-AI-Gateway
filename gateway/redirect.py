"""Plain-HTTP listener: sends browsers to HTTPS, refuses API calls, serves the CA certificate.

API calls are refused rather than redirected so that an app configured with http://
fails loudly instead of sending its key in clear text on every request."""
import os

import yaml
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

cfg = yaml.safe_load(open(os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml")), encoding="utf-8"))
PORT = cfg["server"]["port"]
CA = (cfg.get("tls") or {}).get("ca_file")


async def ca_cert(_):
    if not CA:
        return Response(status_code=404)
    return FileResponse(CA, media_type="application/x-x509-ca-cert", filename="glimmer-gateway-ca.crt")


async def everything(request):
    host = request.headers.get("host", "").rsplit(":", 1)[0] or request.url.hostname
    target = f"https://{host}:{PORT}{request.url.path}"
    if request.method in ("GET", "HEAD") and not request.url.path.startswith(("/v1/", "/admin/")):
        return RedirectResponse(target, status_code=308)
    return JSONResponse({"error": {"message": f"ต้องเรียกผ่าน HTTPS: {target}", "type": "invalid_request_error",
                                   "param": None, "code": "https_required"}}, status_code=426,
                        headers={"Upgrade": "TLS/1.2, HTTP/1.1", "Connection": "Upgrade"})


app = Starlette(routes=[Route("/ca.crt", ca_cert),
                        Route("/{path:path}", everything, methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])])
