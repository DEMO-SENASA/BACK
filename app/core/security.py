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


def create_access_token(user_id: uuid.UUID, secret: str, minutes: int) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
        "typ": "access",
    }
    return jwt.encode(claims, secret, algorithm=_ALGORITHM)


def _decode(token: str, secret: str, typ: str) -> dict | None:
    try:
        claims = jwt.decode(token, secret, algorithms=[_ALGORITHM], options={"require": ["exp"]})
    except jwt.PyJWTError:
        return None
    return claims if claims.get("typ") == typ else None


def decode_token(token: str, secret: str) -> dict | None:
    """Devuelve los claims de un token de acceso válido, o None."""
    return _decode(token, secret, "access")


def create_guest_token(email: str, secret: str, minutes: int) -> str:
    now = datetime.now(UTC)
    claims = {"sub": email, "iat": now, "exp": now + timedelta(minutes=minutes), "typ": "guest"}
    return jwt.encode(claims, secret, algorithm=_ALGORITHM)


def decode_guest_token(token: str, secret: str) -> dict | None:
    return _decode(token, secret, "guest")


def hash_guest_code(secret: str, email: str, code: str) -> str:
    """HMAC-SHA256 con el secreto de la app (un sha256 simple de 6 dígitos se fuerza)."""
    return hmac.new(secret.encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
