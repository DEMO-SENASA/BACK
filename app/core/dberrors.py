from sqlalchemy.exc import DBAPIError

CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
FK_VIOLATION = "23503"
EXCLUSION_VIOLATION = "23P01"


def pg_sqlstate(exc: DBAPIError) -> str | None:
    """Código SQLSTATE de PostgreSQL de un error de BD (None si no se puede determinar)."""
    return getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
