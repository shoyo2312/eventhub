"""US-06 register and log in, US-07 password reset."""

import re

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import update

from app.auth import router as auth_router
from app.catalog import router as catalog_router
from app.config import Settings
from app.db import SessionLocal
from app.main import app
from app.models import PasswordResetToken
from tests.conftest import PASSWORD


async def _login(client, email, password):
    return await client.post("/auth/token", data={"username": email, "password": password})


async def test_register_login_me(client):
    r = await client.post(
        "/auth/register",
        json={"email": "lan@example.com", "password": PASSWORD, "full_name": "Nguyễn Thị Lan"},
    )
    assert r.status_code == 201
    assert r.json()["role"] == "customer"
    assert "password" not in str(r.json())

    r = await _login(client, "LAN@example.com", PASSWORD)
    assert r.status_code == 200
    token = r.json()["access_token"]

    r = await client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["email"] == "lan@example.com"


async def test_register_rejects_taken_email_case_insensitively(client, make_user):
    await make_user(email="taken@example.com")
    r = await client.post(
        "/auth/register",
        json={"email": "Taken@Example.com", "password": PASSWORD, "full_name": "X"},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_register_validates_password_length(client):
    r = await client.post(
        "/auth/register", json={"email": "a@example.com", "password": "short", "full_name": "A"}
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert r.json()["error"]["details"]["fields"]


async def test_login_errors_do_not_reveal_which_part_was_wrong(client, make_user):
    user, _ = await make_user()
    wrong_password = await _login(client, user.email, "wrong password!!")
    unknown_email = await _login(client, "nobody@example.com", PASSWORD)
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert wrong_password.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_me_requires_valid_token(client):
    assert (await client.get("/me")).json()["error"]["code"] == "UNAUTHENTICATED"
    r = await client.get("/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401


async def test_password_reset_works_once(client, make_user, monkeypatch):
    sent = []
    monkeypatch.setattr(auth_router, "send_email", lambda to, subject, body: sent.append(body))
    user, _ = await make_user()

    r = await client.post("/auth/password-reset/request", json={"email": user.email})
    assert r.status_code == 202
    token = re.search(r"token=(\S+)", sent[0]).group(1)

    new_password = "a brand new password"
    r = await client.post(
        "/auth/password-reset/confirm", json={"token": token, "new_password": new_password}
    )
    assert r.status_code == 204
    assert (await _login(client, user.email, new_password)).status_code == 200
    assert (await _login(client, user.email, PASSWORD)).status_code == 401

    r = await client.post(
        "/auth/password-reset/confirm", json={"token": token, "new_password": "yet another one!"}
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_RESET_TOKEN"


async def test_password_reset_does_not_reveal_unknown_email(client, monkeypatch):
    sent = []
    monkeypatch.setattr(auth_router, "send_email", lambda *args: sent.append(args))
    r = await client.post("/auth/password-reset/request", json={"email": "ghost@example.com"})
    assert r.status_code == 202
    assert sent == []


async def test_expired_reset_token_is_rejected(client, make_user, monkeypatch):
    sent = []
    monkeypatch.setattr(auth_router, "send_email", lambda to, subject, body: sent.append(body))
    user, _ = await make_user()
    await client.post("/auth/password-reset/request", json={"email": user.email})
    token = re.search(r"token=(\S+)", sent[0]).group(1)
    async with SessionLocal() as session:
        await session.execute(
            update(PasswordResetToken).values(expires_at=PasswordResetToken.created_at)
        )
        await session.commit()

    r = await client.post(
        "/auth/password-reset/confirm",
        json={"token": token, "new_password": "a brand new password"},
    )
    assert r.json()["error"]["code"] == "INVALID_RESET_TOKEN"


async def test_only_admin_changes_roles(client, make_user):
    user, user_headers = await make_user()
    _, admin_headers = await make_user("admin")

    r = await client.patch(
        f"/admin/users/{user.id}", json={"role": "organizer"}, headers=user_headers
    )
    assert r.status_code == 403

    r = await client.patch(
        f"/admin/users/{user.id}", json={"role": "organizer"}, headers=admin_headers
    )
    assert r.status_code == 200
    # The role is read from the database, so the old token already carries the new role.
    assert (await client.get("/me", headers=user_headers)).json()["role"] == "organizer"


async def test_health(client):
    assert (await client.get("http://test/health/live")).json() == {"status": "ok"}
    r = await client.get("http://test/health/ready")
    assert r.status_code == 200
    assert r.json()["checks"] == {"database": "ok", "redis": "ok"}


async def test_unexpected_error_uses_the_error_body(make_user, monkeypatch):
    async def broken(*args):
        raise RuntimeError("database exploded")

    monkeypatch.setattr(catalog_router, "venues_out", broken)
    _, org_h = await make_user("organizer")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test/api/v1") as client:
        r = await client.get("/venues", headers=org_h)
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "exploded" not in r.text


def test_production_requires_payment_settings():
    base = {"jwt_secret": "x" * 32, "app_env": "production", "_env_file": None}
    with pytest.raises(ValidationError, match="SEPAY_API_TOKEN"):
        Settings(**base, sepay_webhook_secret="s", bank_account_number="1")
    Settings(**base, sepay_webhook_secret="s", sepay_api_token="t", bank_account_number="1")
