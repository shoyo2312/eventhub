"""Waiting room: US-30 join the queue, US-31 get admitted.

Ticket-number model from docs/reference-design-cticket.md: each customer gets a number once,
and `serving` moves forward at QUEUE_ADMIT_PER_SECOND. Position = number - serving, so a poll
reads a few keys instead of ranking a list. Everything lives in Redis: losing it costs queue
positions, never seats, because holds are decided by PostgreSQL.
"""

import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_role
from app.config import settings
from app.db import get_session, redis_client
from app.errors import AppError, invalid_state, not_found
from app.models import Event, Show, User
from app.schemas import LocalDatetime

ADMISSION_MINUTES = 10
# Its own key, so a queue or admission token can never pass as an access token.
_KEY = settings.jwt_secret + ":waiting-room"

router = APIRouter(tags=["queue"])
customer = require_role("customer")

# KEYS: num (hash user -> number), pre (set of users who joined before on-sale), seq (last
# number given out; exists once the sale is open), serving (float), last (time serving was
# moved), admitted (hash user -> admission time).
# ARGV: rate, due ('1' once on-sale time has passed), seed, user, admission seconds, expire at.
_PRELUDE = """
local num, pre, seq, serving, last, admitted = KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5], KEYS[6]
local rate, due, user, window = tonumber(ARGV[1]), ARGV[2] == '1', ARGV[4], tonumber(ARGV[5])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000

-- Queue keys are useless once the show is over.
local function done(result)
  for _, k in ipairs(KEYS) do redis.call('EXPIREAT', k, ARGV[6]) end
  return result
end

-- At on-sale time, everyone who joined early gets numbers 1..n in random order, once.
local function open()
  if redis.call('EXISTS', seq) == 1 then return end
  local users = redis.call('SMEMBERS', pre)
  math.randomseed(tonumber(ARGV[3]))
  for i = #users, 2, -1 do
    local j = math.random(i)
    users[i], users[j] = users[j], users[i]
  end
  for i, u in ipairs(users) do redis.call('HSET', num, u, i) end
  redis.call('SET', seq, #users)
  redis.call('SET', last, tostring(now))
  redis.call('DEL', pre)
end

-- Moves serving forward at `rate` per second, never past the last number given out, so a
-- burst of joiners after a quiet spell is still let in at the fixed rate.
local function advance()
  local s = tonumber(redis.call('GET', serving) or '0')
  local l = tonumber(redis.call('GET', last) or tostring(now))
  s = math.min(s + (now - l) * rate, tonumber(redis.call('GET', seq) or '0'))
  redis.call('SET', serving, tostring(s))
  redis.call('SET', last, tostring(now))
  return s
end

if due then open() end
"""

# Returns the customer's number, or nil while they wait for on-sale time.
_JOIN = redis_client.register_script(
    _PRELUDE
    + """
local n = redis.call('HGET', num, user)
if n then
  local at = redis.call('HGET', admitted, user)
  if not at or now - tonumber(at) < window then return done(tonumber(n)) end
  -- Their admission ran out: joining again puts them at the back.
  redis.call('HDEL', admitted, user)
end
if redis.call('EXISTS', seq) == 0 then
  redis.call('SADD', pre, user)
  return done(nil)
end
advance()
n = redis.call('INCR', seq)
redis.call('HSET', num, user, n)
return done(n)
"""
)

# Returns {} if not in the queue, {0} while waiting for on-sale time, {number, serving} while
# waiting, or {number, serving, admitted_at} once admitted.
_STATUS = redis_client.register_script(
    _PRELUDE
    + """
local n = redis.call('HGET', num, user)
if not n then
  if redis.call('SISMEMBER', pre, user) == 1 then return {0} end
  return {}
end
n = tonumber(n)
local s = math.floor(advance())
if n > s then return done({n, s}) end
local at = redis.call('HGET', admitted, user)
if not at then
  at = tostring(now)
  redis.call('HSET', admitted, user, at)
end
return done({n, s, at})
"""
)


class JoinOut(BaseModel):
    queue_token: str
    # null until on-sale time for customers who joined early: they are numbered in random order.
    number: int | None


class StatusOut(BaseModel):
    status: str  # WAITING, ADMITTED or EXPIRED
    position: int | None = None
    poll_after_ms: int | None = None
    admission_token: str | None = None
    admission_expires_at: LocalDatetime | None = None


def _keys(show_id: uuid.UUID) -> list[str]:
    names = ("num", "pre", "seq", "serving", "last", "admitted")
    return [f"queue:{show_id}:{name}" for name in names]


def _args(show: Show, user: User) -> list:
    due = show.sale_starts_at is None or show.sale_starts_at <= datetime.now(UTC)
    return [
        settings.queue_admit_per_second,
        "1" if due else "0",
        secrets.randbits(31),
        str(user.id),
        ADMISSION_MINUTES * 60,
        # A day after the show starts, kept for support questions.
        int((show.starts_at + timedelta(days=1)).timestamp()),
    ]


def _sign(claims: dict) -> str:
    return jwt.encode(claims, _KEY, algorithm="HS256")


def _verify(token: str, typ: str) -> dict | None:
    try:
        claims = jwt.decode(token, _KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    return claims if claims.get("typ") == typ else None


def check_admission(token: str | None, user_id: uuid.UUID, show_id: uuid.UUID) -> None:
    """Raises 403 NOT_ADMITTED unless the token admits this customer to this show."""
    claims = _verify(token, "admission") if token else None
    if claims is None or claims.get("sub") != str(user_id) or claims.get("show") != str(show_id):
        raise AppError(
            403, "NOT_ADMITTED", "This show uses a waiting room. Join the queue and wait your turn."
        )


async def _published_show(session: AsyncSession, show_id: uuid.UUID) -> Show:
    show = await session.scalar(
        select(Show).join(Event).where(Show.id == show_id, Event.status == "PUBLISHED")
    )
    if show is None:
        raise not_found("Show")
    return show


def _clamp_ms(ms: float) -> int:
    return int(min(10_000, max(1_000, ms)))


@router.post("/shows/{show_id}/queue")
async def join_queue(
    show_id: uuid.UUID,
    user: User = Depends(customer),
    session: AsyncSession = Depends(get_session),
) -> JoinOut:
    show = await _published_show(session, show_id)
    if not show.queue_enabled:
        raise AppError(409, "QUEUE_DISABLED", "This show does not use a waiting room.")
    if show.starts_at <= datetime.now(UTC):
        raise invalid_state("This show has already started.")
    number = await _JOIN(keys=_keys(show.id), args=_args(show, user))
    token = _sign({"typ": "queue", "sub": str(user.id), "show": str(show.id)})
    return JoinOut(queue_token=token, number=number)


@router.get("/queue/{queue_token}", response_model_exclude_none=True)
async def queue_status(
    queue_token: str,
    user: User = Depends(customer),
    session: AsyncSession = Depends(get_session),
) -> StatusOut:
    claims = _verify(queue_token, "queue")
    if claims is None or claims.get("sub") != str(user.id):
        raise not_found("Queue entry")
    show = await _published_show(session, uuid.UUID(claims["show"]))
    result = await _STATUS(keys=_keys(show.id), args=_args(show, user))
    if not result:  # Redis lost the queue, or it expired with the show: join again.
        raise not_found("Queue entry")
    if len(result) == 1:  # joined early, numbers are drawn at on-sale time
        until_sale = (show.sale_starts_at - datetime.now(UTC)).total_seconds()
        return StatusOut(status="WAITING", poll_after_ms=_clamp_ms(until_sale * 1000))
    if len(result) == 2:
        position = int(result[0]) - int(result[1])
        # About half the expected wait: often enough to notice the turn, no more.
        wait_ms = position * 500 / settings.queue_admit_per_second
        return StatusOut(status="WAITING", position=position, poll_after_ms=_clamp_ms(wait_ms))
    expires = datetime.fromtimestamp(float(result[2]), UTC) + timedelta(minutes=ADMISSION_MINUTES)
    if expires <= datetime.now(UTC):
        return StatusOut(status="EXPIRED")
    token = _sign({"typ": "admission", "sub": str(user.id), "show": str(show.id), "exp": expires})
    return StatusOut(status="ADMITTED", admission_token=token, admission_expires_at=expires)
