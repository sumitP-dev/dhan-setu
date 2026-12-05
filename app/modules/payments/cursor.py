"""Page cursors for the payment history: where the previous page stopped.

A cursor is the (created_at, id) of the last payment shown, so new payments arriving
while the user scrolls never shift or repeat rows. It's opaque to the app but not
secret: the list is always limited to the signed-in user's own payments.
"""

import base64
import binascii
import uuid
from datetime import datetime

from app.common.exceptions import InvalidInputError

MAX_CURSOR_LENGTH = 200


def invalid_cursor() -> InvalidInputError:
    return InvalidInputError(
        "This page link is no longer valid. Load the list again.", code="invalid_cursor"
    )


def encode_cursor(created_at: datetime, payment_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{payment_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    if len(cursor) > MAX_CURSOR_LENGTH:
        raise invalid_cursor()
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        when, _, payment_id = raw.partition("|")
        created_at = datetime.fromisoformat(when)
        parsed_id = uuid.UUID(payment_id)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise invalid_cursor() from exc
    if created_at.tzinfo is None:
        raise invalid_cursor()
    return created_at, parsed_id
