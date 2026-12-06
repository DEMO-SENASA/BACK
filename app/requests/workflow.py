"""Máquina de estados de las solicitudes (§4), reutilizable por el solicitante y el personal."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.core.errors import AppError
from app.domain.enums import ActorType, EventAction, Role
from app.domain.enums import RequestStatus as S
from app.requests.models import RequestEvent, ReservationRequest
from app.spaces.models import RequestAssignment


@dataclass(frozen=True)
class Actor:
    """Quien ejecuta una acción: usuario interno (solicitante o personal) o invitado."""

    type: ActorType
    user: User | None = None
    email: str | None = None

    @classmethod
    def of_user(cls, user: User) -> "Actor":
        return cls(ActorType.USER, user=user, email=user.email)

    @classmethod
    def of_guest(cls, email: str) -> "Actor":
        return cls(ActorType.GUEST, email=email)

    @property
    def user_id(self) -> uuid.UUID | None:
        return self.user.id if self.user else None


@dataclass(frozen=True)
class Transition:
    event: EventAction
    to_status: S
    # Estado de origen -> rol requerido (None = el solicitante dueño de la solicitud).
    allowed: Mapping[S, Role | None]
    reason_required: bool = False


_REQ = None  # el solicitante
TRANSITIONS: dict[str, Transition] = {
    "start-review": Transition(
        EventAction.REVIEW_STARTED, S.EN_REVISION, {S.PENDIENTE: Role.REVISOR}
    ),
    "observe": Transition(
        EventAction.OBSERVED,
        S.OBSERVADA,
        {S.PENDIENTE: Role.REVISOR, S.EN_REVISION: Role.REVISOR},
        reason_required=True,
    ),
    "resubmit": Transition(EventAction.RESUBMITTED, S.PENDIENTE, {S.OBSERVADA: _REQ}),
    "forward": Transition(EventAction.FORWARDED, S.DERIVADA, {S.EN_REVISION: Role.REVISOR}),
    # Desde PENDIENTE/EN_REVISION solo ADMIN: aprobación directa, sin derivar.
    "approve": Transition(
        EventAction.APPROVED,
        S.APROBADA,
        {S.PENDIENTE: Role.ADMIN, S.EN_REVISION: Role.ADMIN, S.DERIVADA: Role.APROBADOR},
    ),
    "reject": Transition(
        EventAction.REJECTED,
        S.RECHAZADA,
        {S.PENDIENTE: Role.REVISOR, S.EN_REVISION: Role.REVISOR, S.DERIVADA: Role.APROBADOR},
        reason_required=True,
    ),
    "cancel": Transition(
        EventAction.CANCELLED,
        S.CANCELADA,
        {s: _REQ for s in (S.PENDIENTE, S.EN_REVISION, S.OBSERVADA, S.DERIVADA, S.APROBADA)},
        reason_required=True,
    ),
    "cancel-staff": Transition(
        EventAction.CANCELLED,
        S.CANCELADA,
        {S.APROBADA: Role.APROBADOR, S.DERIVADA: Role.APROBADOR},
        reason_required=True,
    ),
    "reschedule": Transition(
        EventAction.RESCHEDULED, S.APROBADA, {S.APROBADA: Role.APROBADOR}, reason_required=True
    ),
}


def role_permits(required: Role | None, roles: set[str]) -> bool:
    """El rol exigido, o ADMIN (superusuario del flujo), permite la acción del personal."""
    return required is not None and (str(required) in roles or str(Role.ADMIN) in roles)


class RequestWorkflow:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, request_id: uuid.UUID) -> ReservationRequest:
        """Relee la solicitud con `SELECT … FOR UPDATE` (serializa acciones concurrentes)."""
        req = await self.session.scalar(
            select(ReservationRequest)
            .where(ReservationRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if req is None:
            raise AppError("REQUEST_NOT_FOUND", "La solicitud no existe.", 404)
        return req

    @staticmethod
    def required_role(action: str, status: str) -> Role | None:
        """Rol que exige `action` desde `status` (None = solicitante)."""
        return TRANSITIONS[action].allowed[S(status)]

    @staticmethod
    def ensure_allowed(req: ReservationRequest, action: str) -> Transition:
        """409 si la solicitud está anonimizada o el estado actual no admite la acción."""
        if req.anonymized_at is not None:
            raise AppError(
                "REQUEST_ANONYMIZED", "La solicitud fue anonimizada y no admite acciones.", 409
            )
        tr = TRANSITIONS[action]
        if S(req.status) not in tr.allowed:
            raise AppError(
                "INVALID_TRANSITION",
                f"La solicitud está en estado {req.status} y no admite esta acción.",
                409,
                {"status": req.status, "action": action},
            )
        return tr

    @staticmethod
    def ensure_not_own(req: ReservationRequest, actor: Actor) -> None:
        """El personal no actúa sobre sus propias solicitudes."""
        if actor.user_id is not None and req.user_id == actor.user_id:
            raise AppError(
                "SELF_REVIEW_NOT_ALLOWED",
                "No puedes gestionar una solicitud propia.",
                409,
            )

    async def release_assignments(self, request_id: uuid.UUID, now: datetime) -> None:
        await self.session.execute(
            update(RequestAssignment)
            .where(
                RequestAssignment.request_id == request_id, RequestAssignment.released_at.is_(None)
            )
            .values(released_at=now)
        )

    def add_event(
        self,
        req: ReservationRequest,
        action: EventAction,
        actor: Actor,
        *,
        from_status: str | None,
        to_status: str | None,
        reason: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> RequestEvent:
        """Registra un evento (sin datos personales en `meta`)."""
        event = RequestEvent(
            request_id=req.id,
            action=action,
            from_status=from_status,
            to_status=to_status,
            actor_type=actor.type,
            actor_user_id=actor.user_id,
            reason=reason,
            meta=meta or {},
        )
        self.session.add(event)
        return event

    async def transition(
        self,
        req: ReservationRequest,
        action: str,
        actor: Actor,
        reason: str | None = None,
        meta: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> RequestEvent:
        """Aplica la transición `action` (la solicitud ya bloqueada con `lock`).

        No hace commit: el llamador confirma la transacción completa (cambios + correos).
        """
        now = now or datetime.now(UTC)
        tr = self.ensure_allowed(req, action)
        reason = reason.strip() if reason else None
        if tr.reason_required and not reason:
            raise AppError("REASON_REQUIRED", "Debes indicar el motivo.", 422)
        from_status = req.status
        req.status = tr.to_status
        if tr.event in (EventAction.APPROVED, EventAction.REJECTED):
            req.decided_at, req.decided_by, req.decision_reason = now, actor.user_id, reason
        if tr.to_status == S.CANCELADA:
            req.cancelled_at, req.cancel_reason = now, reason
            await self.release_assignments(req.id, now)
        event = self.add_event(
            req,
            tr.event,
            actor,
            from_status=from_status,
            to_status=tr.to_status,
            reason=reason,
            meta=meta,
        )
        await self.session.flush()
        return event
