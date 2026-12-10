"""Tickets: US-24 issue and email tickets, US-25 my orders and tickets, US-26 check-in."""

import asyncio
import io
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import segno
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_role
from app.config import LOCAL_TZ
from app.db import SessionLocal, get_session
from app.errors import forbidden, not_found
from app.mailer import send_email
from app.models import (
    Event,
    HoldSeat,
    Order,
    Outbox,
    Seat,
    Show,
    ShowSeat,
    Ticket,
    TicketCategory,
    User,
    Venue,
)
from app.schemas import LocalDatetime, Page, decode_cursor, encode_cursor

MAX_ATTEMPTS = 10  # then the event stays in the outbox with failed_at set (dead letter)

log = logging.getLogger(__name__)
router = APIRouter(tags=["ticketing"])
customer = require_role("customer")


class SeatLabel(BaseModel):
    section: str
    row_label: str
    number: int


class TicketOut(BaseModel):
    id: uuid.UUID
    code: str
    seat: SeatLabel
    category: str
    price: int
    checked_in_at: LocalDatetime | None


class MyTicketOut(TicketOut):
    order_id: uuid.UUID
    show_id: uuid.UUID
    starts_at: LocalDatetime
    event_title: str
    venue_name: str


class MyOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    show_id: uuid.UUID
    total: int
    created_at: LocalDatetime
    paid_at: LocalDatetime | None


class CheckInIn(BaseModel):
    code: str = Field(min_length=1, max_length=100)
    show_id: uuid.UUID  # the show this gate admits; a ticket for another show is refused


class CheckInOut(BaseModel):
    valid: bool
    checked_in_at: LocalDatetime | None = None
    reason: str | None = None
    seat: SeatLabel | None = None
    category: str | None = None


def _tickets():
    return (
        select(Ticket, Seat, TicketCategory.name)
        .join(Seat, Seat.id == Ticket.seat_id)
        .join(TicketCategory, TicketCategory.id == Ticket.category_id)
    )


def _ticket_fields(ticket: Ticket, seat: Seat, category: str) -> dict:
    return {
        "id": ticket.id,
        "code": ticket.code,
        "seat": SeatLabel(section=seat.section, row_label=seat.row_label, number=seat.number),
        "category": category,
        "price": ticket.price,
        "checked_in_at": ticket.checked_in_at,
    }


async def order_tickets(session: AsyncSession, order_id: uuid.UUID) -> list[TicketOut]:
    rows = await session.execute(_tickets().where(Ticket.order_id == order_id).order_by(Seat.id))
    return [TicketOut(**_ticket_fields(*row)) for row in rows]


# ---------- outbox worker ----------


async def _issue_tickets(session: AsyncSession, payload: dict) -> None:
    order = await session.get(Order, uuid.UUID(payload["order_id"]))
    seats = (
        await session.execute(
            select(HoldSeat.show_id, HoldSeat.seat_id, HoldSeat.price, ShowSeat.category_id)
            .join(
                ShowSeat,
                and_(ShowSeat.show_id == HoldSeat.show_id, ShowSeat.seat_id == HoldSeat.seat_id),
            )
            .where(HoldSeat.hold_id == order.hold_id)
        )
    ).all()
    # UNIQUE (show_id, seat_id): rerunning after a crash inserts nothing twice.
    await session.execute(
        pg_insert(Ticket)
        .values(
            [
                {
                    "order_id": order.id,
                    "show_id": s.show_id,
                    "seat_id": s.seat_id,
                    "category_id": s.category_id,
                    "price": s.price,
                    "code": secrets.token_urlsafe(16),  # 128 random bits
                }
                for s in seats
            ]
        )
        .on_conflict_do_nothing(index_elements=["show_id", "seat_id"])
    )
    # The email is its own event, so a crash after sending can repeat it but never lose it.
    session.add(
        Outbox(
            event_type="TicketsIssued", aggregate_id=order.id, payload={"order_id": str(order.id)}
        )
    )


def _label(t: TicketOut) -> str:
    return f"{t.seat.section}-{t.seat.row_label}-{t.seat.number}"


def _qr_png(code: str) -> bytes:
    buf = io.BytesIO()
    segno.make(code, error="m").save(buf, kind="png", scale=8, border=2)
    return buf.getvalue()


async def _email_tickets(session: AsyncSession, payload: dict) -> None:
    order_id = uuid.UUID(payload["order_id"])
    email, title, starts_at = (
        await session.execute(
            select(User.email, Event.title, Show.starts_at)
            .select_from(Order)
            .join(User, User.id == Order.user_id)
            .join(Show, Show.id == Order.show_id)
            .join(Event, Event.id == Show.event_id)
            .where(Order.id == order_id)
        )
    ).one()
    tickets = await order_tickets(session, order_id)
    body = (
        f"Your tickets for {title}, {starts_at.astimezone(LOCAL_TZ):%d/%m/%Y %H:%M}.\n"
        "Show the attached QR code of each seat at the gate.\n\n"
        + "\n".join(f"{_label(t)} ({t.category}): {t.code}" for t in tickets)
    )
    attachments = [(f"ticket-{_label(t)}.png", _qr_png(t.code)) for t in tickets]
    await asyncio.to_thread(send_email, email, f"Your tickets: {title}", body, attachments)


HANDLERS = {"OrderPaid": _issue_tickets, "TicketsIssued": _email_tickets}


async def process_outbox(max_events: int = 100) -> int:
    """Handles due outbox events, one per transaction. Safe to run in several workers at once."""
    handled = 0
    while handled < max_events:
        async with SessionLocal() as session:
            event = await session.scalar(
                select(Outbox)
                .where(
                    Outbox.processed_at.is_(None),
                    Outbox.failed_at.is_(None),
                    Outbox.next_attempt_at <= func.now(),
                )
                .order_by(Outbox.next_attempt_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if event is None:
                return handled
            event_id, event_type, attempts = event.id, event.event_type, event.attempts + 1
            try:
                await HANDLERS[event_type](session, event.payload)
                event.processed_at = datetime.now(UTC)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                log.exception("outbox event %s (%s) failed", event_id, event_type)
                retry = {"next_attempt_at": func.now() + timedelta(seconds=min(2**attempts, 3600))}
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == event_id)
                    .values(
                        attempts=attempts,
                        last_error=repr(exc)[:2000],
                        **({"failed_at": func.now()} if attempts >= MAX_ATTEMPTS else retry),
                    )
                )
                await session.commit()
        handled += 1
    return handled


# ---------- customer ----------


@router.get("/me/orders", response_model=Page[MyOrderOut])
async def my_orders(
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    user: User = Depends(customer),
    session: AsyncSession = Depends(get_session),
) -> Page[MyOrderOut]:
    stmt = (
        select(Order)
        .where(Order.user_id == user.id)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(Order.created_at, Order.id) < tuple_(*decode_cursor(cursor)))
    orders = (await session.scalars(stmt)).all()
    last = orders[limit - 1] if len(orders) > limit else None
    return Page(
        items=[MyOrderOut.model_validate(o) for o in orders[:limit]],
        next_cursor=last and encode_cursor(last.created_at, last.id),
    )


@router.get("/me/tickets", response_model=Page[MyTicketOut])
async def my_tickets(
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    user: User = Depends(customer),
    session: AsyncSession = Depends(get_session),
) -> Page[MyTicketOut]:
    stmt = (
        _tickets()
        .add_columns(Show.starts_at, Event.title, Venue.name)
        .join(Order, Order.id == Ticket.order_id)
        .join(Show, Show.id == Ticket.show_id)
        .join(Event, Event.id == Show.event_id)
        .join(Venue, Venue.id == Show.venue_id)
        .where(Order.user_id == user.id, Order.status == "PAID")
        .order_by(Ticket.created_at.desc(), Ticket.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(Ticket.created_at, Ticket.id) < tuple_(*decode_cursor(cursor)))
    rows = (await session.execute(stmt)).all()
    items = [
        MyTicketOut(
            **_ticket_fields(ticket, seat, category),
            order_id=ticket.order_id,
            show_id=ticket.show_id,
            starts_at=starts_at,
            event_title=title,
            venue_name=venue,
        )
        for ticket, seat, category, starts_at, title, venue in rows[:limit]
    ]
    last = rows[limit - 1][0] if len(rows) > limit else None
    return Page(items=items, next_cursor=last and encode_cursor(last.created_at, last.id))


# ---------- gate ----------


@router.post("/check-ins", response_model=CheckInOut, response_model_exclude_none=True)
async def check_in(
    body: CheckInIn,
    user: User = Depends(require_role("organizer")),
    session: AsyncSession = Depends(get_session),
) -> CheckInOut:
    found = (
        await session.execute(
            select(Ticket.id, Ticket.show_id, Event.organizer_id)
            .join(Show, Show.id == Ticket.show_id)
            .join(Event, Event.id == Show.event_id)
            .where(Ticket.code == body.code)
        )
    ).first()
    if found is None:
        raise not_found("Ticket")
    if found.organizer_id != user.id:
        raise forbidden()
    # Friday's ticket at Saturday's gate of the same event: refused, and left unused.
    if found.show_id != body.show_id:
        return CheckInOut(valid=False, reason="WRONG_SHOW")
    # Two gates scanning at once: only one UPDATE finds checked_in_at still NULL.
    checked_in_at = await session.scalar(
        update(Ticket)
        .where(Ticket.id == found.id, Ticket.checked_in_at.is_(None))
        .values(checked_in_at=func.now())
        .returning(Ticket.checked_in_at)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if checked_in_at is None:
        first = await session.scalar(select(Ticket.checked_in_at).where(Ticket.id == found.id))
        return CheckInOut(valid=False, reason="ALREADY_CHECKED_IN", checked_in_at=first)
    _, seat, category = (await session.execute(_tickets().where(Ticket.id == found.id))).one()
    seat_label = SeatLabel(section=seat.section, row_label=seat.row_label, number=seat.number)
    return CheckInOut(valid=True, checked_in_at=checked_in_at, seat=seat_label, category=category)
