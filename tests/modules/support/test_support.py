import uuid
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.admin.models import AdminAuditLog
from app.modules.support.masking import MASKED_CARD
from app.modules.support.models import SupportMessage
from tests.helpers import (
    add_saved_card,
    bearer,
    make_payment,
    register,
    register_admin,
    register_kyc_verified,
)

if TYPE_CHECKING:
    from app.modules.payments.gateway.fake import FakePaymentGateway

TICKETS = "/api/v1/support/tickets"
ADMIN_TICKETS = "/api/v1/admin/support/tickets"

Headers = dict[str, str]


@pytest.fixture
async def asha(client: AsyncClient) -> Headers:
    """A customer who hasn't done KYC: support is open to everyone."""
    body = await register(client)
    return bearer(body["tokens"]["access_token"])


@pytest.fixture
async def ravi(client: AsyncClient) -> Headers:
    body = await register(
        client, email="ravi@example.com", phone="9123456780", full_name="Ravi Kumar"
    )
    return bearer(body["tokens"]["access_token"])


@pytest.fixture
async def admin(client: AsyncClient, app: FastAPI) -> tuple[str, Headers]:
    body, headers = await register_admin(client, app)
    return body["user"]["id"], headers


@pytest.fixture
def admin_headers(admin: tuple[str, Headers]) -> Headers:
    return admin[1]


async def start_chat(
    client: AsyncClient, headers: Headers, message: str = "My payment failed", **extra: Any
) -> dict[str, Any]:
    response = await client.post(
        TICKETS, headers=headers, json={"category": "payment", "message": message, **extra}
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def send(
    client: AsyncClient, url: str, headers: Headers, body: str, **extra: Any
) -> dict[str, Any]:
    response = await client.post(url, headers=headers, json={"body": body, **extra})
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


async def get(client: AsyncClient, url: str, headers: Headers, **params: Any) -> dict[str, Any]:
    response = await client.get(url, headers=headers, params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- Customer: starting and writing


async def test_start_a_chat(client: AsyncClient, asha: Headers) -> None:
    body = await start_chat(client, asha, message="My payment failed\nbut money was taken")

    ticket = body["ticket"]
    assert ticket["status"] == "open"
    assert ticket["handler"] == "human"
    assert ticket["category"] == "payment"
    assert ticket["subject"] == "My payment failed"  # the first line
    assert ticket["message_count"] == 1
    assert ticket["unread_count"] == 0
    assert ticket["payment"] is None
    assert [(m["seq"], m["sender"]) for m in body["messages"]] == [(1, "customer")]


async def test_long_first_line_makes_a_short_subject(client: AsyncClient, asha: Headers) -> None:
    message = "I tried to pay my electricity bill three times today and every time it said failed"
    body = await start_chat(client, asha, message=message)
    assert body["ticket"]["subject"].endswith("…")
    assert len(body["ticket"]["subject"]) <= 61


async def test_given_subject_is_used(client: AsyncClient, asha: Headers) -> None:
    body = await start_chat(client, asha, subject="  Refund question  ")
    assert body["ticket"]["subject"] == "Refund question"


async def test_card_numbers_are_never_stored(
    client: AsyncClient, asha: Headers, db_session: AsyncSession
) -> None:
    body = await start_chat(client, asha, message="Card 4111 1111 1111 1111 was charged twice")
    await send(client, f"{TICKETS}/{body['ticket']['id']}/messages", asha, "also 5555555555554444")

    stored = (await db_session.scalars(select(SupportMessage.body))).all()
    assert stored == [
        f"Card {MASKED_CARD} was charged twice",
        f"also {MASKED_CARD}",
    ]
    assert "4111" not in body["ticket"]["subject"]


async def test_needs_sign_in(client: AsyncClient) -> None:
    assert (await client.get(TICKETS)).status_code == 401
    response = await client.post(TICKETS, json={"category": "other", "message": "hi"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "payload",
    [
        {"category": "payment", "message": "   "},
        {"category": "payment", "message": "x" * 2001},
        {"category": "nope", "message": "hi"},
        {"category": "payment", "message": "hi", "client_message_id": "short"},
        {"category": "payment", "message": "hi", "status": "resolved"},
    ],
)
async def test_bad_new_chats(client: AsyncClient, asha: Headers, payload: dict[str, Any]) -> None:
    response = await client.post(TICKETS, headers=asha, json=payload)
    assert response.status_code == 422, response.text


async def test_messages_in_order_and_polling(client: AsyncClient, asha: Headers) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    url = f"{TICKETS}/{ticket_id}/messages"
    second = await send(client, url, asha, "Any update?")
    assert (second["seq"], second["sender"]) == (2, "customer")
    await send(client, url, asha, "Hello?")

    everything = await get(client, url, asha)
    assert [m["body"] for m in everything["items"]] == [
        "My payment failed",
        "Any update?",
        "Hello?",
    ]
    assert everything["latest_seq"] == 3
    assert everything["ticket_status"] == "open"

    newer = await get(client, url, asha, after_seq=2)
    assert [m["seq"] for m in newer["items"]] == [3]
    assert (await get(client, url, asha, after_seq=3))["items"] == []


async def test_a_retried_message_is_stored_once(client: AsyncClient, asha: Headers) -> None:
    created = await start_chat(client, asha, client_message_id="first-message-1")
    ticket_id = created["ticket"]["id"]
    url = f"{TICKETS}/{ticket_id}/messages"

    one = await send(client, url, asha, "Hello?", client_message_id="message-0002")
    again = await send(client, url, asha, "Hello?", client_message_id="message-0002")
    assert one == again
    assert (await get(client, url, asha))["latest_seq"] == 2


async def test_a_retried_new_chat_is_made_once(
    client: AsyncClient, asha: Headers, ravi: Headers
) -> None:
    one = await start_chat(client, asha, client_message_id="first-message-1")
    again = await start_chat(client, asha, client_message_id="first-message-1")
    assert again["ticket"]["id"] == one["ticket"]["id"]
    assert again["messages"] == one["messages"]
    assert (await get(client, TICKETS, asha))["total"] == 1

    # The id only matches the same customer's chats.
    other = await start_chat(client, ravi, client_message_id="first-message-1")
    assert other["ticket"]["id"] != one["ticket"]["id"]


async def test_chats_are_private(client: AsyncClient, asha: Headers, ravi: Headers) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    for method, path in (
        ("GET", f"{TICKETS}/{ticket_id}"),
        ("GET", f"{TICKETS}/{ticket_id}/messages"),
        ("POST", f"{TICKETS}/{ticket_id}/resolve"),
    ):
        response = await client.request(method, path, headers=ravi)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "support_ticket_not_found"
    response = await client.post(
        f"{TICKETS}/{ticket_id}/messages", headers=ravi, json={"body": "hi"}
    )
    assert response.status_code == 404
    assert (await get(client, TICKETS, ravi))["items"] == []


# ---- Customer: linked payments


async def test_chat_about_a_payment(client: AsyncClient, app: FastAPI) -> None:
    body = await register_kyc_verified(client, app)
    headers = bearer(body["tokens"]["access_token"])
    gateway: FakePaymentGateway = app.state.payment_gateway
    card = await add_saved_card(client, headers, gateway)
    payment = await make_payment(client, headers, gateway, card, outcome="failed")

    created = await start_chat(client, headers, payment_id=payment["id"])
    linked = created["ticket"]["payment"]
    assert linked["id"] == payment["id"]
    assert (linked["status"], linked["method"], linked["amount_paise"]) == (
        "failed",
        "card",
        50_000,
    )
    assert linked["bill"] is None


async def test_only_your_own_payment(client: AsyncClient, app: FastAPI, asha: Headers) -> None:
    body = await register_kyc_verified(
        client, app, email="ravi@example.com", phone="9123456780", full_name="Ravi Kumar"
    )
    ravi = bearer(body["tokens"]["access_token"])
    gateway: FakePaymentGateway = app.state.payment_gateway
    card = await add_saved_card(client, ravi, gateway)
    payment = await make_payment(client, ravi, gateway, card)

    for payment_id in (payment["id"], str(uuid.uuid4())):
        response = await client.post(
            TICKETS,
            headers=asha,
            json={"category": "payment", "message": "hi", "payment_id": payment_id},
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "payment_not_found"


# ---- Customer: closing and reopening


async def test_close_and_reopen(client: AsyncClient, asha: Headers) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    response = await client.post(f"{TICKETS}/{ticket_id}/resolve", headers=asha)
    assert response.status_code == 200
    assert response.json()["status"] == "resolved"
    assert response.json()["resolved_at"] is not None
    # Closing twice adds no second note.
    await client.post(f"{TICKETS}/{ticket_id}/resolve", headers=asha)

    url = f"{TICKETS}/{ticket_id}/messages"
    notes = [m for m in (await get(client, url, asha))["items"] if m["sender"] == "system"]
    assert len(notes) == 1

    await send(client, url, asha, "Actually it happened again")
    ticket = await get(client, f"{TICKETS}/{ticket_id}", asha)
    assert (ticket["status"], ticket["resolved_at"]) == ("open", None)


# ---- Admin inbox


async def test_admin_routes_need_an_admin_portal_token(
    client: AsyncClient, app: FastAPI, asha: Headers
) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    admin_body, _ = await register_admin(client, app)
    app_token = bearer(admin_body["tokens"]["access_token"])  # the admin's mobile-app token
    for path in (
        ADMIN_TICKETS,
        f"{ADMIN_TICKETS}/{ticket_id}",
        "/api/v1/admin/support/summary",
        "/api/v1/admin/support/admins",
    ):
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=app_token)).status_code == 401
        assert (await client.get(path, headers=asha)).status_code == 401


async def test_admins_to_assign_to(
    client: AsyncClient, app: FastAPI, asha: Headers, admin: tuple[str, Headers]
) -> None:
    admin_id, admin_headers = admin
    other, _ = await register_admin(
        client, app, email="kiran@example.com", phone="9000000008", full_name="Kiran Admin"
    )
    people = await get(client, "/api/v1/admin/support/admins", admin_headers)
    # Active admins only, by name: never customers.
    assert people == [
        {"id": other["user"]["id"], "full_name": "Kiran Admin"},
        {"id": admin_id, "full_name": "Meera Admin"},
    ]


async def test_inbox_lists_and_filters(
    client: AsyncClient, asha: Headers, ravi: Headers, admin: tuple[str, Headers]
) -> None:
    admin_id, admin_headers = admin
    first = (await start_chat(client, asha, message="Asha's problem"))["ticket"]["id"]
    second = (await start_chat(client, ravi, message="Ravi's problem"))["ticket"]["id"]

    page = await get(client, ADMIN_TICKETS, admin_headers)
    assert [item["id"] for item in page["items"]] == [second, first]  # newest activity first
    item = page["items"][1]
    assert item["customer"]["full_name"] == "Asha Verma"
    assert (item["unread_count"], item["assigned_admin"]) == (1, None)
    assert item["last_message_preview"] == "Asha's problem"

    search = await get(client, ADMIN_TICKETS, admin_headers, q="ravi")
    assert [i["id"] for i in search["items"]] == [second]

    await send(client, f"{ADMIN_TICKETS}/{first}/messages", admin_headers, "Looking into it")
    mine = await get(client, ADMIN_TICKETS, admin_headers, assigned="me")
    assert [i["id"] for i in mine["items"]] == [first]
    unassigned = await get(client, ADMIN_TICKETS, admin_headers, assigned="unassigned")
    assert [i["id"] for i in unassigned["items"]] == [second]
    waiting = await get(client, ADMIN_TICKETS, admin_headers, status="waiting_on_customer")
    assert [i["id"] for i in waiting["items"]] == [first]
    assert waiting["items"][0]["assigned_admin"]["id"] == admin_id


async def test_reply_reaches_the_customer_as_support(
    client: AsyncClient, asha: Headers, admin_headers: Headers
) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    reply = await send(
        client, f"{ADMIN_TICKETS}/{ticket_id}/messages", admin_headers, "We're checking"
    )
    assert (reply["sender"], reply["author"]["full_name"]) == ("agent", "Meera Admin")

    seen_by_customer = await get(client, f"{TICKETS}/{ticket_id}/messages", asha, after_seq=1)
    message = seen_by_customer["items"][0]
    assert (message["sender"], message["body"]) == ("support", "We're checking")
    assert "Meera" not in str(seen_by_customer)
    assert seen_by_customer["ticket_status"] == "waiting_on_customer"

    admin_view = await get(client, f"{ADMIN_TICKETS}/{ticket_id}/messages", admin_headers)
    assert [(m["sender"], m["author"]["full_name"]) for m in admin_view["items"]] == [
        ("customer", "Asha Verma"),
        ("agent", "Meera Admin"),
    ]


async def test_unread_counts_on_both_sides(
    client: AsyncClient, asha: Headers, admin_headers: Headers
) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    await send(client, f"{TICKETS}/{ticket_id}/messages", asha, "Hello?")

    detail = await get(client, f"{ADMIN_TICKETS}/{ticket_id}", admin_headers)
    assert detail["unread_count"] == 2
    response = await client.post(
        f"{ADMIN_TICKETS}/{ticket_id}/read", headers=admin_headers, json={"seq": 2}
    )
    assert response.status_code == 204
    assert (await get(client, f"{ADMIN_TICKETS}/{ticket_id}", admin_headers))["unread_count"] == 0

    await send(client, f"{ADMIN_TICKETS}/{ticket_id}/messages", admin_headers, "Hi Asha")
    assert (await get(client, "/api/v1/support/summary", asha))["unread_tickets"] == 1
    assert (await get(client, TICKETS, asha))["items"][0]["unread_count"] == 1

    # Reading past the end only counts what exists.
    await client.post(f"{TICKETS}/{ticket_id}/read", headers=asha, json={"seq": 99})
    assert (await get(client, "/api/v1/support/summary", asha))["unread_tickets"] == 0
    assert (await get(client, f"{ADMIN_TICKETS}/{ticket_id}", admin_headers))[
        "customer_read_seq"
    ] == 3


async def test_assign(
    client: AsyncClient,
    app: FastAPI,
    asha: Headers,
    ravi: Headers,
    admin: tuple[str, Headers],
) -> None:
    _, admin_headers = admin
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    other, _ = await register_admin(
        client, app, email="kiran@example.com", phone="9000000008", full_name="Kiran Admin"
    )
    url = f"{ADMIN_TICKETS}/{ticket_id}/assign"

    response = await client.post(url, headers=admin_headers, json={"admin_id": other["user"]["id"]})
    assert response.status_code == 200
    assert response.json()["assigned_admin"]["full_name"] == "Kiran Admin"

    customer_id = (await get(client, "/api/v1/users/me", ravi))["id"]
    for not_an_admin in (customer_id, str(uuid.uuid4())):
        response = await client.post(url, headers=admin_headers, json={"admin_id": not_an_admin})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "admin_not_found"

    response = await client.post(url, headers=admin_headers, json={"admin_id": None})
    assert response.json()["assigned_admin"] is None


async def test_resolve_and_reopen_from_the_portal(
    client: AsyncClient, asha: Headers, admin_headers: Headers
) -> None:
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]
    url = f"{ADMIN_TICKETS}/{ticket_id}/status"

    response = await client.post(url, headers=admin_headers, json={"status": "resolved"})
    assert response.status_code == 200
    assert response.json()["status"] == "resolved"
    customer_view = await get(client, f"{TICKETS}/{ticket_id}/messages", asha, after_seq=1)
    assert [(m["sender"], m["body"]) for m in customer_view["items"]] == [
        ("system", "Support marked this chat as resolved. Reply here if you still need help.")
    ]

    response = await client.post(url, headers=admin_headers, json={"status": "open"})
    assert (response.json()["status"], response.json()["resolved_at"]) == ("open", None)


async def test_admin_summary(
    client: AsyncClient, asha: Headers, ravi: Headers, admin_headers: Headers
) -> None:
    first = (await start_chat(client, asha))["ticket"]["id"]
    await start_chat(client, ravi)
    await send(client, f"{ADMIN_TICKETS}/{first}/messages", admin_headers, "On it")
    await send(client, f"{TICKETS}/{first}/messages", asha, "Thanks, still failing")

    summary = await get(client, "/api/v1/admin/support/summary", admin_headers)
    assert summary == {"open": 2, "unassigned": 1, "mine_unread": 1}


async def test_admin_detail_shows_the_linked_payment(
    client: AsyncClient, app: FastAPI, admin_headers: Headers
) -> None:
    body = await register_kyc_verified(
        client, app, email="ravi@example.com", phone="9123456780", full_name="Ravi Kumar"
    )
    headers = bearer(body["tokens"]["access_token"])
    gateway: FakePaymentGateway = app.state.payment_gateway
    payment = await make_payment(
        client, headers, gateway, await add_saved_card(client, headers, gateway)
    )
    ticket_id = (await start_chat(client, headers, payment_id=payment["id"]))["ticket"]["id"]

    detail = await get(client, f"{ADMIN_TICKETS}/{ticket_id}", admin_headers)
    assert detail["payment"]["id"] == payment["id"]
    assert detail["payment_id"] == payment["id"]
    assert detail["customer"]["email"] == "ravi@example.com"


async def test_admin_actions_are_recorded(
    client: AsyncClient, asha: Headers, admin: tuple[str, Headers], db_session: AsyncSession
) -> None:
    admin_id, admin_headers = admin
    ticket_id = (await start_chat(client, asha))["ticket"]["id"]

    await get(client, f"{ADMIN_TICKETS}/{ticket_id}", admin_headers)
    await get(client, ADMIN_TICKETS, admin_headers, q="asha")
    await get(client, ADMIN_TICKETS, admin_headers)  # plain listing isn't
    await get(client, f"{ADMIN_TICKETS}/{ticket_id}/messages", admin_headers)  # nor polling
    await send(client, f"{ADMIN_TICKETS}/{ticket_id}/messages", admin_headers, "Hi")
    await client.post(
        f"{ADMIN_TICKETS}/{ticket_id}/status", headers=admin_headers, json={"status": "resolved"}
    )

    logs = (
        await db_session.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at))
    ).all()
    assert [(str(log.admin_id), log.action) for log in logs] == [
        (admin_id, "view_support_ticket"),
        (admin_id, "search_support"),
        (admin_id, "reply_support_ticket"),
        (admin_id, "set_support_status"),
    ]
    assert logs[0].detail == ticket_id


async def test_unknown_ticket(client: AsyncClient, admin_headers: Headers) -> None:
    response = await client.get(f"{ADMIN_TICKETS}/{uuid.uuid4()}", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "support_ticket_not_found"
