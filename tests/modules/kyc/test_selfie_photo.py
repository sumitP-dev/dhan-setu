"""The selfie from the app's own camera: one JPEG, passed to the provider, never kept."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.kyc.models import KycSelfieSession
from app.modules.kyc.provider.fake import FakeKycProvider
from app.modules.kyc.router import MAX_SELFIE_PHOTO_BYTES
from tests.helpers import bearer, register
from tests.modules.kyc.test_digilocker import complete, kyc
from tests.modules.kyc.test_selfie import (
    SELFIE,
    Headers,
    error_code,
    poll_selfie,
    provider_selfie_id,
    start_selfie,
)


@pytest.fixture
def provider(app: FastAPI) -> FakeKycProvider:
    provider: FakeKycProvider = app.state.kyc_provider
    return provider


@pytest.fixture
async def headers(client: AsyncClient) -> Headers:
    body = await register(client)
    return bearer(body["tokens"]["access_token"])


@pytest.fixture
async def ready(client: AsyncClient, headers: Headers, provider: FakeKycProvider) -> None:
    """DigiLocker done with a matching PAN: the next step is the selfie."""
    await complete(client, headers, provider)


# Enough to look like a small JPEG: the start-of-image marker, then filler.
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20_000


async def send_photo(
    client: AsyncClient,
    headers: Headers,
    selfie_id: str,
    photo: bytes = JPEG,
    content_type: str = "image/jpeg",
) -> Response:
    return await client.post(
        f"{SELFIE}/{selfie_id}/photo",
        headers=headers,
        files={"photo": ("selfie.jpg", photo, content_type)},
    )


@pytest.mark.usefixtures("ready")
async def test_a_camera_selfie_passes_and_kyc_moves_on(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider, db_session: AsyncSession
) -> None:
    selfie = await start_selfie(client, headers)

    response = await send_photo(client, headers, selfie["id"])

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["id"] == selfie["id"]
    assert result["status"] == "completed"
    assert result["failure_reason"] is None
    assert "sdk_token" not in result
    body = await kyc(client, headers)
    assert (body["status"], body["next_step"]) == ("in_progress", "submit")
    assert body["details"]["selfie_verified"] is True
    # The provider saw the selfie; the session row holds no photo, only the result.
    row = await db_session.scalar(select(KycSelfieSession))
    assert row is not None
    assert (row.is_live, row.match_score) == (True, 92.5)
    columns = {column.name for column in KycSelfieSession.__table__.columns}
    assert not {name for name in columns if "photo" in name or "image" in name}
    assert provider.selfies[await provider_selfie_id(db_session, selfie["id"])]


@pytest.mark.usefixtures("ready")
async def test_not_a_photo_of_a_face_fails_and_can_be_tried_again(
    client: AsyncClient, headers: Headers
) -> None:
    selfie = await start_selfie(client, headers)

    # The right size, but not a JPEG inside: the provider finds no face.
    response = await send_photo(client, headers, selfie["id"], photo=b"\x89PNG" + b"\x00" * 9000)

    assert response.status_code == 200, response.text
    failed = response.json()
    assert (failed["status"], failed["failure_reason"]) == ("failed", "face_not_detected")
    assert failed["failure_message"]
    # A new session for the next try.
    again = await start_selfie(client, headers)
    assert again["id"] != selfie["id"]
    assert (await send_photo(client, headers, again["id"])).json()["status"] == "completed"


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize(
    ("photo", "content_type"),
    [
        (JPEG, "image/png"),
        (b"\xff\xd8\xff" + b"\x00" * 100, "image/jpeg"),  # too small to be a selfie
        (b"\xff\xd8\xff" + b"\x00" * MAX_SELFIE_PHOTO_BYTES, "image/jpeg"),  # too big
    ],
)
async def test_photos_that_cant_be_a_selfie_are_refused(
    client: AsyncClient, headers: Headers, photo: bytes, content_type: str
) -> None:
    selfie = await start_selfie(client, headers)

    response = await send_photo(client, headers, selfie["id"], photo, content_type)

    assert response.status_code == 422
    assert error_code(response) == "selfie_photo_invalid"
    # Nothing changed: the session is still open for a proper photo.
    assert (await poll_selfie(client, headers, selfie["id"]))["status"] == "pending"


@pytest.mark.usefixtures("ready")
async def test_needs_a_photo(client: AsyncClient, headers: Headers) -> None:
    selfie = await start_selfie(client, headers)
    response = await client.post(f"{SELFIE}/{selfie['id']}/photo", headers=headers)
    assert response.status_code == 422


@pytest.mark.usefixtures("ready")
async def test_a_finished_session_takes_no_more_photos(
    client: AsyncClient, headers: Headers
) -> None:
    selfie = await start_selfie(client, headers)
    assert (await send_photo(client, headers, selfie["id"])).status_code == 200

    response = await send_photo(client, headers, selfie["id"])

    assert response.status_code == 409
    assert error_code(response) == "selfie_session_closed"


@pytest.mark.usefixtures("ready")
async def test_an_expired_session_takes_no_photo(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider, db_session: AsyncSession
) -> None:
    selfie = await start_selfie(client, headers)
    entry = provider.selfies[await provider_selfie_id(db_session, selfie["id"])]
    entry.session = replace(entry.session, expires_at=datetime.now(UTC) - timedelta(seconds=1))

    response = await send_photo(client, headers, selfie["id"])

    # The provider's session timed out: this one ends, and Start again makes a new one.
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["status"], result["failure_reason"]) == ("expired", "session_expired")
    assert (await send_photo(client, headers, selfie["id"])).status_code == 409


@pytest.mark.usefixtures("ready")
async def test_provider_down_keeps_the_session_open(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider
) -> None:
    selfie = await start_selfie(client, headers)
    provider.unavailable = True

    response = await send_photo(client, headers, selfie["id"])

    assert response.status_code == 503
    provider.unavailable = False
    assert (await send_photo(client, headers, selfie["id"])).json()["status"] == "completed"


@pytest.mark.usefixtures("ready")
async def test_only_your_own_session(client: AsyncClient, headers: Headers) -> None:
    selfie = await start_selfie(client, headers)
    other = await register(client, email="other@example.com", phone="+919800000001")

    response = await send_photo(client, bearer(other["tokens"]["access_token"]), selfie["id"])

    assert response.status_code == 404
    assert error_code(response) == "kyc_session_not_found"
    assert (await poll_selfie(client, headers, selfie["id"]))["status"] == "pending"


async def test_needs_sign_in(client: AsyncClient) -> None:
    some_id = "00000000-0000-0000-0000-000000000000"
    response = await client.post(
        f"{SELFIE}/{some_id}/photo", files={"photo": ("s.jpg", JPEG, "image/jpeg")}
    )
    assert response.status_code == 401


# ---- The provider forgets (the fake on a restarted server, or a provider purging sessions)


def restart(provider: FakeKycProvider) -> None:
    """What a server restart does to the in-memory fake."""
    provider.digilocker.clear()
    provider.selfies.clear()


@pytest.mark.usefixtures("ready")
async def test_after_a_restart_the_selfie_still_starts_and_passes(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider
) -> None:
    restart(provider)

    selfie = await start_selfie(client, headers)
    response = await send_photo(client, headers, selfie["id"])

    assert response.json()["status"] == "completed"
    assert (await kyc(client, headers))["next_step"] == "submit"


@pytest.mark.usefixtures("ready")
async def test_a_forgotten_open_session_is_replaced_on_start(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider
) -> None:
    old = await start_selfie(client, headers)
    restart(provider)

    new = await start_selfie(client, headers)

    assert new["id"] != old["id"]
    assert new["sdk_token"] != old["sdk_token"]
    stale = await poll_selfie(client, headers, old["id"])
    assert (stale["status"], stale["failure_reason"]) == ("expired", "session_expired")
    assert (await send_photo(client, headers, new["id"])).json()["status"] == "completed"


@pytest.mark.usefixtures("ready")
async def test_a_photo_for_a_forgotten_session_ends_it_so_start_again_works(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider
) -> None:
    selfie = await start_selfie(client, headers)
    restart(provider)

    response = await send_photo(client, headers, selfie["id"])

    assert response.status_code == 200, response.text
    ended = response.json()
    assert (ended["status"], ended["failure_reason"]) == ("expired", "session_expired")
    assert ended["failure_message"]
    again = await start_selfie(client, headers)
    assert again["id"] != selfie["id"]
    assert (await send_photo(client, headers, again["id"])).json()["status"] == "completed"


@pytest.mark.usefixtures("ready")
async def test_polling_a_forgotten_session_ends_it(
    client: AsyncClient, headers: Headers, provider: FakeKycProvider
) -> None:
    selfie = await start_selfie(client, headers)
    provider.selfies.clear()

    result = await poll_selfie(client, headers, selfie["id"])

    assert (result["status"], result["failure_reason"]) == ("expired", "session_expired")
