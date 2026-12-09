"""Admin endpoints for phase B: event review (US-04), venues (US-03), roles (US-06)."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, insert, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.router import UserOut
from app.auth.security import require_role
from app.catalog.router import EventOut, VenueOut, venues_out
from app.db import get_session
from app.errors import invalid_state, not_found
from app.models import Event, Seat, User, Venue
from app.schemas import Page, decode_cursor, encode_cursor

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
