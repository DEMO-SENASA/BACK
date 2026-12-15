import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import Request

from app.core.client_ip import get_client_ip
from app.core.errors import AppError

_SWEEP_EVERY = 200  # cada cuántas llamadas se limpian las claves vencidas


class RateLimiter:
    """Ventana deslizante en memoria por clave (válido para una sola instancia)."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._windows: dict[str, int] = {}
        self._calls = 0

    def hit(self, key: str, limit: int, window_seconds: int) -> bool:
        """Registra un intento; False si se superó el límite."""
        now = time.monotonic()
        self._calls += 1
        if self._calls % _SWEEP_EVERY == 0:
            self._sweep(now)
        self._windows[key] = window_seconds
        hits = self._hits[key]
        while hits and now - hits[0] > window_seconds:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    def _sweep(self, now: float) -> None:
        """Elimina las claves sin marcas vigentes (evita crecer sin límite)."""
        for key in [
            k
            for k, hits in self._hits.items()
            if not hits or now - hits[-1] > self._windows.get(k, 0)
        ]:
            del self._hits[key]
            self._windows.pop(key, None)

    def reset(self) -> None:
        self._hits.clear()
        self._windows.clear()


limiter = RateLimiter()


def rate_limit(name: str, limit: int, window_seconds: int) -> Callable[[Request], None]:
    """Dependencia: `Depends(rate_limit("login", 10, 60))`, por IP y nombre."""

    def dependency(request: Request) -> None:
        ip = get_client_ip(request)
        if not limiter.hit(f"{name}:{ip}", limit, window_seconds):
            raise AppError(
                "RATE_LIMITED",
                "Demasiados intentos. Intenta nuevamente en unos minutos.",
                429,
            )

    return dependency
