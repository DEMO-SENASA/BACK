import hashlib
import hmac
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.errors import AppError

_hasher = PasswordHasher()
_ALGORITHM = "HS256"
_REQUIRED_CLAIMS = ("exp", "iat", "sub", "typ", "sid", "auth_time")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def check_password_policy(password: str) -> None:
    """Mínimo 10 caracteres, con al menos una letra y un número."""
    if len(password) < 10 or not re.search(r"[^\W\d_]", password) or not re.search(r"\d", password):
        raise AppError(
            "WEAK_PASSWORD",
            "La contraseña debe tener al menos 10 caracteres, con letras y números.",
            422,
        )


def issue_session_token(
    sub: str,
    typ: str,
    secret: str,
    idle: timedelta,
    max_age: timedelta,
    *,
    sid: str | None = None,
    auth_time: float | None = None,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Emite (o renueva, si se pasan `sid` y `auth_time`) un token de sesión.

    exp = min(ahora + inactividad, inicio + máximo absoluto). Devuelve (token, exp).
    """
    now = now or datetime.now(UTC)
    start = auth_time if auth_time is not None else now.timestamp()
    exp_ts = min(
        int(now.timestamp()) + int(idle.total_seconds()), int(start + max_age.total_seconds())
    )
    claims = {
        "sub": sub,
        "typ": typ,
        "sid": sid or str(uuid.uuid4()),
        # float: se compara con `sessions_valid_after` sin ambigüedad en el mismo segundo
        "auth_time": start,
        "iat": int(now.timestamp()),
        "exp": exp_ts,
    }
    return jwt.encode(claims, secret, algorithm=_ALGORITHM), datetime.fromtimestamp(exp_ts, UTC)


def decode_session_token(
    token: str, secret: str, typ: str, *, verify_exp: bool = True
) -> dict | None:
    """Claims de un token de sesión válido, o None si es inválido (firma, tipo o sin sid/auth_time).

    Un token vigente en firma pero vencido lanza SESSION_EXPIRED (401), salvo `verify_exp=False`.
    """
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[_ALGORITHM],
            options={"require": list(_REQUIRED_CLAIMS), "verify_exp": verify_exp},
        )
    except jwt.ExpiredSignatureError:
        claims = _decode_ignoring_exp(token, secret)
        if _valid_claims(claims, typ):
            raise AppError("SESSION_EXPIRED", "Tu sesión venció. Vuelve a ingresar.", 401) from None
        return None
    except jwt.PyJWTError:
        return None
    return claims if _valid_claims(claims, typ) else None


def _decode_ignoring_exp(token: str, secret: str) -> dict | None:
    try:
        return jwt.decode(token, secret, algorithms=[_ALGORITHM], options={"verify_exp": False})
    except jwt.PyJWTError:
        return None


def _valid_claims(claims: dict | None, typ: str) -> bool:
    return (
        claims is not None
        and all(k in claims for k in _REQUIRED_CLAIMS)
        and claims.get("typ") == typ
        and isinstance(claims.get("sid"), str)
        and isinstance(claims.get("auth_time"), int | float)
    )


def derive_key(secret: str, context: str) -> bytes:
    """Clave por uso: HMAC-SHA256 del contexto con el secreto (separa usos del mismo secreto)."""
    return hmac.new(secret.encode(), context.encode(), hashlib.sha256).digest()


def hash_guest_code(secret: str, email: str, code: str) -> str:
    """HMAC-SHA256 con clave propia (un sha256 simple de 6 dígitos se fuerza)."""
    key = derive_key(secret, "guest-code")
    return hmac.new(key, f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def hash_login_ip(secret: str, ip: str) -> str:
    """HMAC de la IP para el control de intentos de login (la IP no se guarda en claro)."""
    return hmac.new(derive_key(secret, "login-ip"), ip.encode(), hashlib.sha256).hexdigest()


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
