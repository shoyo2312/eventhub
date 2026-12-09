"""Create the first admin: `uv run python -m app.seed admin admin@example.com --name "Admin"`."""

import argparse
import asyncio
import getpass

from app.auth.security import hash_password
from app.db import SessionLocal, engine
from app.models import User


async def create_admin(email: str, password: str, full_name: str) -> None:
    async with SessionLocal() as session:
        session.add(
            User(
                email=email,
                password_hash=hash_password(password),
                full_name=full_name,
                role="admin",
            )
        )
        await session.commit()
    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.seed")
    sub = parser.add_subparsers(dest="command", required=True)
    admin = sub.add_parser("admin", help="create an admin user")
    admin.add_argument("email")
    admin.add_argument("--name", default="Admin")
    args = parser.parse_args()

    password = getpass.getpass("Password (10+ characters): ")
    if len(password) < 10:
        raise SystemExit("Password must be at least 10 characters.")
    asyncio.run(create_admin(args.email, password, args.name))
    print(f"Admin {args.email} created.")


if __name__ == "__main__":
    main()
