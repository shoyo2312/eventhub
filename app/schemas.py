"""Response helpers shared by every router: local-time datetimes and cursor pagination."""

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, PlainSerializer

from app.config import LOCAL_TZ
from app.errors import validation_error

# Stored in UTC, shown in Asia/Ho_Chi_Minh (+07:00).
LocalDatetime = Annotated[
    datetime, PlainSerializer(lambda d: d.astimezone(LOCAL_TZ).isoformat(), return_type=str)
]


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None


def encode_cursor(sort_value: datetime, row_id: uuid.UUID) -> str:
    raw = json.dumps({"s": sort_value.isoformat(), "i": str(row_id)}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        return datetime.fromisoformat(data["s"]), uuid.UUID(data["i"])
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise validation_error(
            "Invalid cursor.", [{"loc": ["query", "cursor"], "message": "invalid"}]
        ) from exc
