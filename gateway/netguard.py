"""SSRF protection: URLs taken from a request may never reach internal addresses.

Remote media (image_url etc.) is fetched by the gateway itself, against the IP it
has just validated, and handed to the model as a data: URI. The model server never
resolves a caller-supplied hostname, so DNS rebinding cannot redirect it."""
import asyncio
import base64
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

MEDIA_PARTS = {"image_url": "image/", "audio_url": "audio/", "video_url": "video/"}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class SSRFError(Exception):
    pass


def ip_is_public(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour:
            ip = ip.sixtofour
    return ip.is_global and not ip.is_multicast


async def resolve_checked(url: str, cfg: dict):
    """Validate a URL and return (scheme, host, port, ip, path). Raises SSRFError."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise SSRFError("URL ไม่ถูกต้อง") from None
    scheme, host = (u.scheme or "").lower(), (u.hostname or "").lower().rstrip(".")
    if scheme not in cfg.get("schemes", ["https"]):
        raise SSRFError(f"ไม่อนุญาต scheme '{scheme}'")
    if not host or u.username or u.password:
        raise SSRFError("URL ไม่ถูกต้อง")
    port = port or (443 if scheme == "https" else 80)
    if port not in cfg.get("ports", [80, 443]):
        raise SSRFError(f"ไม่อนุญาต port {port}")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise SSRFError("หา IP ของ host ไม่พบ") from None
    ips = list(dict.fromkeys(i[4][0] for i in infos))
    if not ips:
        raise SSRFError("หา IP ของ host ไม่พบ")
    if host not in cfg.get("allowed_hosts", []):
        for ip in ips:  # every answer must be public, not just the first
            if not ip_is_public(ip):
                raise SSRFError("URL ชี้ไปที่ IP ภายในหรือ IP สงวน")
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    return scheme, host, port, ips[0], path


async def fetch_media(client: httpx.AsyncClient, url: str, want: str, cfg: dict) -> str:
    """Download remote media through the validated IP and return it as a data: URI."""
    scheme, host, port, ip, path = await resolve_checked(url, cfg)
    target = f"{scheme}://{'[' + ip + ']' if ':' in ip else ip}:{port}{path}"
    limit = cfg.get("max_media_bytes", 10 * 1024 * 1024)
    try:
        async with client.stream("GET", target, headers={"Host": host if port in (80, 443) else f"{host}:{port}"},
                                 extensions={"sni_hostname": host}, timeout=cfg.get("fetch_timeout", 10)) as r:
            if r.status_code != 200:  # redirects are not followed: they could point inside
                raise SSRFError(f"ดาวน์โหลดไฟล์จาก URL ไม่สำเร็จ (HTTP {r.status_code})")
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if not ctype.startswith(want):
                raise SSRFError(f"ชนิดไฟล์จาก URL ไม่ใช่ {want}*")
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > limit:
                    raise SSRFError(f"ไฟล์จาก URL ใหญ่เกิน {limit} bytes")
    except httpx.HTTPError:
        raise SSRFError("ดาวน์โหลดไฟล์จาก URL ไม่สำเร็จ") from None
    return f"data:{ctype};base64,{base64.b64encode(bytes(data)).decode()}"


class MediaError(Exception):
    pass


def process_image(uri: str, mcfg: dict):
    """Check one image (type, size, pixels) and shrink it if it is larger than the model needs.
    -> (data URI to send, was_resized). Raises MediaError."""
    import io
    from PIL import Image
    try:
        head, b64 = uri.split(",", 1)
        raw = base64.b64decode(b64, validate=False)
    except Exception:  # noqa: BLE001
        raise MediaError("data URI ของรูปไม่ถูกต้อง") from None
    limit = mcfg.get("max_image_bytes", 10 * 1024 * 1024)
    if len(raw) > limit:
        raise MediaError(f"รูปใหญ่เกิน {limit} bytes")
    try:
        Image.MAX_IMAGE_PIXELS = mcfg.get("max_pixels", 40_000_000)  # a tiny file must not expand into gigabytes
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:  # noqa: BLE001
        raise MediaError("เปิดไฟล์รูปไม่ได้ หรือรูปมีขนาดพิกเซลเกินกำหนด") from None
    fmt = (img.format or "").upper()
    if fmt not in mcfg.get("allowed_formats", ["PNG", "JPEG", "WEBP", "GIF"]):
        raise MediaError(f"ไม่รองรับรูปชนิด {fmt or 'ไม่ทราบ'}")
    side = mcfg.get("max_side", 2048)
    if max(img.size) <= side:
        return f"data:image/{fmt.lower()};base64,{base64.b64encode(raw).decode()}", False
    img.thumbnail((side, side), Image.LANCZOS)
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        img.save(out, "PNG", optimize=True)
        mime = "image/png"
    else:
        img.convert("RGB").save(out, "JPEG", quality=90)
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(out.getvalue()).decode()}", True


async def guard_media(payload: dict, client: httpx.AsyncClient, cfg: dict, mcfg: dict | None = None) -> dict:
    """Check every media URL in a chat request; images are also validated and resized.
    -> {"fetched": n, "images": n, "resized": n}"""
    mcfg = mcfg or {}
    out = {"fetched": 0, "images": 0, "resized": 0}
    for msg in payload.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            kind = part.get("type") if isinstance(part, dict) else None
            if kind not in MEDIA_PARTS:
                continue
            ref = part.get(kind)
            holder, field = (ref, "url") if isinstance(ref, dict) else (part, kind)
            url = holder.get(field)
            if not isinstance(url, str):
                raise SSRFError("URL ไม่ถูกต้อง")
            if url[:5].lower() != "data:":
                if cfg.get("remote_media", "fetch") != "fetch":
                    raise SSRFError("ไม่อนุญาตให้อ้าง URL ภายนอก ให้ส่งไฟล์เป็น data: URI")
                if out["fetched"] >= cfg.get("max_media_per_request", 8):
                    raise SSRFError("จำนวน URL ในคำขอมากเกินไป")
                url = holder[field] = await fetch_media(client, url, MEDIA_PARTS[kind], cfg)
                out["fetched"] += 1
            if kind == "image_url":
                out["images"] += 1
                if out["images"] > mcfg.get("max_images", 8):
                    raise MediaError(f"รูปในคำขอมากเกิน {mcfg.get('max_images', 8)} รูป")
                holder[field], resized = await asyncio.to_thread(process_image, url, mcfg)
                out["resized"] += int(resized)
    return out


async def check_upstream(name: str, base_url: str, cfg: dict):
    """An upstream marked external must really be outside; anything inside must be declared local."""
    u = urlsplit(base_url)
    host = (u.hostname or "").lower()
    if host in cfg.get("allowed_hosts", []):
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return  # unreachable right now: the health check reports it
    if any(not ip_is_public(i[4][0]) for i in infos):
        raise SSRFError(f"upstream '{name}' ชี้ไปที่ IP ภายใน แต่ไม่ได้ระบุ location: local ใน config")
