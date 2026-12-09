"""US-10 hold, US-11 ticket limit, US-12 release, US-13 expiry."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, update

from app.db import SessionLocal
from app.models import Hold, HoldSeat, ShowSeat
from app.worker import release_expired_holds
from tests.test_catalog import make_event, make_venue, publish


@pytest.fixture
async def show(client, make_user) -> str:
    """A published show with 9 seats: A-1-1..3 and A-2-1..2 are VIP, B-1-1..4 Standard."""
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    venue = await make_venue(client, admin_h)
    event_id, [show] = await make_event(client, org_h, venue["id"])
    await publish(client, event_id, org_h, admin_h)
    return show["id"]


async def seat_map(client, show_id) -> list[dict]:
    r = await client.get(f"/shows/{show_id}/seats")
    return [seat for s in r.json()["sections"] for row in s["rows"] for seat in row["seats"]]


async def statuses(client, show_id) -> list[str]:
    return [s["status"] for s in await seat_map(client, show_id)]


async def hold(client, headers, show_id, seat_ids, key=None):
    return await client.post(
        "/holds",
        json={"show_id": show_id, "seat_ids": seat_ids},
        headers=headers | {"Idempotency-Key": key or str(uuid.uuid4())},
    )


async def _set_hold(hold_id, **values) -> None:
    async with SessionLocal() as session:
        await session.execute(update(Hold).where(Hold.id == hold_id).values(**values))
        await session.commit()


def _past() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=1)


async def test_hold_replay_release(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]

    r = await hold(client, h, show, seats[:2], key="tab-1")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "HELD"
    assert [s["seat_id"] for s in body["seats"]] == seats[:2]
    assert body["estimated_total"] == 2 * 2_500_000
    assert body["expires_at"].endswith("+07:00")
    assert (await statuses(client, show))[:3] == ["HELD", "HELD", "AVAILABLE"]

    replay = await hold(client, h, show, seats[:2], key="tab-1")
    assert replay.status_code == 201
    assert replay.json()["id"] == body["id"]

    r = await hold(client, h, show, seats[2:3])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ACTIVE_HOLD_EXISTS"
    assert r.json()["error"]["details"]["hold_id"] == body["id"]

    # Another customer's hold is not revealed.
    _, other_h = await make_user()
    assert (await client.get(f"/holds/{body['id']}", headers=other_h)).status_code == 404
    assert (await client.delete(f"/holds/{body['id']}", headers=other_h)).status_code == 404
    assert (await client.get(f"/holds/{body['id']}", headers=h)).json()["status"] == "HELD"

    assert (await client.delete(f"/holds/{body['id']}", headers=h)).status_code == 204
    assert set(await statuses(client, show)) == {"AVAILABLE"}
    r = await client.delete(f"/holds/{body['id']}", headers=h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "HOLD_NOT_ACTIVE"
    assert (await hold(client, h, show, seats[2:3])).status_code == 201


async def test_paying_hold_cannot_be_released(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    hold_id = (await hold(client, h, show, seats[:1])).json()["id"]
    await _set_hold(hold_id, status="PAYING")
    r = await client.delete(f"/holds/{hold_id}", headers=h)
    assert r.json()["error"]["code"] == "HOLD_NOT_ACTIVE"
    assert (await statuses(client, show))[0] == "HELD"


async def test_hold_is_all_or_nothing(client, make_user, show):
    _, a_h = await make_user()
    _, b_h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    assert (await hold(client, a_h, show, seats[:1])).status_code == 201

    r = await hold(client, b_h, show, [seats[1], seats[0]])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SEAT_UNAVAILABLE"
    assert r.json()["error"]["details"]["seat_ids"] == [seats[0]]
    assert (await statuses(client, show))[:2] == ["HELD", "AVAILABLE"]


async def test_hold_validation(client, make_user, show):
    _, h = await make_user()
    _, org_h = await make_user("organizer")
    seat = (await seat_map(client, show))[0]["seat_id"]

    for seat_ids in ([], [seat, seat], [str(uuid.uuid4()) for _ in range(9)], [str(uuid.uuid4())]):
        r = await hold(client, h, show, seat_ids)
        assert r.status_code == 422, seat_ids
        assert r.json()["error"]["code"] == "VALIDATION_ERROR"

    r = await client.post("/holds", json={"show_id": show, "seat_ids": [seat]}, headers=h)
    assert r.status_code == 422  # no Idempotency-Key
    assert (await hold(client, org_h, show, [seat])).status_code == 403
    assert (await hold(client, h, str(uuid.uuid4()), [seat])).status_code == 404
    assert set(await statuses(client, show)) == {"AVAILABLE"}


async def test_ticket_limit_counts_bought_seats(client, make_user, show):
    user, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    async with SessionLocal() as session:  # 6 tickets already bought
        hold_id = await session.scalar(
            insert(Hold)
            .values(
                user_id=user.id,
                show_id=show,
                status="CONFIRMED",
                qty=6,
                expires_at=_past(),
                idempotency_key="bought",
            )
            .returning(Hold.id)
        )
        await session.execute(
            insert(HoldSeat),
            [{"hold_id": hold_id, "show_id": show, "seat_id": s} for s in seats[:6]],
        )
        await session.execute(
            update(ShowSeat)
            .where(ShowSeat.show_id == show, ShowSeat.seat_id.in_(seats[:6]))
            .values(status="SOLD", hold_id=hold_id)
        )
        await session.commit()

    r = await hold(client, h, show, seats[6:9])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "PURCHASE_LIMIT_EXCEEDED"
    assert r.json()["error"]["details"]["remaining"] == 2
    assert (await statuses(client, show))[6:] == ["AVAILABLE"] * 3
    assert (await hold(client, h, show, seats[6:8])).status_code == 201


async def test_two_tabs_cannot_exceed_limit(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    results = await asyncio.gather(
        hold(client, h, show, seats[:5]), hold(client, h, show, seats[5:])
    )
    assert sorted(r.status_code for r in results) == [201, 409]
    assert (await statuses(client, show)).count("HELD") in (4, 5)


async def test_expired_holds_are_released(client, make_user, show):
    _, a_h = await make_user()
    _, b_h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]

    # The customer's own overdue hold does not block a new one, even before the job runs.
    first = (await hold(client, a_h, show, seats[:1])).json()["id"]
    await _set_hold(first, expires_at=_past())
    second = (await hold(client, a_h, show, seats[:2])).json()["id"]
    assert (await client.get(f"/holds/{first}", headers=a_h)).json()["status"] == "EXPIRED"

    paying = (await hold(client, b_h, show, seats[2:3])).json()["id"]
    await _set_hold(second, expires_at=_past())
    await _set_hold(paying, status="PAYING", expires_at=_past())

    assert await release_expired_holds() == 1
    assert (await client.get(f"/holds/{second}", headers=a_h)).json()["status"] == "EXPIRED"
    # PAYING is left for reconciliation (US-23): the customer may already have paid.
    assert (await statuses(client, show))[:3] == ["AVAILABLE", "AVAILABLE", "HELD"]
    async with SessionLocal() as session:
        assert await session.scalar(select(Hold.status).where(Hold.id == paying)) == "PAYING"
    assert await release_expired_holds() == 0


async def test_only_one_of_100_concurrent_holds_wins(client, make_user, show):
    """flows.md section 6: 100 customers, one seat, 50 rounds, exactly one winner each time."""
    users = [(await make_user())[1] for _ in range(100)]
    seat = (await seat_map(client, show))[0]["seat_id"]
    for _ in range(50):
        results = await asyncio.gather(*(hold(client, h, show, [seat]) for h in users))
        codes = [r.status_code for r in results]
        assert codes.count(201) == 1, codes
        assert {r.json()["error"]["code"] for r in results if r.status_code != 201} == {
            "SEAT_UNAVAILABLE"
        }
        winner = codes.index(201)
        r = await client.delete(f"/holds/{results[winner].json()['id']}", headers=users[winner])
        assert r.status_code == 204
