"""Starts one gateway process. Several of these serve the same port side by side.

They all accept from ONE listening socket that outlives them (systemd holds it and hands it to each
instance, or a parent passes it with --fd). Because the queue of waiting connections belongs to that
shared socket, an instance can stop or restart without a single waiting connection being lost - the
other instance simply accepts it. Each instance also has a private loopback port for health checks.

  python -m gateway.serve --instance 1 --admin-port 8451            (socket from systemd: LISTEN_FDS)
  python -m gateway.serve --instance a --admin-port 18201 --fd 5    (socket inherited from a parent)
  python -m gateway.serve --instance staging                        (binds the port itself)"""
import argparse
import asyncio
import os
import signal
import socket
import sys

import uvicorn

from . import config as config_mod

ap = argparse.ArgumentParser()
ap.add_argument("--instance", default="main")
ap.add_argument("--admin-port", type=int, default=0, help="private loopback port for this instance (health, metrics)")
ap.add_argument("--fd", type=int, default=None, help="already-listening socket inherited from the parent process")
args = ap.parse_args()
os.environ["GATEWAY_INSTANCE"] = args.instance
cfg = config_mod.load(os.environ.get("GATEWAY_CONFIG", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config.yaml")))
srv, tls = cfg["server"], cfg.get("tls") or {}


def listen(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(2048)
    s.set_inheritable(True)
    return s


if args.fd is not None:
    shared = socket.socket(fileno=args.fd)
elif os.environ.get("LISTEN_PID") == str(os.getpid()) and int(os.environ.get("LISTEN_FDS", "0")) >= 1:
    shared = socket.socket(fileno=3)  # systemd socket activation: first passed descriptor
else:
    shared = listen(srv.get("host", "0.0.0.0"), srv["port"])
socks = [shared]
if args.admin_port:
    socks.append(listen("127.0.0.1", args.admin_port))
conf = uvicorn.Config("gateway.main:app", access_log=False, server_header=False, timeout_keep_alive=75,
                      ssl_keyfile=tls.get("key_file"), ssl_certfile=tls.get("cert_file"),
                      # on stop: no new connections, requests in progress get this long to finish
                      timeout_graceful_shutdown=srv.get("graceful_seconds", 120), log_level="info")


class Server(uvicorn.Server):
    """Stops in two steps so that no request is cut off:
    1. stop accepting (waiting connections stay in the shared queue for the other instance) and tell
       clients on keep-alive connections not to reuse them;
    2. a moment later, begin the normal graceful shutdown, which lets requests in progress finish."""

    async def startup(self, sockets=None):
        self._loop = asyncio.get_running_loop()
        await super().startup(sockets=sockets)

    def handle_exit(self, sig, frame):
        if sig == signal.SIGTERM and not getattr(self, "_draining", False) and getattr(self, "_loop", None):
            self._draining = True
            main = sys.modules.get("gateway.main")
            if main is not None:
                main.DRAINING = True

            def stop_accepting():
                for srv_ in getattr(self, "servers", []):
                    srv_.close()
                self._loop.call_later(DRAIN_PAUSE, lambda: uvicorn.Server.handle_exit(self, sig, frame))
            self._loop.call_soon_threadsafe(stop_accepting)
            return
        super().handle_exit(sig, frame)


DRAIN_PAUSE = float(srv.get("drain_pause_seconds", 1.0))
Server(conf).run(sockets=socks)
