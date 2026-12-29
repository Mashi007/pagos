"""
Resolución de la IP real del cliente detrás de Cloudflare/Render y del proxy del frontend.

El proxy del frontend (frontend/server.js) reenvía la IP del navegador en `X-Client-IP`
firmada con HMAC cuando `CLIENT_IP_PROXY_SECRET` está definido en ambos servicios.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import time
from typing import Optional

from starlette.requests import Request

from app.core.config import settings

_SIGNATURE_MAX_AGE_SEC = 300

_CLOUDFLARE_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
        "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
        "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
        "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
        "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
        "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
    )
)


def _valid_ip(value: Optional[str]) -> Optional[str]:
    v = (value or "").strip()
    if not v:
        return None
    try:
        return str(ipaddress.ip_address(v))
    except ValueError:
        return None


def _is_infra_hop(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if not addr.is_global:
        return True
    return any(addr.version == net.version and addr in net for net in _CLOUDFLARE_NETS)


def sign_client_ip(ip: str, ts: str, secret: str) -> str:
    return hmac.new(secret.encode(), f"{ip}.{ts}".encode(), hashlib.sha256).hexdigest()


def _signed_proxy_ip(request: Request, secret: str) -> Optional[str]:
    raw_ip = (request.headers.get("x-client-ip") or "").strip()
    ts = (request.headers.get("x-client-ip-ts") or "").strip()
    sig = (request.headers.get("x-client-ip-sig") or "").strip()
    ip = _valid_ip(raw_ip)
    if not ip or not ts.isdigit() or not sig:
        return None
    if abs(time.time() - int(ts)) > _SIGNATURE_MAX_AGE_SEC:
        return None
    if not hmac.compare_digest(sign_client_ip(raw_ip, ts, secret), sig):
        return None
    return ip


def _edge_ip(request: Request) -> Optional[str]:
    for header in ("cf-connecting-ip", "true-client-ip"):
        ip = _valid_ip(request.headers.get(header))
        if ip:
            return ip
    hops = [ip for ip in (_valid_ip(h) for h in (request.headers.get("x-forwarded-for") or "").split(",")) if ip]
    for ip in reversed(hops):
        if not _is_infra_hop(ip):
            return ip
    return hops[-1] if hops else None


def resolve_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if not getattr(settings, "RATE_LIMIT_TRUST_X_FORWARDED_FOR", True):
        return peer
    secret = (getattr(settings, "CLIENT_IP_PROXY_SECRET", None) or "").strip()
    if secret:
        return _signed_proxy_ip(request, secret) or _edge_ip(request) or peer
    # Sin secreto compartido no se puede distinguir al proxy del frontend de un cliente
    # directo; usar la IP del borde agruparía a todos los usuarios del proxy en una sola.
    for hop in (request.headers.get("x-forwarded-for") or "").split(","):
        ip = _valid_ip(hop)
        if ip:
            return ip
    return peer
