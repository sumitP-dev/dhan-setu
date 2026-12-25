"""Admin views of beneficiaries and bank transfers, and checking a stuck transfer again."""

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.admin.models import AdminAuditLog
from app.modules.beneficiaries.payout.fake import FakePayoutProvider
from app.modules.payments.gateway.fake import FakePaymentGateway
from tests.helpers import bearer, register_admin, register_kyc_verified
from tests.modules.admin.test_admin_bill_payments import admin_get, ids
from tests.modules.beneficiaries.test_beneficiaries import ACCOUNT, added, save, verified
from tests.modules.beneficiaries.test_transfers import (
    PAYER,
    send_by_upi,
    started,
    upi,
    verify,
)
from tests.modules.payments.test_payments import events

BENEFICIARIES = "/api/v1/admin/beneficiaries"
TRANSFERS = "/api/v1/admin/transfers"
PAYMENTS = "/api/v1/admin/payments"
Headers = dict[str, str]


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
def payouts(app: FastAPI) -> FakePayoutProvider:
    provider: FakePayoutProvider = app.state.payout_provider
    return provider


@pytest.fixture
async def admin(client: AsyncClient, app: FastAPI) -> tuple[str, Headers]:
    body, headers = await register_admin(client, app)
    return body["user"]["id"], headers


@pytest.fixture
def admin_headers(admin: tuple[str, Headers]) -> Headers:
    return admin[1]


@pytest.fixture
async def asha(client: AsyncClient, app: FastAPI) -> dict[str, Any]:
    body = await register_kyc_verified(client, app)
    return {"id": body["user"]["id"], "auth": bearer(body["tokens"]["access_token"])}


@pytest.fixture
async def ravi(client: AsyncClient, asha: dict[str, Any]) -> dict[str, Any]:
    return await added(client, asha["auth"])


async def recheck(client: AsyncClient, headers: Headers, transfer_id: str) -> Any:
    return await client.post(f"{TRANSFERS}/{transfer_id}/recheck", headers=headers)


async def pending_at_the_bank(
    client: AsyncClient, asha: dict[str, Any], gateway: FakePaymentGateway
) -> dict[str, Any]:
    """Paid by UPI; the bank hasn't confirmed it, and nobody asked again: processing."""
    slow = await added(client, asha["auth"], account_number="123456786666")
    paid = await send_by_upi(client, asha["auth"], gateway, slow)
    assert paid["status"] == "processing"
    return paid


# ---- Access


async def test_needs_an_admin_portal_token(
    client: AsyncClient, app: FastAPI, asha: dict[str, Any]
) -> None:
    admin_body, _ = await register_admin(client, app)
    app_token = bearer(admin_body["tokens"]["access_token"])  # the admin's mobile-app token
    some_id = uuid.uuid4()
    for method, path in (
        ("GET", BENEFICIARIES),
        ("GET", TRANSFERS),
        ("GET", f"{TRANSFERS}/{some_id}"),
        ("POST", f"{TRANSFERS}/{some_id}/recheck"),
    ):
        assert (await client.request(method, path)).status_code == 401
        assert (await client.request(method, path, headers=app_token)).status_code == 401
        assert (await client.request(method, path, headers=asha["auth"])).status_code == 401


# ---- Beneficiaries


async def test_beneficiaries_with_their_owner_and_transfers(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    ravi: dict[str, Any],
) -> None:
    await send_by_upi(client, asha["auth"], gateway, ravi)
    await started(client, asha["auth"], upi(ravi))  # never paid: still counted
    check = await verified(client, asha["auth"], name="Meera Rao", account_number="998877665544")
    meera = (await save(client, asha["auth"], check["id"], nickname="Landlord")).json()
    removed = await client.delete(f"/api/v1/beneficiaries/{meera['id']}", headers=asha["auth"])
    assert removed.status_code == 204

    page = await admin_get(client, BENEFICIARIES, admin_headers)

    assert page["total"] == 2
    assert ids(page) == [meera["id"], ravi["id"]]
    gone, item = page["items"]
    assert gone["status"] == "removed"
    assert gone["removed_at"] is not None
    assert gone["nickname"] == "Landlord"
    assert gone["transfers"] == 0
    assert item | {"created_at": None} == {
        "id": ravi["id"],
        "name": "Ravi Kumar",
        "nickname": None,
        "registered_name": "RAVI KUMAR",
        "name_match": "exact",
        "ifsc": "HDFC0000001",
        "bank_name": "HDFC Bank",
        "branch": "Sandoz House",
        "account_last4": "5678",
        "status": "active",
        "created_at": None,
        "removed_at": None,
        "transfers": 2,
        "owner": {
            "id": asha["id"],
            "full_name": item["owner"]["full_name"],
            "phone": item["owner"]["phone"],
            "kyc_status": "verified",
        },
    }
    # Never the account number, in any form.
    response = await client.get(BENEFICIARIES, headers=admin_headers)
    assert ACCOUNT not in response.text
    assert "998877665544" not in response.text


async def test_beneficiary_filters_and_search(
    client: AsyncClient,
    app: FastAPI,
    admin_headers: Headers,
    asha: dict[str, Any],
    ravi: dict[str, Any],
) -> None:
    other = await register_kyc_verified(
        client, app, email="vikram@example.com", phone="+919812300000"
    )
    other_auth = bearer(other["tokens"]["access_token"])
    sbi = await added(
        client, other_auth, name="Vikram Singh", ifsc="SBIN0000691", account_number="11122233349"
    )

    async def found(**params: Any) -> list[str]:
        return ids(await admin_get(client, BENEFICIARIES, admin_headers, **params))

    assert await found(user_id=asha["id"]) == [ravi["id"]]
    assert await found(status="removed") == []
    assert await found(status="active") == [sbi["id"], ravi["id"]]
    assert await found(q="sbin0000691") == [sbi["id"]]
    assert await found(q="3349") == [sbi["id"]]
    assert await found(q="ravi") == [ravi["id"]]
    assert await found(q="RAVI KUMAR") == [ravi["id"]]
    assert await found(q="state bank") == [sbi["id"]]
    assert await found(q="vikram@example") == [sbi["id"]]
    assert await found(q=ravi["id"]) == [ravi["id"]]
    assert await found(q="nobody") == []


@pytest.mark.parametrize("query", ["status=nope", "q=a", "limit=101", "user_id=nope"])
async def test_bad_beneficiary_queries(
    client: AsyncClient, admin_headers: Headers, query: str
) -> None:
    response = await client.get(f"{BENEFICIARIES}?{query}", headers=admin_headers)
    assert response.status_code == 422


# ---- Transfers


async def test_transfers_with_their_payment_and_owner(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    ravi: dict[str, Any],
) -> None:
    paid = await send_by_upi(client, asha["auth"], gateway, ravi)
    never_paid = await started(client, asha["auth"], upi(ravi, 700_00, note="Books"))

    page = await admin_get(client, TRANSFERS, admin_headers)

    assert page["total"] == 2
    assert ids(page) == [never_paid["transfer"]["id"], paid["id"]]
    waiting, item = page["items"]
    assert waiting["status"] == "awaiting_payment"
    assert waiting["note"] == "Books"
    assert waiting["needs_attention"] is False
    assert waiting["payment"]["status"] == "created"
    assert item["status"] == "success"
    assert item["beneficiary_id"] == ravi["id"]
    assert item["beneficiary_name"] == "Ravi Kumar"
    assert item["bank_name"] == "HDFC Bank"
    assert item["ifsc"] == "HDFC0000001"
    assert item["account_last4"] == "5678"
    assert item["amount_paise"] == 5_000_00
    assert item["utr"] == paid["utr"]
    assert item["failure_code"] is None
    assert item["needs_attention"] is False
    assert item["completed_at"] is not None
    assert item["owner"]["id"] == asha["id"]
    payment = item["payment"]
    assert payment["id"] == paid["payment"]["id"]
    assert payment["status"] == "success"
    assert payment["method"] == "upi"
    assert payment["payer_vpa"] == PAYER
    assert payment["gateway_payment_id"].startswith("pay_")
    assert payment["refund_status"] is None


async def test_transfer_filters_and_search(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    ravi: dict[str, Any],
) -> None:
    paid = await send_by_upi(client, asha["auth"], gateway, ravi)
    refusing = await added(client, asha["auth"], name="Ravi Sharma", account_number="123456785555")
    refused = await send_by_upi(client, asha["auth"], gateway, refusing)
    stuck = await pending_at_the_bank(client, asha, gateway)

    async def found(**params: Any) -> list[str]:
        return ids(await admin_get(client, TRANSFERS, admin_headers, **params))

    assert await found(status="failed") == [refused["id"]]
    assert await found(status="processing") == [stuck["id"]]
    assert await found(beneficiary_id=ravi["id"]) == [paid["id"]]
    assert await found(user_id=asha["id"]) == [stuck["id"], refused["id"], paid["id"]]
    assert await found(user_id=str(uuid.uuid4())) == []
    # The refused one was refunded straight away, so only the one at the bank needs a look.
    assert await found(needs_attention="true") == [stuck["id"]]
    assert await found(q=paid["utr"]) == [paid["id"]]
    assert await found(q=paid["id"]) == [paid["id"]]
    assert await found(q=paid["payment"]["id"]) == [paid["id"]]
    assert await found(q=refusing["id"]) == [refused["id"]]
    assert await found(q="sharma") == [refused["id"]]
    assert await found(q="5555") == [refused["id"]]
    assert await found(q="HDFC0000001") == [stuck["id"], refused["id"], paid["id"]]


async def test_searches_and_views_are_recorded(
    client: AsyncClient,
    admin: tuple[str, Headers],
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    ravi: dict[str, Any],
    db_session: AsyncSession,
) -> None:
    admin_id, admin_headers = admin
    paid = await send_by_upi(client, asha["auth"], gateway, ravi)
    await admin_get(client, BENEFICIARIES, admin_headers, q="5678")
    await admin_get(client, BENEFICIARIES, admin_headers, status="active")  # not a search
    await admin_get(client, TRANSFERS, admin_headers, q="ravi")
    await admin_get(client, f"{TRANSFERS}/{paid['id']}", admin_headers)

    logs = (await db_session.scalars(select(AdminAuditLog))).all()
    assert [
        (str(log.admin_id), log.action, str(log.target_user_id), log.detail) for log in logs
    ] == [
        (admin_id, "search_beneficiaries", "None", "5678"),
        (admin_id, "search_transfers", "None", "ravi"),
        (admin_id, "view_transfer", asha["id"], paid["id"]),
    ]


@pytest.mark.parametrize(
    "query", ["status=nope", "q=a", "limit=101", "user_id=nope", "beneficiary_id=nope"]
)
async def test_bad_transfer_queries(
    client: AsyncClient, admin_headers: Headers, query: str
) -> None:
    assert (await client.get(f"{TRANSFERS}?{query}", headers=admin_headers)).status_code == 422


# ---- One transfer


async def test_detail_with_the_beneficiary_as_it_is_now(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    ravi: dict[str, Any],
) -> None:
    paid = await send_by_upi(client, asha["auth"], gateway, ravi)
    await client.delete(f"/api/v1/beneficiaries/{ravi['id']}", headers=asha["auth"])

    detail = await admin_get(client, f"{TRANSFERS}/{paid['id']}", admin_headers)

    assert detail["status"] == "success"
    assert detail["beneficiary_name"] == "Ravi Kumar"  # as it was when sent
    assert detail["beneficiary"]["id"] == ravi["id"]
    assert detail["beneficiary"]["status"] == "removed"
    assert detail["beneficiary"]["registered_name"] == "RAVI KUMAR"
    assert detail["sent_at"] is not None
    assert detail["updated_at"] is not None
    assert detail["can_recheck"] is False

    # Its payment says what it paid for.
    payment = await admin_get(client, f"{PAYMENTS}/{paid['payment']['id']}", admin_headers)
    assert payment["transfer_id"] == paid["id"]
    assert payment["bill_payment_id"] is None
    listed = await admin_get(client, PAYMENTS, admin_headers)
    assert listed["items"][0]["transfer_id"] == paid["id"]


async def test_a_refused_transfer_says_why(
    client: AsyncClient, admin_headers: Headers, asha: dict[str, Any], gateway: FakePaymentGateway
) -> None:
    refusing = await added(client, asha["auth"], account_number="123456785555")
    refused = await send_by_upi(client, asha["auth"], gateway, refusing)

    detail = await admin_get(client, f"{TRANSFERS}/{refused['id']}", admin_headers)

    assert detail["status"] == "failed"
    assert detail["failure_code"] == "bank_rejected"
    assert "refunded" in detail["failure_message"]
    assert detail["payment"]["status"] == "refunded"
    assert detail["payment"]["gateway_refund_id"] is not None
    assert detail["needs_attention"] is False
    assert detail["can_recheck"] is False


async def test_unknown_transfer(client: AsyncClient, admin_headers: Headers) -> None:
    some_id = uuid.uuid4()
    for method, path in (
        ("GET", f"{TRANSFERS}/{some_id}"),
        ("POST", f"{TRANSFERS}/{some_id}/recheck"),
    ):
        response = await client.request(method, path, headers=admin_headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "transfer_not_found"


# ---- Checking again


async def test_check_a_transfer_waiting_for_the_bank(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    stuck = await pending_at_the_bank(client, asha, gateway)
    before = await admin_get(client, f"{TRANSFERS}/{stuck['id']}", admin_headers)
    assert before["needs_attention"] is True
    assert before["can_recheck"] is True

    response = await recheck(client, admin_headers, stuck["id"])

    assert response.status_code == 200, response.text
    done = response.json()
    assert done["status"] == "success"
    assert len(done["utr"]) == 12
    assert done["needs_attention"] is False
    assert done["can_recheck"] is False
    actions = (await db_session.scalars(select(AdminAuditLog.action))).all()
    assert actions == ["view_transfer", "recheck_transfer"]

    # Final now: checking again changes nothing.
    response = await recheck(client, admin_headers, stuck["id"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "transfer_settled"


async def test_check_a_transfer_paid_in_checkout_but_never_confirmed(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    ravi: dict[str, Any],
) -> None:
    created = await started(client, asha["auth"], upi(ravi))
    # The user paid, then the app closed before telling us, and no webhook came.
    gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)

    response = await recheck(client, admin_headers, created["transfer"]["id"])

    assert response.status_code == 200, response.text
    done = response.json()
    assert done["status"] == "success"
    assert done["payment"]["status"] == "success"
    assert len(payouts.payouts) == 1


async def test_check_a_refused_transfer_whose_refund_did_not_go_through(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    db_session: AsyncSession,
) -> None:
    refusing = await added(client, asha["auth"], account_number="123456785555")
    created = await started(client, asha["auth"], upi(refusing))
    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    payouts.available = False  # the payout can't be sent yet
    paid = await verify(client, asha["auth"], created, result)
    assert paid["status"] == "processing"
    payouts.available = True

    # The bank refuses, but the gateway is down when the money should go back.
    gateway.unavailable = True
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    refused = response.json()
    assert refused["status"] == "failed"
    assert refused["failure_code"] == "bank_rejected"
    assert refused["payment"]["status"] == "success"
    assert refused["payment"]["refund_status"] == "pending"
    assert refused["needs_attention"] is True
    assert refused["can_recheck"] is True

    gateway.unavailable = False
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["payment"]["status"] == "refunded"
    assert done["payment"]["refund_status"] == "processed"
    assert done["needs_attention"] is False
    assert done["can_recheck"] is False
    assert len(gateway.refunds) == 1
    assert (await events(db_session, paid["payment"]["id"]))[-1] == (
        "success",
        "refunded",
        "bank_rejected",
    )
    assert len(payouts.payouts) == 1  # the bank account was never paid twice
