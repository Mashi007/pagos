"""Rechaza peticiones demasiado grandes antes de cargarlas en memoria."""
from fastapi import HTTPException
from starlette.responses import JSONResponse

_DETALLE = "La solicitud supera el tamaño máximo permitido."


class MaxBodySizeMiddleware:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = dict(scope["headers"]).get(b"content-length", b"")
        if length.isdigit() and int(length) > self.max_bytes:
            return await JSONResponse({"detail": _DETALLE}, status_code=413)(scope, receive, send)
        total = 0

        async def limitado():
            nonlocal total
            message = await receive()
            total += len(message.get("body", b""))
            if total > self.max_bytes:
                raise HTTPException(status_code=413, detail=_DETALLE)
            return message

        await self.app(scope, limitado, send)
