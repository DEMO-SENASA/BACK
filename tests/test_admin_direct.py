"""ADMIN como superusuario del flujo y aprobación directa."""

from tests.factories import make_request
from tests.test_staff import BASE, act, assignments, code_of, derived, dt, owner, staff, status_of


async def events_of(client, rid) -> list[dict]:
    return (await client.get(f"{BASE}/{rid}")).json()["events"]


async def test_admin_approves_directly_from_pending_and_review(client, db):
    pending, _ = await derived(db, "AUD", 9, 10, status="PENDIENTE")
    review, _ = await derived(db, "AUD", 11, 12, status="EN_REVISION")
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    for rid in (pending, review):
        det = (await client.get(f"{BASE}/{rid}")).json()
        assert "approve" in det["allowed_actions"] and "reject" in det["allowed_actions"]
        r = await act(client, rid, "approve", note="Ok")
        assert r.status_code == 200, r.text
        assert await status_of(db, rid) == "APROBADA"
        assert await assignments(db, rid) == [("AUD", 1, True, True)]
        approved = [e for e in await events_of(client, rid) if e["action"] == "APPROVED"]
        assert approved[0]["meta"]["direct"] is True
        assert "directa" in approved[0]["meta"]["detail"]


async def test_admin_approves_from_forwarded_not_marked_direct(client, db):
    rid, _ = await derived(db)
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    assert (await act(client, rid, "approve")).status_code == 200
    approved = [e for e in await events_of(client, rid) if e["action"] == "APPROVED"]
    assert not approved[0]["meta"].get("direct")


async def test_admin_direct_lodging_needs_rooms_and_detects_conflicts(client, db):
    uid = await owner(db)
    start, end = dt(14, 14), dt(12, 16)
    rid, _ = await make_request(
        db, uid, None, start, end, service="HOSPEDAJE", status="PENDIENTE", units=2
    )
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    assert code_of(await act(client, rid, "approve")) == "ROOMS_REQUIRED"
    free = (await client.get(f"{BASE}/{rid}")).json()["conflicts"]["free_room_ids"]
    assert len(free) >= 2
    r = await act(client, rid, "approve", room_ids=free[:2])
    assert r.status_code == 200, r.text
    assert len(await assignments(db, rid)) == 2


async def test_direct_approval_still_checks_overlaps(client, db):
    first, _ = await derived(db, "AUD", 9, 12)
    second, _ = await derived(db, "AUD", 10, 11, status="PENDIENTE")
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    assert (await act(client, first, "approve")).status_code == 200
    r = await act(client, second, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert await status_of(db, second) == "PENDIENTE"


async def test_other_roles_cannot_approve_directly(client, db):
    pending, _ = await derived(db, "AUD", 9, 10, status="PENDIENTE")
    review, _ = await derived(db, "AUD", 11, 12, status="EN_REVISION")
    derivada, _ = await derived(db, "AUD", 13, 14)
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    for rid in (pending, review, derivada):
        assert (await act(client, rid, "approve")).status_code == 403
        assert "approve" not in (await client.get(f"{BASE}/{rid}")).json()["allowed_actions"]
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    for rid in (pending, review):
        assert (await act(client, rid, "approve")).status_code == 403
    assert (await act(client, derivada, "approve")).status_code == 200


async def test_admin_cannot_approve_own_request(client, db):
    admin = await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    rid, _ = await make_request(db, admin, "AUD", dt(9), dt(10), status="PENDIENTE")
    r = await act(client, rid, "approve")
    assert r.status_code == 409 and code_of(r) == "SELF_REVIEW_NOT_ALLOWED"
    assert (await client.get(f"{BASE}/{rid}")).json()["allowed_actions"] == []


async def test_admin_allowed_actions_and_counters(client, db):
    uid = await owner(db)
    ids = {}
    for i, status in enumerate(("PENDIENTE", "EN_REVISION", "DERIVADA", "APROBADA")):
        ids[status], _ = await make_request(db, uid, "AUD", dt(8 + i), dt(9 + i), status=status)
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    actions = {
        s: (await client.get(f"{BASE}/{rid}")).json()["allowed_actions"] for s, rid in ids.items()
    }
    assert set(actions["PENDIENTE"]) == {"start-review", "observe", "approve", "reject"}
    assert set(actions["EN_REVISION"]) == {"observe", "forward", "approve", "reject"}
    assert set(actions["DERIVADA"]) == {"approve", "reject", "cancel"}
    assert set(actions["APROBADA"]) == {"cancel", "reschedule"}
    assert (await client.get(f"{BASE}/counters")).json()["mine_to_act"] == 3
