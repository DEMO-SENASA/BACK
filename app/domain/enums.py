"""Enumeraciones de dominio (valores idénticos a los CHECK de la BD)."""

from enum import StrEnum


class Service(StrEnum):
    AUDITORIO = "AUDITORIO"
    COCINA = "COCINA"
    COMEDOR = "COMEDOR"
    HOSPEDAJE = "HOSPEDAJE"
    ESTACIONAMIENTO = "ESTACIONAMIENTO"


class BookingMode(StrEnum):
    HOURS = "HOURS"
    NIGHTS = "NIGHTS"


class CapacityMode(StrEnum):
    EXCLUSIVE = "EXCLUSIVE"
    POOL = "POOL"


class RequestStatus(StrEnum):
    PENDIENTE = "PENDIENTE"
    EN_REVISION = "EN_REVISION"
    OBSERVADA = "OBSERVADA"
    DERIVADA = "DERIVADA"
    APROBADA = "APROBADA"
    RECHAZADA = "RECHAZADA"
    CANCELADA = "CANCELADA"


# Estados finales: la solicitud ya no compite por el espacio.
FINAL_STATUSES = frozenset({RequestStatus.RECHAZADA, RequestStatus.CANCELADA})


class RequesterType(StrEnum):
    INTERNO = "INTERNO"
    EXTERNO = "EXTERNO"


class DocType(StrEnum):
    DNI = "DNI"
    CE = "CE"
    RUC = "RUC"
    PASAPORTE = "PASAPORTE"


class EventAction(StrEnum):
    CREATED = "CREATED"
    REVIEW_STARTED = "REVIEW_STARTED"
    OBSERVED = "OBSERVED"
    RESUBMITTED = "RESUBMITTED"
    FORWARDED = "FORWARDED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    RESCHEDULED = "RESCHEDULED"
    ASSIGNED = "ASSIGNED"
    ANONYMIZED = "ANONYMIZED"


class ActorType(StrEnum):
    USER = "USER"
    GUEST = "GUEST"
    SYSTEM = "SYSTEM"


class Role(StrEnum):
    SOLICITANTE = "SOLICITANTE"
    REVISOR = "REVISOR"
    APROBADOR = "APROBADOR"
    ADMIN = "ADMIN"


STAFF_ROLES = frozenset({Role.REVISOR, Role.APROBADOR, Role.ADMIN})
