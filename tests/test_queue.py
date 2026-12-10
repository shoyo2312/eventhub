"""US-30 waiting room, US-31 admission, US-32 rate limits, and phase F caching."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import update

from app.config import settings
from app.db import SessionLocal, redis_client
from app.errors import AppError
from app.models import Show
from app.queue.router import _sign, check_admission
from tests.test_booking import hold, seat_map
from tests.test_catalog import CATEGORIES, in_days, make_event, make_venue


async def _set_show(show_id, **values) -> None:
    async with SessionLocal() as session:
        await session.execute(update(Show).where(Show.id == show_id).values(**values))
        await session.commit()


async def _join(client, headers, show_id) -> dict:
    r = await client.post(f"/shows/{show_id}/queue", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _status(client, headers, token) -> dict:
    r = await client.get(f"/queue/{token}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _rewind_queue(show_id, seconds: float) -> None:
    """Pretends the admission clock last moved `seconds` ago."""
    secs, micros = await redis_client.time()
    await redis_client.set(f"queue:{show_id}:last", str(secs + micros / 1e6 - seconds))


@pytest.fixture
async def queued(show) -> str:
    await _set_show(show, queue_enabled=True)
    return show


async def test_holds_need_admission_only_when_the_queue_is_on(client, make_user, show):
    _, h = await make_user()
    r = await client.post(f"/shows/{show}/queue", headers=h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "QUEUE_DISABLED"

    await _set_show(show, queue_enabled=True)
    seat = (await seat_map(client, show))[0]["seat_id"]
    r = await hold(client, h, show, [seat])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "NOT_ADMITTED"
    r = await hold(client, h | {"Admission-Token": "garbage"}, show, [seat])
    assert r.json()["error"]["code"] == "NOT_ADMITTED"


async def test_joining_again_keeps_the_number(client, make_user, queued):
    _, a = await make_user()
    _, b = await make_user()
    assert (await _join(client, a, queued))["number"] == 1
    assert (await _join(client, b, queued))["number"] == 2
    assert (await _join(client, a, queued))["number"] == 1


async def test_early_joiners_are_shuffled_at_on_sale_time(client, make_user, queued):
    await _set_show(queued, sale_starts_at=datetime.now(UTC) + timedelta(hours=1))
    users = [(await make_user())[1] for _ in range(30)]
    for h in users:
        joined = await _join(client, h, queued)
        assert joined["number"] is None
    status = await _status(client, users[-1], joined["queue_token"])
    assert status == {"status": "WAITING", "poll_after_ms": 10_000}

    # Holding before on-sale time is refused, queue or not.
    await _set_show(queued, queue_enabled=False)
    seat = (await seat_map(client, queued))[0]["seat_id"]
    r = await hold(client, users[0], queued, [seat])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVALID_STATE"

    await _set_show(queued, queue_enabled=True, sale_starts_at=datetime.now(UTC))
    _, late = await make_user()
    assert (await _join(client, late, queued))["number"] == 31
    numbers = [(await _join(client, h, queued))["number"] for h in users]
    assert sorted(numbers) == list(range(1, 31))
    assert numbers != list(range(1, 31))  # fails by chance once in 30! runs


async def test_admitted_at_a_fixed_rate_then_can_hold(client, make_user, queued, monkeypatch):
    monkeypatch.setattr(settings, "queue_admit_per_second", 1)
    a_user, a = await make_user()
    _, b = await make_user()
    _, c = await make_user()
    ta = (await _join(client, a, queued))["queue_token"]
    tb = (await _join(client, b, queued))["queue_token"]
    tc = (await _join(client, c, queued))["queue_token"]

    waiting = await _status(client, a, ta)
    assert waiting == {"status": "WAITING", "position": 1, "poll_after_ms": 1_000}

    await _rewind_queue(queued, 1.5)  # 1.5 seconds at 1 per second: one customer let in
    admitted = await _status(client, a, ta)
    assert admitted["status"] == "ADMITTED"
    assert admitted["admission_expires_at"].endswith("+07:00")
    assert (await _status(client, b, tb))["position"] == 1
    assert (await _status(client, c, tc))["position"] == 2

    # Someone else's queue token is not yours.
    assert (await client.get(f"/queue/{ta}", headers=b)).status_code == 404

    token = admitted["admission_token"]
    seats = [s["seat_id"] for s in await seat_map(client, queued)]
    r = await hold(client, b | {"Admission-Token": token}, queued, [seats[1]])
    assert r.json()["error"]["code"] == "NOT_ADMITTED"  # admits a, not b
    r = await hold(client, a | {"Admission-Token": token}, queued, [seats[0]])
    assert r.status_code == 201, r.text

    with pytest.raises(AppError):  # only for this show
        check_admission(token, a_user.id, uuid.uuid4())
    claims = {"typ": "admission", "sub": str(a_user.id), "show": queued}
    expired = _sign(claims | {"exp": datetime.now(UTC) - timedelta(seconds=1)})
    with pytest.raises(AppError):
        check_admission(expired, a_user.id, uuid.UUID(queued))
    # An admission token never works as an access token.
    r = await client.get("/me/tickets", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


async def test_used_up_admission_sends_you_to_the_back(client, make_user, queued, monkeypatch):
    monkeypatch.setattr(settings, "queue_admit_per_second", 1)
    a_user, a = await make_user()
    _, b = await make_user()
    ta = (await _join(client, a, queued))["queue_token"]
    await _join(client, b, queued)
    await _rewind_queue(queued, 1.5)
    assert (await _status(client, a, ta))["status"] == "ADMITTED"

    key = f"queue:{queued}:admitted"
    at = float(await redis_client.hget(key, str(a_user.id)))
    await redis_client.hset(key, str(a_user.id), str(at - 601))
    assert await _status(client, a, ta) == {"status": "EXPIRED"}
    assert (await _join(client, a, queued))["number"] == 3


async def test_hold_requests_are_rate_limited_per_user(client, make_user):
    _, a = await make_user()
    _, b = await make_user()
    missing = str(uuid.uuid4())
    for _ in range(10):
        assert (await hold(client, a, missing, [missing])).status_code == 404
    r = await hold(client, a, missing, [missing])
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"
    assert 1 <= int(r.headers["Retry-After"]) <= 60
    assert (await hold(client, b, missing, [missing])).status_code == 404  # per user


async def test_public_pages_are_cached_briefly(client, make_user, published, monkeypatch):
    monkeypatch.setattr(settings, "cache_ttl_seconds", 2)
    show = published["show_id"]
    _, h = await make_user()

    before = (await client.get(f"/shows/{show}/seats")).json()
    shows = (await client.get("/shows")).json()
    event_id = shows["items"][0]["event"]["id"]
    event = (await client.get(f"/events/{event_id}")).json()

    seat = before["sections"][0]["rows"][0]["seats"][0]["seat_id"]
    assert (await hold(client, h, show, [seat])).status_code == 201
    # Served from Redis: identical, including the stale seat and its as_of.
    assert (await client.get(f"/shows/{show}/seats")).json() == before
    assert (await client.get("/shows")).json() == shows
    assert (await client.get(f"/events/{event_id}")).json() == event

    await redis_client.flushdb()
    after = (await client.get(f"/shows/{show}/seats")).json()
    assert after["sections"][0]["rows"][0]["seats"][0]["status"] == "HELD"
    assert (await client.get("/shows")).json()["items"][0]["available_seats"] == 8

    # Unpublished events are never cached, so their organizer's view cannot leak.
    venue = await make_venue(client, published["admin"], name="Small Hall")
    draft_id, _ = await make_event(client, published["organizer"], venue["id"])
    r = await client.get(f"/events/{draft_id}", headers=published["organizer"])
    assert r.status_code == 200
    assert (await client.get(f"/events/{draft_id}")).status_code == 404


async def test_sale_must_start_before_the_show(client, published):
    org_h = published["organizer"]
    show = published["show_id"]  # starts in 30 days
    r = await client.patch(f"/shows/{show}", json={"sale_starts_at": in_days(40)}, headers=org_h)
    assert r.status_code == 422
    r = await client.patch(f"/shows/{show}", json={"sale_starts_at": in_days(1)}, headers=org_h)
    assert r.status_code == 200
    assert r.json()["sale_starts_at"].endswith("+07:00")
    r = await client.patch(f"/shows/{show}", json={"sale_starts_at": None}, headers=org_h)
    assert r.json()["sale_starts_at"] is None

    venue = await make_venue(client, published["admin"], name="Small Hall")
    event_id = (await client.post("/events", json={"title": "Another"}, headers=org_h)).json()["id"]
    body = {
        "venue_id": venue["id"],
        "starts_at": in_days(5),
        "sale_starts_at": in_days(6),
        "categories": CATEGORIES,
    }
    r = await client.post(f"/events/{event_id}/shows", json=body, headers=org_h)
    assert r.status_code == 422


async def test_redis_outage_degrades_only_the_waiting_room(client, make_user, show, monkeypatch):
    monkeypatch.setattr(settings, "cache_ttl_seconds", 2)

    def down(*args, **kwargs):
        raise RedisConnectionError("redis is down")

    for name in ("get", "set", "pipeline", "evalsha"):
        monkeypatch.setattr(redis_client, name, down)
    _, h = await make_user()
    seat = (await seat_map(client, show))[0]["seat_id"]  # cache skipped
    assert (await hold(client, h, show, [seat])).status_code == 201  # not rate limited

    await _set_show(show, queue_enabled=True)
    r = await client.post(f"/shows/{show}/queue", headers=h)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
