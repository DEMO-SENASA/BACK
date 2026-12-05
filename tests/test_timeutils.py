from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.core.errors import AppError
from app.domain.timeutils import (
    LIMA,
    check_advance,
    compute_response_due,
    lodging_range,
    parse_hhmm,
    validate_hourly_slot,
)

OPEN, CLOSE = time(8, 0), time(21, 0)


def lima(day: int, h: int, m: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, h, m, tzinfo=LIMA)


def slot_error(start, end, open_=OPEN, close=CLOSE) -> str:
    with pytest.raises(AppError) as exc:
        validate_hourly_slot(start, end, open_, close)
    assert exc.value.code == "SLOT_INVALID" and exc.value.status_code == 422
    return exc.value.message


# --- validate_hourly_slot ---


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (lima(10, 8), lima(10, 21)),  # día completo, bordes inclusivos
        (lima(10, 8), lima(10, 8, 30)),  # mínimo, sin duración mínima
        (lima(10, 9, 30), lima(10, 11)),
        (lima(12, 20, 30), lima(12, 21)),  # domingo
    ],
)
def test_slot_valid(start, end):
    validate_hourly_slot(start, end, OPEN, CLOSE)


def test_slot_valid_with_utc_inputs():
    # 14:00-15:00 UTC = 09:00-10:00 Lima
    validate_hourly_slot(
        datetime(2026, 12, 10, 14, tzinfo=UTC), datetime(2026, 12, 10, 15, tzinfo=UTC), OPEN, CLOSE
    )


def test_slot_end_before_or_equal_start():
    assert "posterior" in slot_error(lima(10, 10), lima(10, 10))
    assert "posterior" in slot_error(lima(10, 11), lima(10, 10))


def test_slot_different_day():
    assert "mismo día" in slot_error(lima(10, 20), lima(11, 8))


def test_slot_utc_crossing_midnight_is_same_lima_day():
    # 23:00 Lima = 04:00 UTC del día siguiente; en Lima sigue siendo el mismo día.
    validate_hourly_slot(lima(10, 19), lima(10, 20), OPEN, CLOSE)
    with pytest.raises(AppError):  # 22:00-23:00 Lima: fuera de horario aunque sea el mismo día
        validate_hourly_slot(lima(10, 22), lima(10, 23), OPEN, CLOSE)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (lima(10, 9, 15), lima(10, 10)),
        (lima(10, 9), lima(10, 10, 45)),
        (lima(10, 9, 1), lima(10, 10)),
        (datetime(2026, 12, 10, 9, 0, 30, tzinfo=LIMA), lima(10, 10)),
    ],
)
def test_slot_not_multiple_of_30(start, end):
    assert "30 minutos" in slot_error(start, end)


def test_slot_outside_hours():
    assert "08:00 a 21:00" in slot_error(lima(10, 7, 30), lima(10, 9))
    assert "08:00 a 21:00" in slot_error(lima(10, 20), lima(10, 21, 30))
    assert "09:00 a 18:00" in slot_error(lima(10, 8), lima(10, 10), time(9, 0), time(18, 0))


def test_slot_naive_rejected():
    assert "zona horaria" in slot_error(datetime(2026, 12, 10, 9), datetime(2026, 12, 10, 10))


# --- lodging_range ---


def test_lodging_range():
    start, end = lodging_range(date(2026, 12, 10), date(2026, 12, 12), time(14), time(12))
    assert start == lima(10, 14) and end == lima(12, 12)
    assert start.utcoffset() == timedelta(hours=-5)


def test_lodging_range_across_month_end():
    start, end = lodging_range(date(2026, 12, 31), date(2027, 1, 2), time(14), time(12))
    assert end == datetime(2027, 1, 2, 12, tzinfo=LIMA) and start.day == 31


@pytest.mark.parametrize("out", [date(2026, 12, 10), date(2026, 12, 9)])
def test_lodging_range_checkout_must_be_after(out):
    with pytest.raises(AppError) as exc:
        lodging_range(date(2026, 12, 10), out, time(14), time(12))
    assert exc.value.code == "SLOT_INVALID"


# --- check_advance ---


def test_advance_ok_exact_and_more():
    now = lima(10, 9)
    check_advance(now + timedelta(minutes=1440), now, 1440)
    check_advance(now + timedelta(days=5), now, 1440)
    check_advance(now, now, 0)


@pytest.mark.parametrize(
    ("minutes", "text_"),
    [(1440, "24 horas"), (60, "1 hora"), (120, "2 horas"), (90, "90 minutos")],
)
def test_advance_too_short_message(minutes, text_):
    now = lima(10, 9)
    with pytest.raises(AppError) as exc:
        check_advance(now + timedelta(minutes=minutes - 1), now, minutes)
    err = exc.value
    assert err.code == "ADVANCE_TOO_SHORT" and err.status_code == 422
    assert text_ in err.message and err.details == {"min_advance_minutes": minutes}


def test_advance_past_start():
    with pytest.raises(AppError):
        check_advance(lima(9, 9), lima(10, 9), 0)


# --- compute_response_due ---


def due(submitted, sla=180, business=True, open_=OPEN, close=CLOSE):
    return compute_response_due(submitted, sla, open_, close, business)


def test_due_same_day():
    assert due(lima(10, 10)) == lima(10, 13)


def test_due_spec_example_evening_to_next_morning():
    assert due(lima(10, 20, 30)) == lima(11, 10, 30)


def test_due_before_opening():
    assert due(lima(10, 6)) == lima(10, 11)  # cuenta desde las 08:00


def test_due_exactly_at_close():
    assert due(lima(10, 21)) == lima(11, 11)


def test_due_at_close_minus_sla_ends_exactly_at_close():
    assert due(lima(10, 18)) == lima(10, 21)


def test_due_exactly_at_open():
    assert due(lima(10, 8)) == lima(10, 11)


def test_due_after_close():
    assert due(lima(10, 23, 45)) == lima(11, 11)


def test_due_sla_spans_several_days():
    # 2340 min = 39 h; desde el 10 a las 10:00: 11 h hoy + 13 h + 13 h = 37 h, faltan 2 h.
    assert due(lima(10, 10), sla=2340) == lima(13, 10)
    # 13 h exactas por día: desde 08:00 con 26 h termina el día 11 a las 21:00.
    assert due(lima(10, 8), sla=26 * 60) == lima(11, 21)
    assert due(lima(10, 8), sla=26 * 60 + 1) == lima(12, 8, 1)


def test_due_crosses_month_and_year():
    assert due(datetime(2026, 12, 31, 20, 30, tzinfo=LIMA)) == datetime(
        2027, 1, 1, 10, 30, tzinfo=LIMA
    )


def test_due_not_business_only_runs_continuously():
    assert due(lima(10, 20, 30), business=False) == lima(10, 23, 30)
    assert due(lima(10, 22), business=False) == lima(11, 1)


def test_due_zero_sla_is_submission():
    assert due(lima(10, 23), sla=0) == lima(10, 23)


def test_due_accepts_utc_and_returns_lima():
    result = due(datetime(2026, 12, 11, 1, 30, tzinfo=UTC))  # 20:30 Lima del 10
    assert result == lima(11, 10, 30) and result.utcoffset() == timedelta(hours=-5)


def test_due_custom_window():
    assert due(lima(10, 17), sla=120, open_=time(9), close=time(18)) == lima(11, 10)


def test_due_invalid_window():
    with pytest.raises(ValueError):
        due(lima(10, 10), open_=time(21), close=time(8))


def test_parse_hhmm():
    assert parse_hhmm("08:30") == time(8, 30)
    for bad in ("8:30", "0830", "ab:cd", "25:00", "08:60"):
        with pytest.raises(ValueError):
            parse_hhmm(bad)
