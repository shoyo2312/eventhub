import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import (
    DUMMY_HASH,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.config import settings
from app.db import get_session
from app.errors import AppError
from app.mailer import send_email
from app.models import PasswordResetToken, User

router = APIRouter(tags=["auth"])

RESET_TOKEN_TTL = timedelta(minutes=30)
Password = Field(min_length=10, max_length=128)


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Password
    full_name: str = Field(min_length=1, max_length=200)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    role: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class ResetRequestIn(BaseModel):
    email: EmailStr


class ResetConfirmIn(BaseModel):
    token: str = Field(min_length=1, max_length=200)
    new_password: str = Password


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _find_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(func.lower(User.email) == email.lower()))


@router.post("/auth/register", status_code=201, response_model=UserOut)
async def register(body: RegisterIn, session: AsyncSession = Depends(get_session)) -> User:
    user = User(
        email=body.email,
        password_hash=await run_in_threadpool(hash_password, body.password),
        full_name=body.full_name,
        role="customer",  # organizer and admin are granted by an admin, never self-assigned
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise AppError(409, "EMAIL_TAKEN", "This email is already registered.") from exc
    return user


@router.post("/auth/token", response_model=TokenOut)
async def login(
    form: OAuth2PasswordRequestForm = Depends(), session: AsyncSession = Depends(get_session)
) -> TokenOut:
    user = await _find_by_email(session, form.username)
    ok = await run_in_threadpool(
        verify_password, user.password_hash if user else DUMMY_HASH, form.password
    )
    if user is None or not ok:
        raise AppError(401, "INVALID_CREDENTIALS", "Wrong email or password.")
    return TokenOut(
        access_token=create_access_token(user.id), expires_in=settings.jwt_expires_seconds
    )


@router.post("/auth/password-reset/request", status_code=202)
async def request_password_reset(
    body: ResetRequestIn, tasks: BackgroundTasks, session: AsyncSession = Depends(get_session)
) -> Response:
    # Same response whether or not the email exists, so accounts cannot be discovered.
    user = await _find_by_email(session, body.email)
    if user is not None:
        token = secrets.token_urlsafe(32)
        session.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=_token_hash(token),
                expires_at=datetime.now(UTC) + RESET_TOKEN_TTL,
            )
        )
        await session.commit()
        link = f"{settings.public_base_url}/reset-password?token={token}"
        tasks.add_task(
            send_email,
            user.email,
            "Reset your EventHub password",
            f"Open this link within 30 minutes to set a new password:\n{link}\n\n"
            "If you did not ask for this, ignore this email.",
        )
    return Response(status_code=202)


@router.post("/auth/password-reset/confirm", status_code=204)
async def confirm_password_reset(
    body: ResetConfirmIn, session: AsyncSession = Depends(get_session)
) -> Response:
    # One conditional UPDATE: two concurrent uses of the same token cannot both succeed.
    user_id = await session.scalar(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.token_hash == _token_hash(body.token),
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > func.now(),
        )
        .values(used_at=func.now())
        .returning(PasswordResetToken.user_id)
    )
    if user_id is None:
        raise AppError(422, "INVALID_RESET_TOKEN", "Reset link is wrong, expired or already used.")
    new_hash = await run_in_threadpool(hash_password, body.new_password)
    await session.execute(update(User).where(User.id == user_id).values(password_hash=new_hash))
    # Any other outstanding links for this account stop working too.
    await session.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=func.now())
    )
    await session.commit()
    return Response(status_code=204)


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)) -> User:
    return user
