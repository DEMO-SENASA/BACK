from fastapi import Request


def get_client_ip(request: Request) -> str:
    """IP del cliente. Con `trusted_proxy_hops` > 0 usa `X-Forwarded-For` contando desde la derecha.

    Los proxies de confianza añaden su vista al final de la cabecera; lo que el cliente
    escriba a la izquierda es falsificable, por eso no se toma el primer valor.
    """
    hops = request.app.state.settings.trusted_proxy_hops
    forwarded = request.headers.get("x-forwarded-for")
    if hops > 0 and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[max(-hops, -len(parts))]
    return request.client.host if request.client else "unknown"
