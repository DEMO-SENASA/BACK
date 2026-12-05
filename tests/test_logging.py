import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.email.outbox import enqueue_email


def test_configure_logging_is_idempotent(make_app):
    make_app()
    make_app()
    logger = logging.getLogger("app")
    assert logger.level == logging.INFO
    assert not logger.propagate
    assert [h for h in logger.handlers if h.get_name() == "app-console"] != []
    assert len([h for h in logger.handlers if h.get_name() == "app-console"]) == 1


def test_enqueue_email_logs_code_in_local(make_app, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "local")
    from app.core.config import get_settings

    get_settings.cache_clear()
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Capture()
    logging.getLogger("app").addHandler(handler)
    try:
        enqueue_email(
            AsyncSession(),
            to="a@b.pe",
            template="GUEST_CODE",
            context={"verification_code": "123456", "minutes": 10},
            payload={"code": "123456"},
            request_id=uuid.uuid4(),
        )
    finally:
        logging.getLogger("app").removeHandler(handler)
        get_settings.cache_clear()
    assert any("123456" in r.getMessage() for r in records)
