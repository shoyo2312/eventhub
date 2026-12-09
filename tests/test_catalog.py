"""US-01 browse, US-02 seat map, US-03 create, US-04 review, US-05 poster, US-08 revenue."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select, update

from app.db import SessionLocal
from app.models import Hold, HoldSeat, Order, ShowSeat, Ticket

VENUE = {
    "name": "My Dinh Stadium",
    "city": "Hanoi",
    "address": "1 Le Duc Tho",
    "sections": [
        {"section": "A", "rows": [{"row_label": "1", "seats": 3}, {"row_label": "2", "seats": 2}]},
        {"section": "B", "rows": [{"row_label": "1", "seats": 4}]},
    ],
}
CATEGORIES = [
    {"name": "VIP", "price": 2_500_000, "sections": ["A"]},
    {"name": "Standard", "price": 800_000, "sections": ["B"]},
]


def in_days(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


async def make_venue(client, admin_h, **overrides) -> dict:
    r = await client.post("/admin/venues", json=VENUE | overrides, headers=admin_h)
    assert r.status_code == 201, r.text
    return r.json()


async def make_event(client, org_h, venue_id, days=(30,)) -> tuple[str, list[dict]]:
    r = await client.post("/events", json={"title": "Year-End Concert"}, headers=org_h)
    assert r.status_code == 201, r.text
    event_id = r.json()["id"]
    shows = []
    for d in days:
        body = {"venue_id": venue_id, "starts_at": in_days(d), "categories": CATEGORIES}
        r = await client.post(f"/events/{event_id}/shows", json=body, headers=org_h)
        assert r.status_code == 201, r.text
        shows.append(r.json())
    return event_id, shows


async def publish(client, event_id, org_h, admin_h) -> None:
    assert (await client.post(f"/events/{event_id}/submit", headers=org_h)).status_code == 200
    r = await client.post(f"/admin/events/{event_id}/approve", headers=admin_h)
    assert r.status_code == 200, r.text


async def test_organizer_to_customer_happy_path(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    venue = await make_venue(client, admin_h)
    assert venue["total_seats"] == 9
    assert [s["section"] for s in venue["sections"]] == ["A", "B"]

    event_id, [show] = await make_event(client, org_h, venue["id"])
    assert show["starts_at"].endswith("+07:00")

    # DRAFT: hidden from the public, visible to its organizer.
    assert (await client.get(f"/events/{event_id}")).status_code == 404
    assert (await client.get(f"/events/{event_id}", headers=org_h)).json()["status"] == "DRAFT"
    assert (await client.get(f"/shows/{show['id']}/seats")).status_code == 404

    assert (await client.post(f"/events/{event_id}/submit", headers=org_h)).status_code == 200
    queue = (await client.get("/admin/events", headers=admin_h)).json()["items"]
    assert [e["id"] for e in queue] == [event_id]
    r = await client.post(f"/admin/events/{event_id}/approve", headers=admin_h)
    assert r.json()["status"] == "PUBLISHED"
    assert r.json()["published_at"] is not None

    listed = (await client.get("/shows")).json()
    assert [i["show_id"] for i in listed["items"]] == [show["id"]]
    assert listed["items"][0]["min_price"] == 800_000
    assert listed["items"][0]["available_seats"] == 9
    assert listed["next_cursor"] is None

    seat_map = (await client.get(f"/shows/{show['id']}/seats")).json()
    assert [s["section"] for s in seat_map["sections"]] == ["A", "B"]
    row_a1 = seat_map["sections"][0]["rows"][0]
    assert row_a1["row_label"] == "1"
    assert [s["number"] for s in row_a1["seats"]] == [1, 2, 3]
    statuses = {
        s["status"] for sec in seat_map["sections"] for r in sec["rows"] for s in r["seats"]
    }
    assert statuses == {"AVAILABLE"}


async def test_submit_needs_a_show_and_only_admins_review(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    event_id = (await client.post("/events", json={"title": "Empty"}, headers=org_h)).json()["id"]

    r = await client.post(f"/events/{event_id}/submit", headers=org_h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVALID_STATE"

    venue = await make_venue(client, admin_h)
    event_id, _ = await make_event(client, org_h, venue["id"])
    await client.post(f"/events/{event_id}/submit", headers=org_h)
    r = await client.post(f"/admin/events/{event_id}/approve", headers=org_h)
    assert r.status_code == 403


async def test_every_section_needs_exactly_one_category(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    venue = await make_venue(client, admin_h)
    event_id = (await client.post("/events", json={"title": "X"}, headers=org_h)).json()["id"]

    for categories in (
        [{"name": "VIP", "price": 1, "sections": ["A"]}],  # B missing
        [
            {"name": "VIP", "price": 1, "sections": ["A", "B"]},
            {"name": "Std", "price": 1, "sections": ["B"]},  # B twice
        ],
        [{"name": "VIP", "price": 1, "sections": ["A", "B", "Z"]}],  # Z does not exist
    ):
        body = {"venue_id": venue["id"], "starts_at": in_days(5), "categories": categories}
        r = await client.post(f"/events/{event_id}/shows", json=body, headers=org_h)
        assert r.status_code == 422, categories
        assert r.json()["error"]["code"] == "VALIDATION_ERROR"

    past = {"venue_id": venue["id"], "starts_at": in_days(-1), "categories": CATEGORIES}
    r = await client.post(f"/events/{event_id}/shows", json=past, headers=org_h)
    assert r.status_code == 422


async def test_organizers_only_touch_their_own_events(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    _, other_h = await make_user("organizer")
    _, customer_h = await make_user("customer")
    venue = await make_venue(client, admin_h)
    event_id, [show] = await make_event(client, org_h, venue["id"])

    r = await client.post("/events", json={"title": "X"}, headers=customer_h)
    assert r.status_code == 403
    # Another organizer cannot even see a DRAFT event...
    r = await client.patch(f"/events/{event_id}", json={"title": "Hijack"}, headers=other_h)
    assert r.status_code == 404
    await publish(client, event_id, org_h, admin_h)
    # ...and gets 403 once it is public.
    r = await client.patch(f"/events/{event_id}", json={"title": "Hijack"}, headers=other_h)
    assert r.status_code == 403
    r = await client.patch(f"/shows/{show['id']}", json={"queue_enabled": True}, headers=other_h)
    assert r.status_code == 403
    assert (await client.get(f"/shows/{show['id']}/revenue", headers=other_h)).status_code == 404


async def test_reject_then_edit_goes_back_to_draft(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    venue = await make_venue(client, admin_h)
    event_id, _ = await make_event(client, org_h, venue["id"])
    await client.post(f"/events/{event_id}/submit", headers=org_h)

    # Only DRAFT/REJECTED can be edited, and that includes the poster.
    r = await client.patch(f"/events/{event_id}", json={"title": "New"}, headers=org_h)
    assert r.status_code == 409
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = await client.post(
        f"/events/{event_id}/poster", files={"file": ("p.png", png, "image/png")}, headers=org_h
    )
    assert r.json()["error"]["code"] == "INVALID_STATE"

    # The admin can check shows and prices before deciding; other users cannot.
    r = await client.get(f"/events/{event_id}", headers=admin_h)
    assert r.status_code == 200
    assert r.json()["shows"][0]["categories"]
    _, customer_h = await make_user()
    assert (await client.get(f"/events/{event_id}", headers=customer_h)).status_code == 404

    r = await client.post(f"/admin/events/{event_id}/reject", json={}, headers=admin_h)
    assert r.status_code == 422
    r = await client.post(
        f"/admin/events/{event_id}/reject", json={"reason": "Poster missing"}, headers=admin_h
    )
    assert r.json()["status"] == "REJECTED"
    assert r.json()["reject_reason"] == "Poster missing"

    r = await client.patch(f"/events/{event_id}", json={"title": "Fixed"}, headers=org_h)
    assert r.status_code == 200
    assert r.json()["status"] == "DRAFT"
    assert r.json()["title"] == "Fixed"

    r = await client.post(f"/admin/events/{event_id}/approve", headers=admin_h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVALID_STATE"

    # Once approved, the old rejection note is gone from the public page.
    await publish(client, event_id, org_h, admin_h)
    r = await client.get(f"/events/{event_id}")
    assert r.json()["status"] == "PUBLISHED"
    assert r.json()["reject_reason"] is None
    # A stale token on a public endpoint is treated as anonymous, not 401.
    r = await client.get(f"/events/{event_id}", headers={"Authorization": "Bearer expired"})
    assert r.status_code == 200


async def test_list_shows_filters_and_paginates(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    hanoi = await make_venue(client, admin_h)
    saigon = await make_venue(client, admin_h, name="Phu Tho", city="Ho Chi Minh City")
    event_id, hanoi_shows = await make_event(client, org_h, hanoi["id"], days=(10, 20, 30))
    other_id, [saigon_show] = await make_event(client, org_h, saigon["id"], days=(15,))
    await make_event(client, org_h, hanoi["id"], days=(12,))  # stays DRAFT, never listed
    await publish(client, event_id, org_h, admin_h)
    await publish(client, other_id, org_h, admin_h)

    seen, cursor = [], None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await client.get("/shows", params=params)).json()
        assert len(page["items"]) <= 2
        seen += [i["show_id"] for i in page["items"]]
        if not (cursor := page["next_cursor"]):
            break
    expected = [hanoi_shows[0]["id"], saigon_show["id"], hanoi_shows[1]["id"], hanoi_shows[2]["id"]]
    assert seen == expected

    r = await client.get("/shows", params={"city": "Ho Chi Minh City"})
    assert [i["show_id"] for i in r.json()["items"]] == [saigon_show["id"]]
    r = await client.get("/shows", params={"to": in_days(16)})
    assert [i["show_id"] for i in r.json()["items"]] == [hanoi_shows[0]["id"], saigon_show["id"]]
    assert (await client.get("/shows", params={"cursor": "garbage"})).status_code == 422


async def test_poster_upload_checks_content_and_size(client, make_user):
    _, org_h = await make_user("organizer")
    event_id = (await client.post("/events", json={"title": "X"}, headers=org_h)).json()["id"]
    url = f"/events/{event_id}/poster"

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    r = await client.post(url, files={"file": ("p.png", png, "image/png")}, headers=org_h)
    assert r.status_code == 200
    assert r.json()["poster_url"].endswith(".png")

    # A text file renamed to .jpg is still rejected.
    r = await client.post(url, files={"file": ("p.jpg", b"hello", "image/jpeg")}, headers=org_h)
    assert r.json()["error"]["code"] == "UNSUPPORTED_FILE"

    big = b"\xff\xd8\xff" + b"\x00" * (5 * 1024 * 1024)
    r = await client.post(url, files={"file": ("big.jpg", big, "image/jpeg")}, headers=org_h)
    assert r.json()["error"]["code"] == "FILE_TOO_LARGE"


async def _sell_one_seat(show_id: str, customer_id) -> None:
    """Writes what phases C/D will produce for one paid seat: hold, order, ticket."""
    async with SessionLocal() as session:
        seat = (
            await session.execute(select(ShowSeat).where(ShowSeat.show_id == show_id).limit(1))
        ).scalar_one()
        hold_id = await session.scalar(
            insert(Hold)
            .values(
                user_id=customer_id,
                show_id=show_id,
                status="CONFIRMED",
                qty=1,
                expires_at=datetime.now(UTC),
                idempotency_key="k1",
            )
            .returning(Hold.id)
        )
        await session.execute(
            insert(HoldSeat).values(hold_id=hold_id, show_id=show_id, seat_id=seat.seat_id)
        )
        await session.execute(
            update(ShowSeat)
            .where(ShowSeat.show_id == show_id, ShowSeat.seat_id == seat.seat_id)
            .values(status="SOLD", hold_id=hold_id)
        )
        order_id = await session.scalar(
            insert(Order)
            .values(
                user_id=customer_id,
                show_id=show_id,
                hold_id=hold_id,
                status="PAID",
                total=2_500_000,
                payment_reference="EVHTEST001",
                idempotency_key="k2",
            )
            .returning(Order.id)
        )
        await session.execute(
            insert(Ticket).values(
                order_id=order_id,
                show_id=show_id,
                seat_id=seat.seat_id,
                category_id=seat.category_id,
                price=2_500_000,
                code="test-ticket-code",
            )
        )
        await session.commit()


async def test_show_with_sales_cannot_be_deleted_and_revenue_keeps_paid_price(client, make_user):
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    customer, _ = await make_user("customer")
    venue = await make_venue(client, admin_h)
    event_id, [sold, empty] = await make_event(client, org_h, venue["id"], days=(10, 20))
    await publish(client, event_id, org_h, admin_h)
    await _sell_one_seat(sold["id"], customer.id)

    r = await client.delete(f"/shows/{sold['id']}", headers=org_h)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SHOW_HAS_SALES"
    # Shows of a published event cannot be deleted even without sales.
    r = await client.delete(f"/shows/{empty['id']}", headers=org_h)
    assert r.json()["error"]["code"] == "INVALID_STATE"
    _, [draft_show, _] = await make_event(client, org_h, venue["id"], days=(10, 20))
    assert (await client.delete(f"/shows/{draft_show['id']}", headers=org_h)).status_code == 204

    # A later price change does not rewrite revenue already earned.
    for category in sold["categories"]:
        r = await client.patch(
            f"/ticket-categories/{category['id']}", json={"price": 9_000_000}, headers=org_h
        )
        assert r.json()["price"] == 9_000_000

    for headers in (org_h, admin_h):
        revenue = (await client.get(f"/shows/{sold['id']}/revenue", headers=headers)).json()
        assert revenue["total_tickets_sold"] == 1
        assert revenue["total_revenue"] == 2_500_000
        assert sorted(c["tickets_sold"] for c in revenue["categories"]) == [0, 1]
