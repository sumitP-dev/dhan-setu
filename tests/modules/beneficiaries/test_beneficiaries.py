"""Beneficiaries: look up an IFSC, check the account with the bank, save it."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import utcnow
from app.modules.beneficiaries.models import BankAccountVerification, Beneficiary
from app.modules.beneficiaries.provider.fake import FakeBankVerificationProvider
from tests.helpers import bearer, make_settings, register, register_kyc_verified

BENEFICIARIES = "/api/v1/beneficiaries"
HDFC = "HDFC0000001"
ACCOUNT = "50100012345678"
Auth = dict[str, str]


@pytest.fixture
def provider(app: FastAPI) -> FakeBankVerificationProvider:
    provider: FakeBankVerificationProvider = app.state.bank_verification_provider
    return provider


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> Auth:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


async def verify(
    client: AsyncClient,
    auth: Auth,
    *,
    name: str = "Ravi Kumar",
    account_number: str = ACCOUNT,
    ifsc: str = HDFC,
) -> Response:
    return await client.post(
        f"{BENEFICIARIES}/verifications",
        headers=auth,
        json={"name": name, "account_number": account_number, "ifsc": ifsc},
    )


async def verified(client: AsyncClient, auth: Auth, **kwargs: str) -> dict[str, Any]:
    response = await verify(client, auth, **kwargs)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    assert body["status"] == "verified", body
    return body


async def save(
    client: AsyncClient, auth: Auth, verification_id: str, nickname: str | None = None
) -> Response:
    body: dict[str, Any] = {"verification_id": verification_id}
    if nickname is not None:
        body["nickname"] = nickname
    return await client.post(BENEFICIARIES, headers=auth, json=body)


async def added(client: AsyncClient, auth: Auth, **kwargs: str) -> dict[str, Any]:
    check = await verified(client, auth, **kwargs)
    response = await save(client, auth, check["id"])
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- IFSC


async def test_ifsc_lookup_shows_bank_and_branch(client: AsyncClient, auth: Auth) -> None:
    response = await client.get(f"{BENEFICIARIES}/ifsc/hdfc0000001", headers=auth)

    assert response.status_code == 200
    body = response.json()
    assert body["ifsc"] == HDFC
    assert body["bank_name"] == "HDFC Bank"
    assert body["branch"] == "Sandoz House"
    assert body["imps"] is True


@pytest.mark.parametrize("ifsc", ["HDFC0999999", "NOTANIFSC", "HDFC1000001"])
async def test_unknown_or_malformed_ifsc_is_404(client: AsyncClient, auth: Auth, ifsc: str) -> None:
    response = await client.get(f"{BENEFICIARIES}/ifsc/{ifsc}", headers=auth)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ifsc_not_found"


@pytest.mark.parametrize("settings", [make_settings(ifsc_lookups_per_hour=2)])
async def test_ifsc_lookups_are_capped(client: AsyncClient, auth: Auth) -> None:

    for _ in range(2):
        assert (await client.get(f"{BENEFICIARIES}/ifsc/{HDFC}", headers=auth)).status_code == 200
    response = await client.get(f"{BENEFICIARIES}/ifsc/{HDFC}", headers=auth)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "ifsc_lookup_rate_limited"
    assert "Retry-After" in response.headers


# ---- Checking an account


async def test_a_matching_account_passes(
    client: AsyncClient, auth: Auth, provider: FakeBankVerificationProvider
) -> None:
    body = await verified(client, auth, ifsc="hdfc0000001")

    assert body["name"] == "Ravi Kumar"
    assert body["registered_name"] == "RAVI KUMAR"
    assert body["name_match"] == "exact"
    assert body["ifsc"] == HDFC
    assert body["bank_name"] == "HDFC Bank"
    assert body["account_last4"] == "5678"
    assert body["failure_code"] is None
    assert ACCOUNT not in str(body)
    assert provider.checks[-1].account_number == ACCOUNT
    assert provider.checks[-1].reference == uuid.UUID(body["id"]).hex


async def test_initials_at_the_bank_are_a_partial_match(client: AsyncClient, auth: Auth) -> None:
    body = await verified(client, auth, account_number="123456784444")

    assert body["registered_name"] == "R KUMAR"
    assert body["name_match"] == "partial"


@pytest.mark.parametrize(
    ("account_number", "code"),
    [
        ("123456780000", "bank_account_not_found"),
        ("123456781111", "bank_account_invalid"),
        ("123456783333", "name_mismatch"),
    ],
)
async def test_failed_checks_are_recorded_and_explained(
    client: AsyncClient, auth: Auth, account_number: str, code: str
) -> None:
    response = await verify(client, auth, account_number=account_number)

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "failed"
    assert body["failure_code"] == code
    assert body["failure_message"]
    # Never reveal whose account it is when the names don't match.
    assert body["registered_name"] is None
    assert "RAHUL" not in response.text


async def test_bank_not_answering_is_503_and_not_recorded(
    client: AsyncClient, auth: Auth, db_session: AsyncSession
) -> None:
    response = await verify(client, auth, account_number="123456782222")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "bank_verification_unavailable"
    assert (await db_session.scalars(select(BankAccountVerification))).all() == []


async def test_unknown_ifsc_is_refused_before_the_bank_is_asked(
    client: AsyncClient, auth: Auth, provider: FakeBankVerificationProvider
) -> None:
    response = await verify(client, auth, ifsc="HDFC0999999")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ifsc_not_found"
    assert provider.checks == []


async def test_branch_without_transfers_is_refused(client: AsyncClient, auth: Auth) -> None:
    response = await verify(client, auth, ifsc="TEST0000000")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "ifsc_no_transfers"


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Ravi Kumar", "account_number": "12345678", "ifsc": HDFC},  # too short
        {"name": "Ravi Kumar", "account_number": "1234567890123456789", "ifsc": HDFC},
        {"name": "Ravi Kumar", "account_number": "12345 67890", "ifsc": HDFC},
        {"name": "Ravi Kumar", "account_number": ACCOUNT, "ifsc": "HDFC000001"},
        {"name": "R", "account_number": ACCOUNT, "ifsc": HDFC},
        {"name": "Ravi <b>", "account_number": ACCOUNT, "ifsc": HDFC},
        {"name": "Ravi Kumar", "account_number": ACCOUNT, "ifsc": HDFC, "extra": 1},
    ],
)
async def test_bad_input_is_422(client: AsyncClient, auth: Auth, body: dict[str, Any]) -> None:
    response = await client.post(f"{BENEFICIARIES}/verifications", headers=auth, json=body)
    assert response.status_code == 422


async def test_account_number_is_encrypted_at_rest(
    client: AsyncClient, auth: Auth, db_session: AsyncSession
) -> None:
    await added(client, auth)

    verification = (await db_session.scalars(select(BankAccountVerification))).one()
    beneficiary = (await db_session.scalars(select(Beneficiary))).one()
    for row in (verification, beneficiary):
        assert ACCOUNT not in row.account_number_encrypted
        assert row.account_number_encrypted.startswith("v1:")
        assert ACCOUNT not in row.account_hash


@pytest.mark.parametrize("settings", [make_settings(bank_verifications_per_day=2)])
async def test_checks_are_capped_per_day_including_failures(
    client: AsyncClient, auth: Auth
) -> None:

    await verify(client, auth, account_number="123456780000")  # failed, still counts
    await verify(client, auth)
    response = await verify(client, auth, account_number="999988887777")

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "bank_verification_rate_limited"


async def test_only_kyc_verified_users(client: AsyncClient) -> None:
    body = await register(client)
    auth = bearer(body["tokens"]["access_token"])

    response = await verify(client, auth)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "kyc_required"
    assert (await client.get(BENEFICIARIES, headers=auth)).status_code == 403


async def test_needs_a_token(client: AsyncClient) -> None:
    assert (await client.get(BENEFICIARIES)).status_code == 401


# ---- Saving


async def test_save_a_passed_check(client: AsyncClient, auth: Auth) -> None:
    check = await verified(client, auth)

    response = await save(client, auth, check["id"], nickname="  Landlord  ")

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Ravi Kumar"
    assert body["nickname"] == "Landlord"
    assert body["registered_name"] == "RAVI KUMAR"
    assert body["bank_name"] == "HDFC Bank"
    assert body["branch"] == "Sandoz House"
    assert body["account_last4"] == "5678"
    assert ACCOUNT not in response.text

    listed = await client.get(BENEFICIARIES, headers=auth)
    assert [b["id"] for b in listed.json()] == [body["id"]]
    one = await client.get(f"{BENEFICIARIES}/{body['id']}", headers=auth)
    assert one.json() == body


async def test_a_failed_check_cant_be_saved(client: AsyncClient, auth: Auth) -> None:
    check = (await verify(client, auth, account_number="123456783333")).json()

    response = await save(client, auth, check["id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "bank_verification_failed"


async def test_saving_again_returns_the_saved_one(client: AsyncClient, auth: Auth) -> None:
    check = await verified(client, auth)
    first = await save(client, auth, check["id"])

    retry = await save(client, auth, check["id"])

    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]


async def test_same_account_through_another_check_isnt_saved_twice(
    client: AsyncClient, auth: Auth
) -> None:
    first = await added(client, auth)
    # Same bank and account, another HDFC branch's IFSC would also count; same IFSC here.
    second_check = await verified(client, auth, name="Ravi  Kumar")

    response = await save(client, auth, second_check["id"])

    assert response.status_code == 200
    assert response.json()["id"] == first["id"]
    assert len((await client.get(BENEFICIARIES, headers=auth)).json()) == 1


async def test_an_expired_check_cant_be_saved(
    client: AsyncClient, auth: Auth, db_session: AsyncSession
) -> None:
    check = await verified(client, auth)
    await db_session.execute(
        update(BankAccountVerification).values(expires_at=utcnow() - timedelta(seconds=1))
    )
    await db_session.commit()

    response = await save(client, auth, check["id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "bank_verification_expired"


async def test_a_used_check_cant_bring_back_a_removed_beneficiary(
    client: AsyncClient, auth: Auth
) -> None:
    check = await verified(client, auth)
    saved = (await save(client, auth, check["id"])).json()
    await client.delete(f"{BENEFICIARIES}/{saved['id']}", headers=auth)

    response = await save(client, auth, check["id"])

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "bank_verification_used"


@pytest.mark.parametrize("settings", [make_settings(max_beneficiaries_per_user=1)])
async def test_beneficiaries_are_capped(client: AsyncClient, auth: Auth) -> None:
    await added(client, auth)

    response = await verify(client, auth, account_number="999988887777")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "too_many_beneficiaries"


async def test_remove_a_beneficiary(client: AsyncClient, auth: Auth) -> None:
    saved = await added(client, auth)

    response = await client.delete(f"{BENEFICIARIES}/{saved['id']}", headers=auth)

    assert response.status_code == 204
    assert (await client.get(BENEFICIARIES, headers=auth)).json() == []
    gone = await client.get(f"{BENEFICIARIES}/{saved['id']}", headers=auth)
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "beneficiary_not_found"
    # The account can be added again with a new check.
    again = await added(client, auth)
    assert again["id"] != saved["id"]


async def test_other_users_cant_see_or_use_them(
    app: FastAPI, client: AsyncClient, auth: Auth
) -> None:
    check = await verified(client, auth)
    saved = (await save(client, auth, check["id"])).json()
    other = await register_kyc_verified(
        client, app, email="meera@example.com", phone="9876500000", full_name="Meera Rao"
    )
    other_auth = bearer(other["tokens"]["access_token"])

    assert (await client.get(BENEFICIARIES, headers=other_auth)).json() == []
    assert (
        await client.get(f"{BENEFICIARIES}/{saved['id']}", headers=other_auth)
    ).status_code == 404
    assert (
        await client.get(f"{BENEFICIARIES}/verifications/{check['id']}", headers=other_auth)
    ).status_code == 404
    assert (await save(client, other_auth, check["id"])).status_code == 404
    assert (
        await client.delete(f"{BENEFICIARIES}/{saved['id']}", headers=other_auth)
    ).status_code == 404


async def test_service_decrypts_the_account_for_payouts(
    app: FastAPI, client: AsyncClient, auth: Auth
) -> None:
    from app.modules.beneficiaries.repository import BeneficiaryRepository  # noqa: PLC0415
    from app.modules.beneficiaries.service import BeneficiaryService  # noqa: PLC0415

    saved = await added(client, auth)
    async with app.state.session_factory() as session:
        row = await session.get(Beneficiary, uuid.UUID(saved["id"]))
        service = BeneficiaryService(
            repository=BeneficiaryRepository(session),
            provider=app.state.bank_verification_provider,
            ifsc=None,  # type: ignore[arg-type]
            cipher=app.state.field_cipher,
            redis=app.state.redis,
            settings=app.state.settings,
        )
        assert service.account_number(row) == ACCOUNT
