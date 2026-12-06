import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_BODY = json.dumps(
    {
        "error": {
            "code": "PAYLOAD_TOO_LARGE",
            "message": "El contenido enviado supera el tamaño permitido.",
            "details": None,
        }
    }
).encode()


class BodyLimitMiddleware:
    """Rechaza con 413 los cuerpos que superan el límite, sin leerlos completos.

    Revisa `Content-Length` y además cuenta los bytes recibidos (cuerpos chunked o con
    `Content-Length` falso) cortando la lectura antes de que se parsee el multipart.
    """

    def __init__(
        self, app: ASGIApp, max_body_bytes: int, path_limits: dict[str, int] | None = None
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.path_limits = path_limits or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.path_limits.get(scope["path"], self.max_body_bytes)
        state = {"started": False, "rejected": False, "received": 0}

        async def reject() -> None:
            if state["started"] or state["rejected"]:
                return
            state["rejected"] = True
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(_BODY)).encode()),
                        (b"connection", b"close"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _BODY})

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await reject()
            return

        async def limited_receive() -> Message:
            if state["rejected"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    await reject()
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if state["rejected"]:
                return  # la respuesta 413 ya salió; se ignora lo que produzca la app
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
