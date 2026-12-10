"""Catalog (public browsing) and organizer endpoints: US-01, US-02, US-03, US-04, US-05, US-08."""

import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import (
    Text,
    and_,
    cast,
    delete,
    exists,
    func,
    insert,
    literal,
    select,
    tuple_,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import get_optional_user, require_role
from app.config import LOCAL_TZ, settings
from app.db import cache_get, cache_put, get_session
from app.errors import AppError, forbidden, invalid_state, not_found, validation_error
from app.models import (
    Event,
    Order,
    Seat,
    Show,
    ShowSeat,
    Ticket,
    TicketCategory,
    User,
    Venue,
)
from app.schemas import LocalDatetime, Page, decode_cursor, encode_cursor

router = APIRouter(tags=["catalog"])
organizer = require_role("organizer")

EDITABLE = ("DRAFT", "REJECTED")
MAX_POSTER_BYTES = 5 * 1024 * 1024


# ---------- schemas ----------


class EventIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10_000)


class EventPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10_000)


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organizer_id: uuid.UUID
    title: str
    description: str
    status: str
    reject_reason: str | None
    poster_url: str | None
    published_at: LocalDatetime | None
    created_at: LocalDatetime


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    price: int


class VenueBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    city: str


class ShowOut(BaseModel):
    id: uuid.UUID
    starts_at: LocalDatetime
    queue_enabled: bool
    sale_starts_at: LocalDatetime | None
    venue: VenueBrief
    categories: list[CategoryOut]


class EventDetail(EventOut):
    shows: list[ShowOut]


class EventBrief(BaseModel):
    id: uuid.UUID
    title: str
    poster_url: str | None


class ShowListItem(BaseModel):
    show_id: uuid.UUID
    starts_at: LocalDatetime
    event: EventBrief
    venue: VenueBrief
    min_price: int | None
    available_seats: int


class CategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    price: int = Field(gt=0, le=10**12)
    sections: list[str] = Field(min_length=1)


class ShowIn(BaseModel):
    venue_id: uuid.UUID
    starts_at: AwareDatetime
    queue_enabled: bool = False
    sale_starts_at: AwareDatetime | None = None
    categories: list[CategoryIn] = Field(min_length=1, max_length=20)


class ShowPatch(BaseModel):
    starts_at: AwareDatetime | None = None
    queue_enabled: bool | None = None
    # Sending null clears it: on sale right away.
    sale_starts_at: AwareDatetime | None = None


class CategoryPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    price: int | None = Field(default=None, gt=0, le=10**12)


class SectionCount(BaseModel):
    section: str
    seats: int


class VenueOut(VenueBrief):
    address: str
    sections: list[SectionCount]
    total_seats: int


class CategoryRevenue(BaseModel):
    category_id: uuid.UUID
    name: str
    tickets_sold: int
    revenue: int


class RevenueOut(BaseModel):
    show_id: uuid.UUID
    categories: list[CategoryRevenue]
    total_tickets_sold: int
    total_revenue: int


# ---------- shared helpers ----------


async def _owned_event(session: AsyncSession, event_id: uuid.UUID, user: User) -> Event:
    """403 if the caller can see the event but does not own it, 404 if they cannot see it."""
    event = await session.get(Event, event_id)
    if event is None:
        raise not_found("Event")
    if event.organizer_id != user.id:
        raise forbidden() if event.status == "PUBLISHED" else not_found("Event")
    return event


async def _owned_show(session: AsyncSession, show_id: uuid.UUID, user: User) -> Show:
    show = await session.get(Show, show_id)
    if show is None:
        raise not_found("Show")
    await _owned_event(session, show.event_id, user)
    return show


async def _show_out(session: AsyncSession, show: Show) -> ShowOut:
    venue = await session.get(Venue, show.venue_id)
    categories = await session.scalars(
        select(TicketCategory).where(TicketCategory.show_id == show.id).order_by(TicketCategory.id)
    )
    return ShowOut(
        id=show.id,
        starts_at=show.starts_at,
        queue_enabled=show.queue_enabled,
        sale_starts_at=show.sale_starts_at,
        venue=VenueBrief.model_validate(venue),
        categories=[CategoryOut.model_validate(c) for c in categories],
    )


def _future(starts_at: datetime) -> None:
    if starts_at <= datetime.now(UTC):
        raise validation_error(
            "Show must start in the future.", [{"loc": ["body", "starts_at"], "message": "past"}]
        )


def _sale_before_show(show: Show | ShowIn) -> None:
    if show.sale_starts_at is not None and show.sale_starts_at >= show.starts_at:
        raise validation_error(
            "Sales must start before the show.",
            [{"loc": ["body", "sale_starts_at"], "message": "not before starts_at"}],
        )


async def venues_out(session: AsyncSession, venue_ids: list[uuid.UUID] | None = None) -> list:
    venue_q = select(Venue).order_by(Venue.name, Venue.id)
    seat_q = (
        select(Seat.venue_id, Seat.section, func.count())
        .group_by(Seat.venue_id, Seat.section)
        # Sections in the order the venue declared them. PostgreSQL has no min(uuid), and
        # UUIDv7 text sorts the same as its bytes.
        .order_by(func.min(cast(Seat.id, Text)))
    )
    if venue_ids is not None:
        venue_q = venue_q.where(Venue.id.in_(venue_ids))
        seat_q = seat_q.where(Seat.venue_id.in_(venue_ids))
    sections: dict[uuid.UUID, list[SectionCount]] = {}
    for venue_id, section, count in await session.execute(seat_q):
        sections.setdefault(venue_id, []).append(SectionCount(section=section, seats=count))
    return [
        VenueOut(
            id=v.id,
            name=v.name,
            city=v.city,
            address=v.address,
            sections=sections.get(v.id, []),
            total_seats=sum(s.seats for s in sections.get(v.id, [])),
        )
        for v in await session.scalars(venue_q)
    ]


# ---------- public ----------


@router.get("/shows", response_model=Page[ShowListItem])
async def list_shows(
    city: str | None = None,
    from_: AwareDatetime | None = Query(default=None, alias="from"),
    to: AwareDatetime | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Page[ShowListItem]:
    key = f"shows:{city}:{from_}:{to}:{limit}:{cursor}"
    if hit := await cache_get(key):
        return hit
    min_price = (
        select(func.min(TicketCategory.price))
        .where(TicketCategory.show_id == Show.id)
        .scalar_subquery()
    )
    available = (
        select(func.count())
        .select_from(ShowSeat)
        .where(ShowSeat.show_id == Show.id, ShowSeat.status == "AVAILABLE")
        .scalar_subquery()
    )
    stmt = (
        select(Show, Event, Venue, min_price, available)
        .join(Event, Event.id == Show.event_id)
        .join(Venue, Venue.id == Show.venue_id)
        .where(Event.status == "PUBLISHED", Show.starts_at >= (from_ or datetime.now(UTC)))
        .order_by(Show.starts_at, Show.id)
        .limit(limit + 1)
    )
    if to is not None:
        stmt = stmt.where(Show.starts_at <= to)
    if city is not None:
        stmt = stmt.where(Venue.city == city)
    if cursor is not None:
        stmt = stmt.where(tuple_(Show.starts_at, Show.id) > tuple_(*decode_cursor(cursor)))
    rows = (await session.execute(stmt)).all()
    items = [
        ShowListItem(
            show_id=show.id,
            starts_at=show.starts_at,
            event=EventBrief(id=event.id, title=event.title, poster_url=event.poster_url),
            venue=VenueBrief.model_validate(venue),
            min_price=price,
            available_seats=seats,
        )
        for show, event, venue, price, seats in rows[:limit]
    ]
    last = rows[limit - 1][0] if len(rows) > limit else None
    page = Page(items=items, next_cursor=last and encode_cursor(last.starts_at, last.id))
    return await cache_put(key, page)


@router.get("/events/{event_id}", response_model=EventDetail)
async def get_event(
    event_id: uuid.UUID,
    user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_session),
) -> EventDetail:
    # Only published events are cached, and those look the same to everyone.
    if hit := await cache_get(f"event:{event_id}"):
        return hit
    event = await session.get(Event, event_id)
    # Admins see unpublished events too, so they can check shows and prices before approving.
    can_see_draft = user is not None and (
        user.role == "admin" or (event is not None and user.id == event.organizer_id)
    )
    if event is None or (event.status != "PUBLISHED" and not can_see_draft):
        raise not_found("Event")
    shows = await session.scalars(
        select(Show).where(Show.event_id == event.id).order_by(Show.starts_at, Show.id)
    )
    detail = EventDetail(
        **EventOut.model_validate(event).model_dump(),
        shows=[await _show_out(session, s) for s in shows.all()],
    )
    return await cache_put(f"event:{event_id}", detail) if event.status == "PUBLISHED" else detail


@router.get("/shows/{show_id}/seats")
async def seat_map(show_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> dict:
    # Up to CACHE_TTL_SECONDS stale; holds always re-check seats in PostgreSQL.
    if hit := await cache_get(f"seats:{show_id}"):
        return hit
    published = await session.scalar(
        select(Show.id)
        .join(Event, Event.id == Show.event_id)
        .where(Show.id == show_id, Event.status == "PUBLISHED")
    )
    if published is None:
        raise not_found("Show")
    categories = await session.scalars(
        select(TicketCategory).where(TicketCategory.show_id == show_id).order_by(TicketCategory.id)
    )
    rows = await session.execute(
        select(
            Seat.id,
            Seat.section,
            Seat.row_label,
            Seat.number,
            ShowSeat.category_id,
            ShowSeat.status,
        )
        .join(ShowSeat, ShowSeat.seat_id == Seat.id)
        .where(ShowSeat.show_id == show_id)
        .order_by(Seat.id)  # UUIDv7: the order the venue declared its seats in
    )
    sections: dict[str, dict[str, list]] = {}
    for seat_id, section, row_label, number, category_id, status in rows:
        sections.setdefault(section, {}).setdefault(row_label, []).append(
            {"seat_id": seat_id, "number": number, "category_id": category_id, "status": status}
        )
    return await cache_put(
        f"seats:{show_id}",
        {
            "show_id": show_id,
            "categories": [CategoryOut.model_validate(c).model_dump() for c in categories],
            "sections": [
                {
                    "section": s,
                    "rows": [{"row_label": r, "seats": seats} for r, seats in by_row.items()],
                }
                for s, by_row in sections.items()
            ],
            "as_of": datetime.now(LOCAL_TZ).isoformat(),
        },
    )


# ---------- organizer ----------


@router.get("/venues", response_model=list[VenueOut])
async def list_venues(
    _: User = Depends(require_role("organizer", "admin")),
    session: AsyncSession = Depends(get_session),
) -> list[VenueOut]:
    return await venues_out(session)


@router.post("/events", status_code=201, response_model=EventOut)
async def create_event(
    body: EventIn, user: User = Depends(organizer), session: AsyncSession = Depends(get_session)
) -> Event:
    event = Event(organizer_id=user.id, title=body.title, description=body.description)
    session.add(event)
    await session.commit()
    return event


@router.get("/me/events", response_model=Page[EventOut])
async def my_events(
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = None,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> Page[EventOut]:
    stmt = (
        select(Event)
        .where(Event.organizer_id == user.id)
        .order_by(Event.created_at.desc(), Event.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(tuple_(Event.created_at, Event.id) < tuple_(*decode_cursor(cursor)))
    events = (await session.scalars(stmt)).all()
    last = events[limit - 1] if len(events) > limit else None
    return Page(
        items=[EventOut.model_validate(e) for e in events[:limit]],
        next_cursor=last and encode_cursor(last.created_at, last.id),
    )


@router.patch("/events/{event_id}", response_model=EventOut)
async def update_event(
    event_id: uuid.UUID,
    body: EventPatch,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> Event:
    await _owned_event(session, event_id, user)
    changes = body.model_dump(exclude_none=True)
    # Editing a REJECTED event sends it back to DRAFT (US-04).
    event = await session.scalar(
        update(Event)
        .where(Event.id == event_id, Event.status.in_(EDITABLE))
        .values(**changes, status="DRAFT")
        .returning(Event)
    )
    if event is None:
        raise invalid_state("Only DRAFT or REJECTED events can be edited.")
    await session.commit()
    return event


def _image_ext(data: bytes) -> str | None:
    """Detect by content, not by file name."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


@router.post("/events/{event_id}/poster")
async def upload_poster(
    event_id: uuid.UUID,
    file: UploadFile = File(),
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> dict:
    event = await _owned_event(session, event_id, user)
    # A new poster must go through review again, like any other edit (US-04).
    if event.status not in EDITABLE:
        raise invalid_state("The poster can only be changed while the event is DRAFT or REJECTED.")
    data = await file.read(MAX_POSTER_BYTES + 1)
    if len(data) > MAX_POSTER_BYTES:
        raise AppError(422, "FILE_TOO_LARGE", "Poster must be 5 MB or smaller.")
    ext = _image_ext(data)
    if ext is None:
        raise AppError(422, "UNSUPPORTED_FILE", "Poster must be a JPEG, PNG or WebP image.")
    # ponytail: old posters stay on disk; add cleanup if storage ever matters.
    name = f"{event.id}-{uuid.uuid4().hex}.{ext}"
    path = Path(settings.upload_dir) / "posters" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    await run_in_threadpool(path.write_bytes, data)
    event.poster_url = f"{settings.public_base_url}/uploads/posters/{name}"
    event.status = "DRAFT"
    await session.commit()
    return {"poster_url": event.poster_url}


@router.post("/events/{event_id}/submit", response_model=EventOut)
async def submit_event(
    event_id: uuid.UUID,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> Event:
    await _owned_event(session, event_id, user)
    has_show = exists().where(Show.event_id == Event.id)
    event = await session.scalar(
        update(Event)
        .where(Event.id == event_id, Event.status == "DRAFT", has_show)
        .values(status="PENDING_REVIEW")
        .returning(Event)
    )
    if event is None:
        raise invalid_state("Only a DRAFT event with at least one show can be submitted.")
    await session.commit()
    return event


@router.post("/events/{event_id}/shows", status_code=201, response_model=ShowOut)
async def create_show(
    event_id: uuid.UUID,
    body: ShowIn,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> ShowOut:
    event = await _owned_event(session, event_id, user)
    if event.status not in EDITABLE:
        raise invalid_state("Shows can only be added while the event is DRAFT or REJECTED.")
    _future(body.starts_at)
    _sale_before_show(body)
    if await session.get(Venue, body.venue_id) is None:
        raise validation_error(
            "Venue not found.", [{"loc": ["body", "venue_id"], "message": "not found"}]
        )
    names = [c.name for c in body.categories]
    if len(set(names)) != len(names):
        raise validation_error("Category names must be unique.")
    assigned = [s for c in body.categories for s in c.sections]
    venue_sections = set(
        await session.scalars(select(Seat.section).where(Seat.venue_id == body.venue_id).distinct())
    )
    if len(set(assigned)) != len(assigned) or set(assigned) != venue_sections:
        raise validation_error(
            "Every section of the venue must be assigned to exactly one category.",
            [
                {
                    "loc": ["body", "categories"],
                    "message": f"venue sections: {sorted(venue_sections)}",
                }
            ],
        )

    show = Show(
        event_id=event.id,
        venue_id=body.venue_id,
        starts_at=body.starts_at,
        queue_enabled=body.queue_enabled,
        sale_starts_at=body.sale_starts_at,
    )
    session.add(show)
    await session.flush()
    for c in body.categories:
        category = TicketCategory(show_id=show.id, name=c.name, price=c.price)
        session.add(category)
        await session.flush()
        await session.execute(
            insert(ShowSeat).from_select(
                ["show_id", "seat_id", "category_id"],
                select(literal(show.id), Seat.id, literal(category.id)).where(
                    Seat.venue_id == body.venue_id, Seat.section.in_(c.sections)
                ),
            )
        )
    event.status = "DRAFT"  # adding a show to a REJECTED event is an edit (US-04)
    await session.commit()
    return await _show_out(session, show)


@router.patch("/shows/{show_id}", response_model=ShowOut)
async def update_show(
    show_id: uuid.UUID,
    body: ShowPatch,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> ShowOut:
    show = await _owned_show(session, show_id, user)
    if body.starts_at is not None:
        _future(body.starts_at)
        show.starts_at = body.starts_at
    if body.queue_enabled is not None:
        show.queue_enabled = body.queue_enabled
    if "sale_starts_at" in body.model_fields_set:
        show.sale_starts_at = body.sale_starts_at
    _sale_before_show(show)
    await session.commit()
    await session.refresh(show)
    return await _show_out(session, show)


@router.delete("/shows/{show_id}", status_code=204)
async def delete_show(
    show_id: uuid.UUID,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> Response:
    show = await _owned_show(session, show_id, user)
    paid = exists().where(Order.show_id == show_id, Order.status == "PAID")
    if await session.scalar(select(paid)):
        raise AppError(409, "SHOW_HAS_SALES", "This show has paid orders and cannot be deleted.")
    # Same rule as adding a show. Holds need a PUBLISHED event and PUBLISHED is final,
    # so a show that passes this check has no booking history.
    event = await session.get(Event, show.event_id)
    if event.status not in EDITABLE:
        raise invalid_state("Shows can only be deleted while the event is DRAFT or REJECTED.")
    await session.execute(delete(ShowSeat).where(ShowSeat.show_id == show_id))
    await session.execute(delete(TicketCategory).where(TicketCategory.show_id == show_id))
    await session.execute(delete(Show).where(Show.id == show_id))
    event.status = "DRAFT"  # deleting a show of a REJECTED event is an edit (US-04)
    await session.commit()
    return Response(status_code=204)


@router.patch("/ticket-categories/{category_id}", response_model=CategoryOut)
async def update_category(
    category_id: uuid.UUID,
    body: CategoryPatch,
    user: User = Depends(organizer),
    session: AsyncSession = Depends(get_session),
) -> TicketCategory:
    category = await session.get(TicketCategory, category_id)
    if category is None:
        raise not_found("Ticket category")
    await _owned_show(session, category.show_id, user)
    # Tickets already sold keep their own price column, so this never rewrites history.
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(category, field, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise validation_error("A category with this name already exists for the show.") from exc
    await session.refresh(category)
    return category


@router.get("/shows/{show_id}/revenue", response_model=RevenueOut)
async def show_revenue(
    show_id: uuid.UUID,
    user: User = Depends(require_role("organizer", "admin")),
    session: AsyncSession = Depends(get_session),
) -> RevenueOut:
    show = await session.get(Show, show_id)
    owner = show and await session.scalar(
        select(Event.organizer_id).where(Event.id == show.event_id)
    )
    if show is None or (user.role != "admin" and owner != user.id):
        raise not_found("Show")
    paid_order_ids = select(Order.id).where(Order.show_id == show_id, Order.status == "PAID")
    rows = await session.execute(
        select(
            TicketCategory.id,
            TicketCategory.name,
            func.count(Ticket.id),
            func.coalesce(func.sum(Ticket.price), 0),
        )
        .outerjoin(
            Ticket,
            and_(Ticket.category_id == TicketCategory.id, Ticket.order_id.in_(paid_order_ids)),
        )
        .where(TicketCategory.show_id == show_id)
        .group_by(TicketCategory.id, TicketCategory.name)
        .order_by(TicketCategory.id)
    )
    categories = [
        CategoryRevenue(category_id=cid, name=name, tickets_sold=sold, revenue=revenue)
        for cid, name, sold, revenue in rows
    ]
    return RevenueOut(
        show_id=show_id,
        categories=categories,
        total_tickets_sold=sum(c.tickets_sold for c in categories),
        total_revenue=sum(c.revenue for c in categories),
    )
