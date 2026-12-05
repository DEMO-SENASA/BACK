"""Reglas de tiempo de las reservas (funciones puras, sin BD). Zona de negocio: America/Lima."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.errors import AppError

LIMA = ZoneInfo("America/Lima")
SLOT_MINUTES = 30


def to_lima(value: datetime) -> datetime:
    """Convierte a hora de Lima; un datetime sin zona se interpreta como hora de Lima."""
    if value.tzinfo is None:
        return value.replace(tzinfo=LIMA)
    return value.astimezone(LIMA)


def hhmm(value: time) -> str:
    return value.strftime("%H:%M")


def parse_hhmm(value: str) -> time:
    """Convierte "HH:MM" en `time`; ValueError si el formato no es válido."""
    if len(value) != 5 or value[2] != ":" or not (value[:2] + value[3:]).isdigit():
        raise ValueError(f"Hora inválida: {value!r}")
    return time(int(value[:2]), int(value[3:]))


def _slot_error(message: str) -> AppError:
    return AppError("SLOT_INVALID", message, 422)


def validate_hourly_slot(
    start_at: datetime, end_at: datetime, open_time: time, close_time: time
) -> None:
    """Valida un horario por horas: mismo día de Lima, bloques de 30 min y dentro del horario."""
    if start_at.tzinfo is None or end_at.tzinfo is None:
        raise _slot_error("Las fechas deben incluir zona horaria.")
    start, end = to_lima(start_at), to_lima(end_at)
    if end <= start:
        raise _slot_error("La hora de fin debe ser posterior a la de inicio.")
    if start.date() != end.date():
        raise _slot_error("El horario debe iniciar y terminar el mismo día.")
    for moment in (start, end):
        if moment.minute % SLOT_MINUTES or moment.second or moment.microsecond:
            raise _slot_error(
                "Las horas deben ser múltiplos de 30 minutos (por ejemplo 09:00 o 09:30)."
            )
    if start.time() < open_time or end.time() > close_time:
        raise _slot_error(f"El horario permitido es de {hhmm(open_time)} a {hhmm(close_time)}.")


def lodging_range(
    check_in_date: date, check_out_date: date, checkin_time: time, checkout_time: time
) -> tuple[datetime, datetime]:
    """Rango de un hospedaje: ingreso a la hora de check-in y salida a la de check-out (Lima)."""
    if check_out_date <= check_in_date:
        raise _slot_error("La fecha de salida debe ser posterior a la de ingreso.")
    return (
        datetime.combine(check_in_date, checkin_time, tzinfo=LIMA),
        datetime.combine(check_out_date, checkout_time, tzinfo=LIMA),
    )


def advance_text(minutes: int) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hora" if hours == 1 else f"{hours} horas"
    return f"{minutes} minutos"


def check_advance(start_at: datetime, now: datetime, min_minutes: int) -> None:
    """Exige que el inicio sea al menos `min_minutes` posterior a `now`."""
    if start_at - now < timedelta(minutes=min_minutes):
        raise AppError(
            "ADVANCE_TOO_SHORT",
            f"Las reservas se solicitan con al menos {advance_text(min_minutes)} de anticipación.",
            422,
            {"min_advance_minutes": min_minutes},
        )


def compute_response_due(
    submitted_at: datetime,
    sla_minutes: int,
    open_time: time,
    close_time: time,
    business_only: bool,
) -> datetime:
    """Vencimiento del plazo de respuesta (SLA).

    Con `business_only` solo cuentan los minutos dentro de [open_time, close_time) de cada día
    (todos los días); si no, son minutos corridos. Devuelve un datetime con zona de Lima.
    """
    start = to_lima(submitted_at)
    if sla_minutes <= 0:
        return start
    if not business_only:
        return start + timedelta(minutes=sla_minutes)
    if open_time >= close_time:
        raise ValueError("open_time debe ser anterior a close_time")
    remaining = timedelta(minutes=sla_minutes)
    current = start
    while True:
        day_open = datetime.combine(current.date(), open_time, tzinfo=LIMA)
        day_close = datetime.combine(current.date(), close_time, tzinfo=LIMA)
        if current < day_open:
            current = day_open
        if current >= day_close:
            current = datetime.combine(current.date() + timedelta(days=1), open_time, tzinfo=LIMA)
            continue
        available = day_close - current
        if remaining <= available:
            return current + remaining
        remaining -= available
        current = datetime.combine(current.date() + timedelta(days=1), open_time, tzinfo=LIMA)
