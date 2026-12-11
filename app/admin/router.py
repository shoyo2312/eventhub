"""Admin: event review (US-04), venues (US-03), roles (US-06), flagged payments (US-22)."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import BigInteger, func, insert, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.router import UserOut
from app.auth.security import require_role
from app.catalog.router import EventOut, VenueOut, venues_out
from app.db import get_session
from app.errors import invalid_state, not_found
from app.models import Event, Order, PaymentEvent, Seat, User, Venue
from app.payments.router import confirm_payment
from app.schemas import LocalDatetime, Page, decode_cursor, encode_cursor

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_role("admin"))])

EventStatus = Literal["DRAFT", "PENDING_REVIEW", "PUBLISHED", "REJECTED"]


class RejectIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class RowIn(BaseModel):
    row_label: str = Field(min_length=1, max_length=20)
    seats: int = Field(ge=1, le=500)


class SectionIn(BaseModel):
    section: str = Field(min_length=1, max_length=20)
    rows: list[RowIn] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _unique_rows(self):
        labels = [r.row_label for r in self.rows]
        if len(set(labels)) != len(labels):
            raise ValueError(f"row labels in section {self.section} must be unique")
        return self


class VenueIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=500)
    sections: list[SectionIn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _unique_sections(self):
        names = [s.section for s in self.sections]
        if len(set(names)) != len(names):
            raise ValueError("section names must be unique")
        return self


class RoleIn(BaseModel):
    role: Literal["customer", "organizer", "admin"]


@router.get("/events", response_model=Page[EventOut])
async def review_queue(
    status: EventStatus = "PENDING_REVIEW",
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Page[EventOut]:
    stmt = (
        select(Event)
        .where(Event.status == status)
        .order_by(Event.created_at, Event.id)  # oldest first
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(Event.created_at, Event.id) > tuple_(*decode_cursor(cursor)))
    events = (await session.scalars(stmt)).all()
    last = events[limit - 1] if len(events) > limit else None
    return Page(
        items=[EventOut.model_validate(e) for e in events[:limit]],
        next_cursor=last and encode_cursor(last.created_at, last.id),
    )


async def _review(session: AsyncSession, event_id: uuid.UUID, **values) -> Event:
    event = await session.scalar(
        update(Event)
        .where(Event.id == event_id, Event.status == "PENDING_REVIEW")
        .values(**values)
        .returning(Event)
    )
    if event is None:
        if await session.get(Event, event_id) is None:
            raise not_found("Event")
        raise invalid_state("Only PENDING_REVIEW events can be approved or rejected.")
    await session.commit()
    return event


@router.post("/events/{event_id}/approve", response_model=EventOut)
async def approve(event_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> Event:
    return await _review(
        session, event_id, status="PUBLISHED", published_at=func.now(), reject_reason=None
    )


@router.post("/events/{event_id}/reject", response_model=EventOut)
async def reject(
    event_id: uuid.UUID, body: RejectIn, session: AsyncSession = Depends(get_session)
) -> Event:
    return await _review(session, event_id, status="REJECTED", reject_reason=body.reason)


@router.post("/venues", status_code=201, response_model=VenueOut)
async def create_venue(body: VenueIn, session: AsyncSession = Depends(get_session)) -> VenueOut:
    venue = Venue(name=body.name, city=body.city, address=body.address)
    session.add(venue)
    await session.flush()
    # Inserted in declaration order. uuidv7() is monotonic within a session, so ordering
    # seats by id later reproduces this order (the seat map relies on it).
    await session.execute(
        insert(Seat),
        [
            {"venue_id": venue.id, "section": s.section, "row_label": r.row_label, "number": n}
            for s in body.sections
            for r in s.rows
            for n in range(1, r.seats + 1)
        ],
    )
    await session.commit()
    return (await venues_out(session, [venue.id]))[0]


@router.patch("/users/{user_id}", response_model=UserOut)
async def set_role(
    user_id: uuid.UUID, body: RoleIn, session: AsyncSession = Depends(get_session)
) -> User:
    user = await session.scalar(
        update(User).where(User.id == user_id).values(role=body.role).returning(User)
    )
    if user is None:
        raise not_found("User")
    await session.commit()
    return user


# ---------- flagged orders and payments (US-22) ----------

FLAGGED_ORDERS = ("NEEDS_REVIEW", "NEEDS_REFUND")
FLAGGED_PAYMENTS = ("UNMATCHED", "DUPLICATE_PAYMENT", "OVERPAID")


class NoteIn(BaseModel):
    note: str = Field(min_length=1, max_length=1000)


class ApplyIn(NoteIn):
    order_id: uuid.UUID


class AdminOrderOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    show_id: uuid.UUID
    status: str
    total: int
    amount_received: int  # what refunding the order returns
    payment_reference: str
    resolution_note: str | None
    created_at: LocalDatetime
    paid_at: LocalDatetime | None


async def _received(session: AsyncSession, order_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Money per order that refunding the order returns: its transfers, except
    DUPLICATE_PAYMENT ones, which are flagged and refunded on their own."""
    rows = await session.execute(
        select(PaymentEvent.order_id, func.sum(PaymentEvent.amount).cast(BigInteger))
        .where(
            PaymentEvent.order_id.in_(order_ids),
            PaymentEvent.outcome != "DUPLICATE_PAYMENT",
        )
        .group_by(PaymentEvent.order_id)
    )
    return dict(rows.all())


async def _orders_out(session: AsyncSession, orders: list[Order]) -> list[AdminOrderOut]:
    received = await _received(session, [o.id for o in orders])
    fields = AdminOrderOut.model_fields.keys() - {"amount_received"}
    return [
        AdminOrderOut.model_validate(
            {f: getattr(o, f) for f in fields} | {"amount_received": received.get(o.id, 0)}
        )
        for o in orders
    ]


class AdminPaymentOut(BaseModel):
    id: uuid.UUID
    provider_transaction_id: str
    order_id: uuid.UUID | None
    amount: int
    refund_amount: int  # what goes back: the whole transfer, or only the surplus if OVERPAID
    transfer_content: str
    outcome: str | None
    received_at: LocalDatetime
    resolved_at: LocalDatetime | None
    resolution_note: str | None


async def _payments_out(session: AsyncSession, events: list[PaymentEvent]) -> list[AdminPaymentOut]:
    overpaid = [e.order_id for e in events if e.outcome == "OVERPAID"]
    received = await _received(session, overpaid)
    totals = dict(
        (await session.execute(select(Order.id, Order.total).where(Order.id.in_(overpaid)))).all()
    )
    fields = AdminPaymentOut.model_fields.keys() - {"refund_amount"}
    return [
        AdminPaymentOut.model_validate(
            {f: getattr(e, f) for f in fields}
            | {
                "refund_amount": received[e.order_id] - totals[e.order_id]
                if e.outcome == "OVERPAID"
                else e.amount
            }
        )
        for e in events
    ]


@router.get("/orders", response_model=Page[AdminOrderOut])
async def flagged_orders(
    status: Literal["NEEDS_REVIEW", "NEEDS_REFUND"] | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Page[AdminOrderOut]:
    stmt = (
        select(Order)
        .where(Order.status.in_((status,) if status else FLAGGED_ORDERS))
        .order_by(Order.created_at, Order.id)  # oldest first
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(Order.created_at, Order.id) > tuple_(*decode_cursor(cursor)))
    orders = (await session.scalars(stmt)).all()
    last = orders[limit - 1] if len(orders) > limit else None
    return Page(
        items=await _orders_out(session, orders[:limit]),
        next_cursor=last and encode_cursor(last.created_at, last.id),
    )


async def _close_order(
    session: AsyncSession, order_id: uuid.UUID, note: str, allowed: tuple[str, ...], to: str
) -> AdminOrderOut:
    order = await session.scalar(
        update(Order)
        .where(Order.id == order_id, Order.status.in_(allowed))
        .values(status=to, resolution_note=note)
        .returning(Order)
    )
    if order is None:
        if await session.get(Order, order_id) is None:
            raise not_found("Order")
        raise invalid_state(f"Only {' or '.join(allowed)} orders can be marked {to}.")
    [out] = await _orders_out(session, [order])
    await session.commit()
    return out


@router.post("/orders/{order_id}/refund", response_model=AdminOrderOut)
async def refund_order(
    order_id: uuid.UUID, body: NoteIn, session: AsyncSession = Depends(get_session)
) -> AdminOrderOut:
    return await _close_order(session, order_id, body.note, FLAGGED_ORDERS, "REFUNDED")


@router.post("/orders/{order_id}/resolve", response_model=AdminOrderOut)
async def resolve_order(
    order_id: uuid.UUID, body: NoteIn, session: AsyncSession = Depends(get_session)
) -> AdminOrderOut:
    return await _close_order(session, order_id, body.note, ("NEEDS_REVIEW",), "RESOLVED")


@router.get("/payments", response_model=Page[AdminPaymentOut])
async def payments(
    flagged: bool = True,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Page[AdminPaymentOut]:
    stmt = (
        select(PaymentEvent)
        .order_by(PaymentEvent.received_at, PaymentEvent.id)  # oldest first
        .limit(limit + 1)
    )
    if flagged:
        stmt = stmt.where(
            PaymentEvent.outcome.in_(FLAGGED_PAYMENTS), PaymentEvent.resolved_at.is_(None)
        )
    if cursor is not None:
        stmt = stmt.where(
            tuple_(PaymentEvent.received_at, PaymentEvent.id) > tuple_(*decode_cursor(cursor))
        )
    events = (await session.scalars(stmt)).all()
    last = events[limit - 1] if len(events) > limit else None
    return Page(
        items=await _payments_out(session, events[:limit]),
        next_cursor=last and encode_cursor(last.received_at, last.id),
    )


@router.post("/payments/{payment_id}/resolve", response_model=AdminPaymentOut)
async def resolve_payment(
    payment_id: uuid.UUID, body: NoteIn, session: AsyncSession = Depends(get_session)
) -> AdminPaymentOut:
    event = await session.scalar(
        update(PaymentEvent)
        .where(
            PaymentEvent.id == payment_id,
            PaymentEvent.outcome.in_(FLAGGED_PAYMENTS),
            PaymentEvent.resolved_at.is_(None),
        )
        .values(resolved_at=func.now(), resolution_note=body.note)
        .returning(PaymentEvent)
    )
    if event is None:
        if await session.get(PaymentEvent, payment_id) is None:
            raise not_found("Payment")
        raise invalid_state("Only unresolved flagged payments can be resolved.")
    [out] = await _payments_out(session, [event])
    await session.commit()
    return out


@router.post("/payments/{payment_id}/apply", response_model=AdminPaymentOut)
async def apply_payment(
    payment_id: uuid.UUID, body: ApplyIn, session: AsyncSession = Depends(get_session)
) -> AdminPaymentOut:
    """An UNMATCHED transfer whose order the admin identified (a mistyped reference) is
    applied to that order exactly as if its reference had matched."""
    if await session.get(Order, body.order_id) is None:
        raise not_found("Order")
    # Conditional, so two admins applying the same transfer cannot both succeed.
    event = await session.scalar(
        update(PaymentEvent)
        .where(
            PaymentEvent.id == payment_id,
            PaymentEvent.outcome == "UNMATCHED",
            PaymentEvent.resolved_at.is_(None),
        )
        .values(order_id=body.order_id, resolution_note=body.note)
        .returning(PaymentEvent)
    )
    if event is None:
        if await session.get(PaymentEvent, payment_id) is None:
            raise not_found("Payment")
        raise invalid_state("Only unresolved UNMATCHED payments can be applied to an order.")
    # The outcome decides what happens next, as for a webhook: CONFIRMED or LATE_CONFIRMED
    # leaves the queue, OVERPAID or DUPLICATE_PAYMENT stays flagged for a refund.
    event.outcome = await confirm_payment(session, body.order_id)
    [out] = await _payments_out(session, [event])
    await session.commit()
    return out
