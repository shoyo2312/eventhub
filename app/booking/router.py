"""Seat holds: US-10 hold, US-11 ticket limit, US-12 release, US-13 expiry."""

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import get_current_user, require_role
from app.db import get_session, rate_limit
from app.errors import (
    AppError,
    idempotency_key_reused,
    invalid_state,
    not_found,
    validation_error,
)
from app.models import Event, Hold, HoldSeat, Seat, Show, ShowSeat, TicketCategory, User
from app.queue.router import check_admission
from app.schemas import LocalDatetime

HOLD_MINUTES = 10
TICKET_LIMIT = 8
EXPIRE_BATCH = 1000
HOLDS_PER_MINUTE = 10  # US-32

router = APIRouter(tags=["booking"])


class HoldIn(BaseModel):
    show_id: uuid.UUID
    seat_ids: list[uuid.UUID] = Field(min_length=1, max_length=TICKET_LIMIT)

    @field_validator("seat_ids")
    @classmethod
    def _no_duplicates(cls, v: list[uuid.UUID]) -> list[uuid.UUID]:
        if len(set(v)) != len(v):
            raise ValueError("seat_ids contains duplicates")
        return v


class HoldSeatOut(BaseModel):
    seat_id: uuid.UUID
    section: str
    row_label: str
    number: int
    category: str
    price: int


class HoldOut(BaseModel):
    id: uuid.UUID
    status: str
    show_id: uuid.UUID
    seats: list[HoldSeatOut]
    estimated_total: int
    expires_at: LocalDatetime


# Expires HELD holds past their deadline and returns their seats to sale, in one statement.
# PAYING holds are never touched: the customer may already have paid (US-23 handles them).
_EXPIRE = text(f"""
WITH expired AS (
    UPDATE holds SET status = 'EXPIRED', updated_at = now()
    WHERE id IN (
        SELECT id FROM holds
        WHERE status = 'HELD' AND expires_at <= now()
          AND (CAST(:user_id AS uuid) IS NULL OR (user_id = :user_id AND show_id = :show_id))
        ORDER BY expires_at
        LIMIT {EXPIRE_BATCH}
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
), released AS (
    UPDATE show_seats SET status = 'AVAILABLE', hold_id = NULL, updated_at = now()
    WHERE hold_id IN (SELECT id FROM expired) AND status = 'HELD'
)
SELECT count(*) FROM expired
""")


async def expire_holds(
    session: AsyncSession, user_id: uuid.UUID | None = None, show_id: uuid.UUID | None = None
) -> int:
    """Expires up to EXPIRE_BATCH overdue holds, all of them or one customer's for one show."""
    return await session.scalar(_EXPIRE, {"user_id": user_id, "show_id": show_id})


async def lock_customer_show(session: AsyncSession, user_id: uuid.UUID, show_id: uuid.UUID):
    """Serializes everything that counts toward one customer's 8-ticket limit for one show.

    Phase D's late-transfer path must take the same lock (docs/data-model.md section 5).
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{user_id}:{show_id}"},
    )


async def _hold_out(session: AsyncSession, hold: Hold) -> HoldOut:
    rows = (
        await session.execute(
            select(
                Seat.id,
                Seat.section,
                Seat.row_label,
                Seat.number,
                TicketCategory.name,
                TicketCategory.price,
            )
            .select_from(HoldSeat)
            .join(
                ShowSeat,
                and_(ShowSeat.show_id == HoldSeat.show_id, ShowSeat.seat_id == HoldSeat.seat_id),
            )
            .join(Seat, Seat.id == HoldSeat.seat_id)
            .join(TicketCategory, TicketCategory.id == ShowSeat.category_id)
            .where(HoldSeat.hold_id == hold.id)
            .order_by(Seat.id)
        )
    ).all()
    seats = [
        HoldSeatOut(
            seat_id=r[0], section=r[1], row_label=r[2], number=r[3], category=r[4], price=r[5]
        )
        for r in rows
    ]
    return HoldOut(
        id=hold.id,
        # The cleanup job may not have run yet; checkout already refuses an overdue hold.
        status="EXPIRED"
        if hold.status == "HELD" and hold.expires_at <= datetime.now(UTC)
        else hold.status,
        show_id=hold.show_id,
        seats=seats,
        estimated_total=sum(s.price for s in seats),
        expires_at=hold.expires_at,
    )


async def _hold_rate_limit(user: User = Depends(get_current_user)) -> None:
    await rate_limit(f"holds:{user.id}", HOLDS_PER_MINUTE, 60)


@router.post("/holds", status_code=201)
async def create_hold(
    body: HoldIn,
    idempotency_key: str = Header(min_length=1, max_length=64),
    admission_token: str | None = Header(default=None),
    user: User = Depends(require_role("customer")),
    _: None = Depends(_hold_rate_limit),
    session: AsyncSession = Depends(get_session),
) -> HoldOut:
    # Taken before anything is read, so a retry or a second tab waits here and then sees
    # the first request's result instead of racing it.
    await lock_customer_show(session, user.id, body.show_id)

    existing = await session.scalar(
        select(Hold).where(Hold.user_id == user.id, Hold.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return await _hold_out(session, existing)

    show = await session.scalar(
        select(Show).join(Event).where(Show.id == body.show_id, Event.status == "PUBLISHED")
    )
    if show is None:
        raise not_found("Show")
    if show.starts_at <= datetime.now(UTC):
        raise invalid_state("This show has already started.")
    if show.sale_starts_at is not None and show.sale_starts_at > datetime.now(UTC):
        raise invalid_state("Sales for this show have not started yet.")
    if show.queue_enabled:
        check_admission(admission_token, user.id, show.id)

    # The customer's own expired hold may not have been cleaned up yet.
    await expire_holds(session, user.id, show.id)
    active = await session.scalar(
        select(Hold.id).where(
            Hold.user_id == user.id, Hold.show_id == show.id, Hold.status.in_(("HELD", "PAYING"))
        )
    )
    if active is not None:
        raise AppError(
            409,
            "ACTIVE_HOLD_EXISTS",
            "You already have an active hold for this show. Release it first.",
            {"hold_id": str(active)},
        )

    taken = await session.scalar(
        select(func.coalesce(func.sum(Hold.qty), 0)).where(
            Hold.user_id == user.id,
            Hold.show_id == show.id,
            Hold.status.in_(("HELD", "PAYING", "CONFIRMED")),
        )
    )
    remaining = max(TICKET_LIMIT - taken, 0)
    if len(body.seat_ids) > remaining:
        raise AppError(
            422,
            "PURCHASE_LIMIT_EXCEEDED",
            f"You can get {remaining} more tickets for this show.",
            {"remaining": remaining},
        )

    hold = Hold(
        user_id=user.id,
        show_id=show.id,
        status="HELD",
        qty=len(body.seat_ids),
        expires_at=datetime.now(UTC) + timedelta(minutes=HOLD_MINUTES),
        idempotency_key=idempotency_key,
    )
    session.add(hold)
    try:
        await session.flush()
    except IntegrityError as exc:  # same key sent at the same moment for another show
        raise idempotency_key_reused() from exc

    # Rows are locked in seat_id order, so two overlapping multi-seat holds cannot deadlock.
    # A seat that another request held first fails the status re-check and is skipped.
    free = (
        select(ShowSeat.seat_id)
        .where(
            ShowSeat.show_id == show.id,
            ShowSeat.seat_id.in_(body.seat_ids),
            ShowSeat.status == "AVAILABLE",
        )
        .order_by(ShowSeat.seat_id)
        .with_for_update()
    )
    held = set(
        await session.scalars(
            update(ShowSeat)
            .where(ShowSeat.show_id == show.id, ShowSeat.seat_id.in_(free))
            .values(status="HELD", hold_id=hold.id)
            .returning(ShowSeat.seat_id)
            .execution_options(synchronize_session=False)
        )
    )
    if len(held) < len(body.seat_ids):
        in_show = set(
            await session.scalars(
                select(ShowSeat.seat_id).where(
                    ShowSeat.show_id == show.id, ShowSeat.seat_id.in_(body.seat_ids)
                )
            )
        )
        if len(in_show) < len(body.seat_ids):
            raise validation_error(
                "Some seats do not belong to this show.",
                [{"loc": ["body", "seat_ids"], "message": "not in this show"}],
            )
        # Raising rolls back the hold and every seat this request managed to take.
        raise AppError(
            409,
            "SEAT_UNAVAILABLE",
            "Some seats are no longer available.",
            {"seat_ids": [str(s) for s in body.seat_ids if s not in held]},
        )

    await session.execute(
        insert(HoldSeat),
        [{"hold_id": hold.id, "show_id": show.id, "seat_id": s} for s in body.seat_ids],
    )
    await session.commit()
    return await _hold_out(session, hold)


async def _own_hold(session: AsyncSession, hold_id: uuid.UUID, user: User) -> Hold:
    hold = await session.get(Hold, hold_id)
    if hold is None or hold.user_id != user.id:
        raise not_found("Hold")
    return hold


@router.get("/holds/{hold_id}")
async def get_hold(
    hold_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> HoldOut:
    return await _hold_out(session, await _own_hold(session, hold_id, user))


@router.delete("/holds/{hold_id}", status_code=204)
async def release_hold(
    hold_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await _own_hold(session, hold_id, user)
    released = await session.scalar(
        update(Hold)
        .where(Hold.id == hold_id, Hold.status == "HELD")
        .values(status="RELEASED")
        .returning(Hold.id)
    )
    if released is None:
        raise AppError(409, "HOLD_NOT_ACTIVE", "This hold can no longer be released.")
    await session.execute(
        update(ShowSeat)
        .where(ShowSeat.hold_id == hold_id, ShowSeat.status == "HELD")
        .values(status="AVAILABLE", hold_id=None)
    )
    await session.commit()
    return Response(status_code=204)
