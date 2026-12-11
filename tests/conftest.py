"""Tests run against a real PostgreSQL 18 database, `eventhub_test`, recreated for each run."""

import asyncio
import itertools
import os
import tempfile
from pathlib import Path

# Must be set before anything imports app.config.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://eventhub:eventhub@localhost:5432/eventhub_test"
)
# Its own Redis database, flushed after every test.
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
# Most tests read seat maps right after changing them; test_queue.py turns caching on.
os.environ["CACHE_TTL_SECONDS"] = "0"
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="eventhub-uploads-")
os.environ["SMTP_HOST"] = ""
os.environ.setdefault("JWT_SECRET", "test-only-jwt-secret-that-is-long-enough")
os.environ["SEPAY_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["SEPAY_API_TOKEN"] = ""  # tests never call SePay; they replace find_transfers
os.environ["BANK_ACCOUNT_NUMBER"] = "0123456789"  # the account tests' webhooks pay into

import asyncpg  # noqa: E402
import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import make_url, text  # noqa: E402

from app.auth.security import create_access_token, hash_password  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine, redis_client  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402

PASSWORD = "correct horse battery"
_PASSWORD_HASH = hash_password(PASSWORD)
_emails = itertools.count()


async def _recreate_database() -> None:
    url = make_url(settings.database_url)
    conn = await asyncpg.connect(
        user=url.username, password=url.password, host=url.host, port=url.port, database="postgres"
    )
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{url.database}"')
    finally:
        await conn.close()


@pytest.fixture(scope="session", autouse=True)
def database():
    asyncio.run(_recreate_database())
    # Building the schema through Alembic also tests the migration.
    command.upgrade(Config(Path(__file__).parents[1] / "alembic.ini"), "head")


@pytest.fixture(autouse=True)
async def _clean_tables(database):
    yield
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
    await redis_client.flushdb()


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1") as c:
        yield c


@pytest.fixture
def make_user():
    """Creates a user directly in the database and returns (user, auth headers)."""

    async def _make(role: str = "customer", email: str | None = None):
        async with SessionLocal() as session:
            user = User(
                email=email or f"{role}{next(_emails)}@example.com",
                password_hash=_PASSWORD_HASH,
                full_name="Test User",
                role=role,
            )
            session.add(user)
            await session.commit()
        return user, {"Authorization": f"Bearer {create_access_token(user.id)}"}

    return _make


@pytest.fixture
async def published(client, make_user) -> dict:
    """A published show with 9 seats: A-1-1..3 and A-2-1..2 are VIP, B-1-1..4 Standard."""
    from tests.test_catalog import make_event, make_venue, publish

    _, admin_h = await make_user("admin")
    _, org_h = await make_user("organizer")
    venue = await make_venue(client, admin_h)
    event_id, [show] = await make_event(client, org_h, venue["id"])
    await publish(client, event_id, org_h, admin_h)
    return {"show_id": show["id"], "organizer": org_h, "admin": admin_h}


@pytest.fixture
async def show(published) -> str:
    return published["show_id"]
