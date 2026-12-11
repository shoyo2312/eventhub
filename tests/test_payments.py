"""US-20 checkout, US-21 webhook, US-22 wrong or late transfers, US-23 reconciliation,
US-24 tickets, US-25 my tickets, US-26 check-in."""

import asyncio
import hashlib
import hmac
import itertools
import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select, update

from app.db import SessionLocal
from app.models import Hold, Order, Outbox, PaymentEvent, Show, ShowSeat, Ticket
from app.payments import router as payments
from app.ticketing import router as ticketing
from tests.test_booking import hold, seat_map, statuses
from tests.test_catalog import in_days, make_venue, publish

SECRET = "test-webhook-secret"
_transaction_ids = itertools.count(90_000)


async def webhook(
    client,
    amount,
    content,
    transaction_id=None,
    *,
    age=0,
    secret=SECRET,
    account="0123456789",
    sub_account=None,
):
    body = json.dumps(
        {
            "id": transaction_id or next(_transaction_ids),
            "gateway": "MBBank",
            "transactionDate": "2026-12-20 19:08:33",
            "accountNumber": account,
            "subAccount": sub_account,
            "code": None,
            "content": content,
            "transferType": "in",
            "transferAmount": amount,
            "referenceCode": "FT26354000001",
        }
    ).encode()
    ts = str(int(time.time()) - age)
    signature = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-SePay-Timestamp": ts,
        "X-SePay-Signature": f"sha256={signature}",
    }
    return await client.post("/payments/sepay/webhook", content=body, headers=headers)


async def checkout(client, headers, show_id, seat_ids, key=None) -> dict:
    r = await hold(client, headers, show_id, seat_ids)
    assert r.status_code == 201, r.text
    hold_id = r.json()["id"]
    r = await client.post(
        "/orders",
        json={"hold_id": hold_id},
        headers=headers | {"Idempotency-Key": key or str(uuid.uuid4())},
    )
    assert r.status_code == 201, r.text
    return r.json() | {"hold_id": hold_id}


async def pay(client, order) -> None:
    r = await webhook(client, order["total"], f"{order['payment']['reference']} chuyen tien")
    assert r.json() == {"success": True}


async def db(stmt):
    async with SessionLocal() as session:
        return await session.scalar(stmt)


async def overdue(hold_id, extensions=0) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Hold)
            .where(Hold.id == hold_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1), extensions=extensions)
        )
        await session.commit()


async def start_show(show_id) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Show)
            .where(Show.id == show_id)
            .values(starts_at=datetime.now(UTC) - timedelta(minutes=1), sale_starts_at=None)
        )
        await session.commit()


def no_transfers(monkeypatch) -> None:
    async def none(since):
        return []

    monkeypatch.setattr(payments, "find_transfers", none)


def capture_emails(monkeypatch) -> list:
    sent = []
    monkeypatch.setattr(ticketing, "send_email", lambda *args: sent.append(args))
    return sent


async def test_checkout_then_webhook_replayed_20_times_pays_once(
    client, make_user, show, monkeypatch
):
    sent = capture_emails(monkeypatch)
    user, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]

    order = await checkout(client, h, show, seats[:2], key="pay-1")
    assert order["status"] == "PENDING"
    assert order["total"] == 2 * 2_500_000
    payment = order["payment"]
    assert re.fullmatch(r"EVH[A-HJ-NP-Z2-9]{7}", payment["reference"])
    assert payment["transfer_content"] == payment["reference"]
    assert "amount=5000000" in payment["qr_url"] and payment["reference"] in payment["qr_url"]
    assert payment["expires_at"].endswith("+07:00")
    assert await db(select(Hold.status).where(Hold.id == order["hold_id"])) == "PAYING"

    retry = {"hold_id": order["hold_id"]}
    r = await client.post("/orders", json=retry, headers=h | {"Idempotency-Key": "pay-1"})
    assert r.status_code == 201 and r.json()["id"] == order["id"]
    r = await client.post("/orders", json=retry, headers=h | {"Idempotency-Key": "other"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ORDER_ALREADY_EXISTS"
    assert r.json()["error"]["details"]["order_id"] == order["id"]

    content = f"{payment['reference'].lower()} chuyen tien"  # banks may change letter case
    results = await asyncio.gather(
        *(webhook(client, 5_000_000, content, transaction_id=777) for _ in range(20))
    )
    assert {r.status_code for r in results} == {200}
    assert await db(select(func.count()).select_from(PaymentEvent)) == 1
    assert await db(select(func.count()).select_from(Outbox)) == 1

    paid = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert paid["status"] == "PAID" and paid["paid_at"] and paid["payment"] is None
    assert paid["tickets"] == []  # issued by the worker
    assert (await statuses(client, show))[:3] == ["SOLD", "SOLD", "AVAILABLE"]
    assert await db(select(Hold.status).where(Hold.id == order["hold_id"])) == "CONFIRMED"

    assert await ticketing.process_outbox() == 2  # OrderPaid, then TicketsIssued
    tickets = (await client.get(f"/orders/{order['id']}", headers=h)).json()["tickets"]
    assert [t["price"] for t in tickets] == [2_500_000, 2_500_000]
    assert len({t["code"] for t in tickets}) == 2
    [(to, _, body, attachments)] = sent
    assert to == user.email and tickets[0]["code"] in body
    assert [data[:8] for _, data in attachments] == [b"\x89PNG\r\n\x1a\n"] * 2

    mine = (await client.get("/me/tickets", headers=h)).json()
    assert {t["code"] for t in mine["items"]} == {t["code"] for t in tickets}
    assert mine["items"][0]["event_title"] == "Year-End Concert"
    orders = (await client.get("/me/orders", headers=h)).json()["items"]
    assert [o["id"] for o in orders] == [order["id"]]
    _, other_h = await make_user()
    assert (await client.get(f"/orders/{order['id']}", headers=other_h)).status_code == 404
    assert (await client.get("/me/tickets", headers=other_h)).json()["items"] == []


async def test_webhook_signature_is_checked(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    reference = order["payment"]["reference"]

    for r in (
        await webhook(client, order["total"], reference, secret="wrong"),
        await webhook(client, order["total"], reference, age=301),  # replayed later
    ):
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "INVALID_SIGNATURE"
    r = await client.post("/payments/sepay/webhook", json={"id": 1})
    assert r.status_code == 401
    assert await db(select(func.count()).select_from(PaymentEvent)) == 0
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PENDING"


async def test_checkout_needs_an_active_hold(client, make_user, show):
    _, h = await make_user()
    _, other_h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]

    async def order_for(hold_id, headers=h):
        return await client.post(
            "/orders", json={"hold_id": hold_id}, headers=headers | {"Idempotency-Key": "k"}
        )

    hold_id = (await hold(client, h, show, seats[:1])).json()["id"]
    assert (await order_for(hold_id, other_h)).status_code == 404
    await overdue(hold_id)
    r = await order_for(hold_id)
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "HOLD_EXPIRED"

    hold_id = (await hold(client, h, show, seats[1:2])).json()["id"]
    await client.delete(f"/holds/{hold_id}", headers=h)
    assert (await order_for(hold_id)).json()["error"]["code"] == "HOLD_NOT_ACTIVE"


async def test_short_transfer_is_flagged_when_the_order_expires(
    client, make_user, published, monkeypatch
):
    no_transfers(monkeypatch)
    show, admin_h = published["show_id"], published["admin"]
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])

    await webhook(client, 1_000, order["payment"]["reference"])
    r = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert (r["status"], r["amount_received"]) == ("PENDING", 1_000)
    due = order["total"] - 1_000  # only the rest is asked for, in the QR code too
    assert r["payment"]["amount"] == due and f"amount={due}&" in r["payment"]["qr_url"]
    assert (await statuses(client, show))[0] == "HELD"

    await overdue(order["hold_id"], extensions=3)  # never topped up
    await payments.reconcile_payments()
    r = await client.get(f"/orders/{order['id']}", headers=h)
    assert r.json()["status"] == "NEEDS_REVIEW"
    assert await db(select(Hold.status).where(Hold.id == order["hold_id"])) == "EXPIRED"
    assert (await statuses(client, show))[0] == "AVAILABLE"

    flagged = (await client.get("/admin/orders", headers=admin_h)).json()["items"]
    assert [o["id"] for o in flagged] == [order["id"]]
    assert flagged[0]["amount_received"] == 1_000  # what the refund returns, not the total
    assert (await client.get("/admin/orders", headers=h)).status_code == 403
    url = f"/admin/orders/{order['id']}/refund"
    r = await client.post(url, json={"note": "Returned 1,000 VND"}, headers=admin_h)
    assert r.json()["status"] == "REFUNDED"
    assert r.json()["amount_received"] == 1_000
    assert r.json()["resolution_note"] == "Returned 1,000 VND"
    r = await client.post(url, json={"note": "again"}, headers=admin_h)
    assert r.json()["error"]["code"] == "INVALID_STATE"
    assert (await client.get("/admin/orders", headers=admin_h)).json()["items"] == []


async def test_short_transfer_can_be_topped_up(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    reference = order["payment"]["reference"]

    await webhook(client, 1_000, reference)
    await webhook(client, order["total"] - 1_000, reference)
    r = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert (r["status"], r["amount_received"]) == ("PAID", order["total"])
    assert (await statuses(client, show))[0] == "SOLD"
    outcomes = await db(select(func.array_agg(PaymentEvent.outcome)))
    assert sorted(outcomes) == ["CONFIRMED", "UNDERPAID"]


async def test_reference_split_by_spaces_or_dashes_still_matches(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    ref = order["payment"]["reference"].lower()

    await webhook(client, order["total"], f"MBVCB.123 {ref[:3]} {ref[3:6]}-{ref[6:]} chuyen tien")
    r = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert r["status"] == "PAID"


async def test_only_transfers_into_our_account_count(client, make_user, show):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    reference = order["payment"]["reference"]

    # A webhook set to "all accounts" also reports money paid into another account.
    r = await webhook(client, order["total"], reference, account="9999999999")
    assert r.json() == {"success": True}
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PENDING"
    assert await db(select(func.count()).select_from(PaymentEvent)) == 0

    # BIDV: the money lands in our virtual account, under another main account number.
    await webhook(client, order["total"], reference, account="9999999999", sub_account="0123456789")
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PAID"


async def test_surplus_sells_the_seats_and_flags_only_the_surplus(client, make_user, published):
    show, admin_h = published["show_id"], published["admin"]
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    reference = order["payment"]["reference"]

    await webhook(client, 1_000, reference)
    await webhook(client, order["total"], reference)  # the full price again: 1,000 too much
    r = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert (r["status"], r["amount_received"]) == ("PAID", order["total"] + 1_000)
    assert (await statuses(client, show))[0] == "SOLD"

    [flagged] = (await client.get("/admin/payments", headers=admin_h)).json()["items"]
    assert (flagged["outcome"], flagged["amount"]) == ("OVERPAID", order["total"])
    assert flagged["refund_amount"] == 1_000
    url = f"/admin/payments/{flagged['id']}/resolve"
    r = await client.post(url, json={"note": "Returned 1,000 VND"}, headers=admin_h)
    assert (r.json()["refund_amount"], r.json()["resolution_note"]) == (1_000, "Returned 1,000 VND")
    assert (await client.get("/admin/orders", headers=admin_h)).json()["items"] == []


async def test_reconciliation_extends_then_expires(client, make_user, show, monkeypatch):
    no_transfers(monkeypatch)
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])

    await overdue(order["hold_id"])
    assert await payments.reconcile_payments() == 1
    extended = await db(select(Hold).where(Hold.id == order["hold_id"]))
    assert (extended.status, extended.extensions) == ("PAYING", 1)
    assert extended.expires_at > datetime.now(UTC)
    assert await payments.reconcile_payments() == 0  # not due again yet

    await overdue(order["hold_id"], extensions=3)
    await payments.reconcile_payments()
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "EXPIRED"
    assert (await statuses(client, show))[0] == "AVAILABLE"


async def test_reconciliation_expires_holds_while_sepay_is_down(
    client, make_user, show, monkeypatch
):
    async def down(since):
        raise httpx.ConnectError("SePay unreachable")

    monkeypatch.setattr(payments, "find_transfers", down)
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])

    await overdue(order["hold_id"])
    assert await payments.reconcile_payments() == 1
    assert await db(select(Hold.extensions).where(Hold.id == order["hold_id"])) == 1

    await overdue(order["hold_id"], extensions=3)
    await payments.reconcile_payments()
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "EXPIRED"
    assert (await statuses(client, show))[0] == "AVAILABLE"


async def test_late_transfer_sells_seats_only_if_still_free(client, make_user, show, monkeypatch):
    no_transfers(monkeypatch)
    _, a_h = await make_user()
    _, b_h = await make_user()
    _, c_h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    on_time = await checkout(client, a_h, show, seats[:1])
    too_late = await checkout(client, b_h, show, seats[1:2])
    for order in (on_time, too_late):
        await overdue(order["hold_id"], extensions=3)
    await payments.reconcile_payments()
    assert (await statuses(client, show))[:2] == ["AVAILABLE", "AVAILABLE"]

    # Seat 1 is taken by someone else before B's money arrives.
    assert (await hold(client, c_h, show, seats[1:2])).status_code == 201

    await pay(client, on_time)
    await pay(client, too_late)
    assert (await client.get(f"/orders/{on_time['id']}", headers=a_h)).json()["status"] == "PAID"
    r = await client.get(f"/orders/{too_late['id']}", headers=b_h)
    assert r.json()["status"] == "NEEDS_REFUND"
    assert (await statuses(client, show))[:2] == ["SOLD", "HELD"]
    outcomes = await db(select(func.array_agg(PaymentEvent.outcome)))
    assert sorted(outcomes) == ["LATE_CONFIRMED", "NEEDS_REFUND"]


async def test_a_show_that_has_started_sells_nothing(client, make_user, show, monkeypatch):
    no_transfers(monkeypatch)
    _, a_h = await make_user()
    _, b_h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    late = await checkout(client, a_h, show, seats[:1])
    await overdue(late["hold_id"], extensions=3)
    await payments.reconcile_payments()
    r = await hold(client, b_h, show, seats[1:2])
    assert r.status_code == 201, r.text
    await start_show(show)

    # Seats held at 19:55 cannot be checked out at 20:03 for a show at 20:00 (#93).
    headers = b_h | {"Idempotency-Key": str(uuid.uuid4())}
    r = await client.post("/orders", json={"hold_id": r.json()["id"]}, headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "INVALID_STATE")

    # Money for an expired order arrives once the show has started: refunded, not sold (#120).
    await pay(client, late)
    r = await client.get(f"/orders/{late['id']}", headers=a_h)
    assert r.json()["status"] == "NEEDS_REFUND"
    seat = select(ShowSeat.status).where(ShowSeat.show_id == show, ShowSeat.seat_id == seats[0])
    assert await db(seat) == "AVAILABLE"


async def test_late_transfer_respects_ticket_limit(client, make_user, show, monkeypatch):
    no_transfers(monkeypatch)
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    late = await checkout(client, h, show, seats[:2])
    await overdue(late["hold_id"], extensions=3)
    await payments.reconcile_payments()
    # Meanwhile the customer bought 7 more tickets: 7 + 2 would exceed 8.
    await pay(client, await checkout(client, h, show, seats[2:9]))
    await pay(client, late)
    r = await client.get(f"/orders/{late['id']}", headers=h)
    assert r.json()["status"] == "NEEDS_REFUND"


async def test_unmatched_and_duplicate_payments_are_flagged(client, make_user, published):
    show, admin_h = published["show_id"], published["admin"]
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])

    await webhook(client, 50_000, "chuyen tien khong co ma")
    await pay(client, order)
    await pay(client, order)  # a second, separate transfer for the same order
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PAID"

    flagged = (await client.get("/admin/payments", headers=admin_h)).json()["items"]
    assert [p["outcome"] for p in flagged] == ["UNMATCHED", "DUPLICATE_PAYMENT"]
    url = f"/admin/payments/{flagged[0]['id']}/resolve"
    r = await client.post(url, json={"note": "Refunded to sender"}, headers=admin_h)
    assert r.json()["resolved_at"] is not None
    assert (await client.post(url, json={"note": "x"}, headers=admin_h)).status_code == 409
    remaining = (await client.get("/admin/payments", headers=admin_h)).json()["items"]
    assert [p["outcome"] for p in remaining] == ["DUPLICATE_PAYMENT"]
    everything = await client.get("/admin/payments", params={"flagged": False}, headers=admin_h)
    assert len(everything.json()["items"]) == 3


async def test_admin_applies_a_mistyped_transfer_to_its_order(client, make_user, published):
    show, admin_h = published["show_id"], published["admin"]
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    typo = order["payment"]["reference"][:-1] + "0"  # 0 is never in a reference
    await webhook(client, order["total"], f"{typo} chuyen tien")
    [flagged] = (await client.get("/admin/payments", headers=admin_h)).json()["items"]
    assert flagged["outcome"] == "UNMATCHED"

    url = f"/admin/payments/{flagged['id']}/apply"
    body = {"order_id": order["id"], "note": "Customer typed 0 for the last character"}
    r = await client.post(url, json=body, headers=admin_h)
    assert r.status_code == 200, r.text
    assert (r.json()["outcome"], r.json()["order_id"]) == ("CONFIRMED", order["id"])
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PAID"
    paid = select(func.count()).select_from(Outbox).where(Outbox.event_type == "OrderPaid")
    assert await db(paid) == 1  # the ticket is issued as for any other payment
    assert (await client.get("/admin/payments", headers=admin_h)).json()["items"] == []
    assert (await client.post(url, json=body, headers=admin_h)).status_code == 409


async def test_confirm_payment_reads_the_order_it_locks(client, make_user, show):
    """A caller that already loaded the order must not act on a stale PENDING after another
    transfer paid it: that would sell the order twice and issue its tickets twice."""
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    async with SessionLocal() as session:
        loaded = await session.get(Order, uuid.UUID(order["id"]))
        assert loaded.status == "PENDING"
        await pay(client, order)  # meanwhile the customer's own transfer pays it
        assert await payments.confirm_payment(session, loaded.id) == "DUPLICATE_PAYMENT"
        await session.rollback()


async def test_reconciliation_recovers_50_dropped_webhooks(client, make_user, monkeypatch):
    """50 checkouts whose webhooks never arrive are all paid by reconciliation."""
    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    rows = {"section": "A", "rows": [{"row_label": "1", "seats": 50}]}
    venue = await make_venue(client, admin_h, sections=[rows])
    event_id = (await client.post("/events", json={"title": "Big"}, headers=org_h)).json()["id"]
    body = {
        "venue_id": venue["id"],
        "starts_at": in_days(5),
        "categories": [{"name": "GA", "price": 300_000, "sections": ["A"]}],
    }
    r = await client.post(f"/events/{event_id}/shows", json=body, headers=org_h)
    show = r.json()["id"]
    await publish(client, event_id, org_h, admin_h)

    orders = []
    for seat in await seat_map(client, show):
        _, h = await make_user()
        orders.append((h, await checkout(client, h, show, [seat["seat_id"]])))
        await overdue(orders[-1][1]["hold_id"])

    async def sepay_list(since):  # SePay's transactions API returns amounts as strings
        return [
            {
                "id": str(50_000 + i),
                "amount_in": "300000.00",
                "transaction_content": f"{o['payment']['reference']} thanh toan",
            }
            for i, (_, o) in enumerate(orders)
        ]

    monkeypatch.setattr(payments, "find_transfers", sepay_list)
    assert await payments.reconcile_payments() == 50
    for h, order in orders:
        assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PAID"
    assert set(await statuses(client, show)) == {"SOLD"}
    assert await payments.reconcile_payments() == 0


async def test_ticket_issue_survives_a_worker_crash(client, make_user, show, monkeypatch):
    capture_emails(monkeypatch)
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:3])
    await pay(client, order)

    # The worker inserted the tickets, then died before marking OrderPaid processed.
    async with SessionLocal() as session:
        await ticketing._issue_tickets(session, {"order_id": order["id"]})
        await session.commit()
    await ticketing.process_outbox()
    assert await db(select(func.count()).select_from(Ticket)) == 3
    unprocessed = select(func.count()).select_from(Outbox).where(Outbox.processed_at.is_(None))
    assert await db(unprocessed) == 0


async def test_ticket_email_is_retried(client, make_user, show, monkeypatch):
    sent = []

    def flaky(*args):
        if not sent:
            sent.append("failed")
            raise OSError("SMTP down")
        sent.append(args)

    monkeypatch.setattr(ticketing, "send_email", flaky)
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    await pay(client, await checkout(client, h, show, seats[:1]))

    await ticketing.process_outbox()
    email = await db(select(Outbox).where(Outbox.event_type == "TicketsIssued"))
    assert (email.attempts, email.processed_at) == (1, None)
    assert "SMTP down" in email.last_error
    assert email.next_attempt_at > datetime.now(UTC)

    async with SessionLocal() as session:
        await session.execute(update(Outbox).values(next_attempt_at=func.now()))
        await session.commit()
    assert await ticketing.process_outbox() == 1
    assert len(sent) == 2
    assert await db(select(Outbox.processed_at).where(Outbox.id == email.id)) is not None


async def test_check_in(client, make_user, published, monkeypatch):
    capture_emails(monkeypatch)
    show, org_h = published["show_id"], published["organizer"]
    _, h = await make_user()
    _, other_org_h = await make_user("organizer")
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:2])
    await pay(client, order)
    await ticketing.process_outbox()
    first, second = (await client.get(f"/orders/{order['id']}", headers=h)).json()["tickets"]

    async def scan(code, headers=org_h, show_id=show):
        body = {"code": code, "show_id": show_id}
        return await client.post("/check-ins", json=body, headers=headers)

    # Another show's gate refuses the ticket without using it up.
    wrong = (await scan(first["code"], show_id=str(uuid.uuid4()))).json()
    assert wrong == {"valid": False, "reason": "WRONG_SHOW"}

    r = (await scan(first["code"])).json()
    assert r["valid"] is True
    assert r["seat"] == first["seat"] and r["category"] == "VIP"
    again = (await scan(first["code"])).json()
    assert again == {
        "valid": False,
        "reason": "ALREADY_CHECKED_IN",
        "checked_in_at": r["checked_in_at"],
    }

    both_gates = await asyncio.gather(scan(second["code"]), scan(second["code"]))
    assert sorted(g.json()["valid"] for g in both_gates) == [False, True]

    assert (await scan("no-such-code")).status_code == 404
    assert (await scan(first["code"], other_org_h)).status_code == 403
    assert (await scan(first["code"], h)).status_code == 403


async def test_reconciliation_records_every_transfer(client, make_user, show, monkeypatch):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])
    await overdue(order["hold_id"])

    async def paid_twice(since):
        content = f"{order['payment']['reference']} ck"
        return [
            {"id": "t1", "amount_in": f"{order['total']}.00", "transaction_content": content},
            {"id": "t2", "amount_in": f"{order['total']}.00", "transaction_content": content},
        ]

    monkeypatch.setattr(payments, "find_transfers", paid_twice)
    await payments.reconcile_payments()
    assert (await client.get(f"/orders/{order['id']}", headers=h)).json()["status"] == "PAID"
    outcomes = await db(select(func.array_agg(PaymentEvent.outcome)))
    assert sorted(outcomes) == ["CONFIRMED", "DUPLICATE_PAYMENT"]


async def test_reconciliation_still_expires_a_short_order(client, make_user, show, monkeypatch):
    _, h = await make_user()
    seats = [s["seat_id"] for s in await seat_map(client, show)]
    order = await checkout(client, h, show, seats[:1])

    async def short(since):
        content = f"{order['payment']['reference']} ck"
        return [{"id": "t1", "amount_in": "1000.00", "transaction_content": content}]

    monkeypatch.setattr(payments, "find_transfers", short)
    await overdue(order["hold_id"])
    await payments.reconcile_payments()  # found, but short: extended like any unpaid order
    assert await db(select(Hold.extensions).where(Hold.id == order["hold_id"])) == 1
    await overdue(order["hold_id"], extensions=3)
    await payments.reconcile_payments()
    r = (await client.get(f"/orders/{order['id']}", headers=h)).json()
    assert (r["status"], r["amount_received"]) == ("NEEDS_REVIEW", 1_000)
    assert (await statuses(client, show))[0] == "AVAILABLE"


async def test_reused_idempotency_key_is_never_a_500(client, make_user, published):
    """The same key sent at the same moment for two shows races on the unique constraint."""
    from tests.test_catalog import make_event, make_venue

    _, h = await make_user()
    org_h, admin_h = published["organizer"], published["admin"]
    venue = await make_venue(client, admin_h, name="Second Hall")
    event_id, [other] = await make_event(client, org_h, venue["id"])
    await publish(client, event_id, org_h, admin_h)
    shows = [published["show_id"], other["id"]]
    seats = [(await seat_map(client, s))[0]["seat_id"] for s in shows]

    for round_ in range(5):
        key = f"same-{round_}"
        results = await asyncio.gather(
            *(hold(client, h, s, [seat], key=key) for s, seat in zip(shows, seats, strict=True))
        )
        codes = sorted(r.status_code for r in results)
        assert codes in ([201, 201], [201, 422]), codes  # 201 twice: the replay won the race
        for r in results:
            if r.status_code == 201:
                await client.delete(f"/holds/{r.json()['id']}", headers=h)
