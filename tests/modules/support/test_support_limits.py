from typing import Any

import pytest
from httpx import AsyncClient

from app.core.config import Settings
from tests.helpers import bearer, make_settings, register

TICKETS = "/api/v1/support/tickets"


@pytest.fixture
def settings() -> Settings:
    return make_settings(support_max_open_tickets=2, support_messages_per_minute=3)


@pytest.fixture
async def asha(client: AsyncClient) -> dict[str, str]:
    body = await register(client)
    return bearer(body["tokens"]["access_token"])


async def start(client: AsyncClient, headers: dict[str, str]) -> Any:
    return await client.post(TICKETS, headers=headers, json={"category": "other", "message": "hi"})


async def test_open_chats_are_limited(client: AsyncClient, asha: dict[str, str]) -> None:
    first = (await start(client, asha)).json()["ticket"]["id"]
    assert (await start(client, asha)).status_code == 201

    response = await start(client, asha)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "too_many_open_tickets"

    # Closing one makes room.
    await client.post(f"{TICKETS}/{first}/resolve", headers=asha)
    assert (await start(client, asha)).status_code == 201


async def test_messages_per_minute_are_limited(client: AsyncClient, asha: dict[str, str]) -> None:
    ticket_id = (await start(client, asha)).json()["ticket"]["id"]
    url = f"{TICKETS}/{ticket_id}/messages"
    for text in ("two", "three"):
        assert (await client.post(url, headers=asha, json={"body": text})).status_code == 201

    response = await client.post(url, headers=asha, json={"body": "four"})
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "too_many_messages"
    assert response.headers["Retry-After"] == "60"


async def test_a_retry_isnt_counted_twice(client: AsyncClient, asha: dict[str, str]) -> None:
    ticket_id = (await start(client, asha)).json()["ticket"]["id"]
    url = f"{TICKETS}/{ticket_id}/messages"
    body = {"body": "two", "client_message_id": "message-0002"}
    assert (await client.post(url, headers=asha, json=body)).status_code == 201
    assert (await client.post(url, headers=asha, json={"body": "three"})).status_code == 201
    # The limit is reached, but resending an already-stored message still answers.
    assert (await client.post(url, headers=asha, json=body)).status_code == 201
