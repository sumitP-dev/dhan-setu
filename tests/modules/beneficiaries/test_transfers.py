"""Paying a beneficiary: the user pays by card or UPI, then the bank account is paid."""

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import utcnow
from app.modules.beneficiaries.models import Beneficiary, BeneficiaryTransfer
from app.modules.beneficiaries.payout.fake import FakePayoutProvider
from app.modules.beneficiaries.sweeper import TransferSweeper
from app.modules.payments.gateway.base import GatewayPaymentStatus
from app.modules.payments.gateway.fake import CheckoutResult, FakePaymentGateway
from tests.helpers import (
    add_saved_card,
    bearer,
    make_settings,
    new_idempotency_key,
    register,
    register_kyc_verified,
)
from tests.modules.beneficiaries.test_beneficiaries import ACCOUNT, added

TRANSFERS = "/api/v1/transfers"
PAYER = "asha.verma@okhdfcbank"
Auth = dict[str, str]


@pytest.fixture
def settings() -> Settings:
    # Beneficiaries in most tests are minutes old: keep the new-beneficiary cap out of the
    # way unless a test is about it.
    return make_settings(new_beneficiary_hours=0, transfer_sweep_min_age_seconds=0)


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
def payouts(app: FastAPI) -> FakePayoutProvider:
    provider: FakePayoutProvider = app.state.payout_provider
    return provider


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> Auth:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


@pytest.fixture
async def beneficiary(client: AsyncClient, auth: Auth) -> dict[str, Any]:
    return await added(client, auth)


async def start(
    client: AsyncClient, auth: Auth, body: dict[str, Any], key: str | None = None
) -> Response:
    return await client.post(
        TRANSFERS, headers=auth | {"Idempotency-Key": key or new_idempotency_key()}, json=body
    )


async def started(client: AsyncClient, auth: Auth, body: dict[str, Any]) -> dict[str, Any]:
    response = await start(client, auth, body)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def upi(beneficiary: dict[str, Any], amount: int = 5_000_00, **extra: Any) -> dict[str, Any]:
    return {"beneficiary_id": beneficiary["id"], "amount_paise": amount, "method": "upi"} | extra


async def verify(
    client: AsyncClient, auth: Auth, created: dict[str, Any], result: CheckoutResult
) -> dict[str, Any]:
    response = await client.post(
        f"{TRANSFERS}/{created['transfer']['id']}/verify",
        headers=auth,
        json={"payment_id": result.payment_id, "signature": result.signature},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def send_by_upi(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    beneficiary: dict[str, Any],
    amount: int = 5_000_00,
) -> dict[str, Any]:
    created = await started(client, auth, upi(beneficiary, amount))
    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    return await verify(client, auth, created, result)


async def get(client: AsyncClient, auth: Auth, transfer_id: str) -> dict[str, Any]:
    response = await client.get(f"{TRANSFERS}/{transfer_id}", headers=auth)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- Paying


async def test_pay_a_beneficiary_by_upi(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    beneficiary: dict[str, Any],
) -> None:
    created = await started(client, auth, upi(beneficiary, note="  Rent  December "))

    assert created["checkout"]["method"] == "upi"
    pending = created["transfer"]
    assert pending["status"] == "awaiting_payment"
    assert pending["beneficiary_name"] == "Ravi Kumar"
    assert pending["bank_name"] == "HDFC Bank"
    assert pending["account_last4"] == "5678"
    assert pending["note"] == "Rent December"
    assert pending["payment"]["amount_paise"] == 5_000_00
    assert pending["payment"]["description"] == "To Ravi Kumar"
    assert payouts.payouts == {}  # nobody is paid before the user pays

    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    paid = await verify(client, auth, created, result)

    assert paid["status"] == "success"
    assert len(paid["utr"]) == 12
    assert paid["completed_at"] is not None
    assert paid["payment"]["status"] == "success"
    [sent] = payouts.payouts.values()
    assert sent.request.reference == uuid.UUID(paid["id"]).hex
    assert sent.request.account_number == ACCOUNT
    assert sent.request.ifsc == "HDFC0000001"
    assert sent.request.amount_paise == 5_000_00
    assert sent.request.note == "Rent December"
    assert ACCOUNT not in json.dumps(paid)
    # Asking again changes nothing and pays nobody twice.
    again = await verify(client, auth, created, result)
    assert again["utr"] == paid["utr"]
    assert (await get(client, auth, paid["id"]))["status"] == "success"
    assert len(payouts.payouts) == 1


async def test_pay_a_beneficiary_with_a_saved_card(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
    beneficiary: dict[str, Any],
) -> None:
    from tests.modules.payments.test_payments import pay_with_card  # noqa: PLC0415

    card = await add_saved_card(client, auth, gateway)
    created = await started(
        client,
        auth,
        {
            "beneficiary_id": beneficiary["id"],
            "amount_paise": 1_200_00,
            "method": "card",
            "card_id": card["id"],
        },
    )
    assert created["checkout"]["customer_id"].startswith("cust_")

    result = await pay_with_card(db_session, gateway, created, card["id"])
    paid = await verify(client, auth, created, result)

    assert paid["status"] == "success"
    assert paid["payment"]["card"]["last4"] == card["last4"]


async def test_the_bank_refuses_and_the_user_is_refunded(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    refusing = await added(client, auth, account_number="123456785555")

    paid = await send_by_upi(client, auth, gateway, refusing)

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "bank_rejected"
    assert "refunded" in paid["failure_message"]
    assert paid["utr"] is None
    assert paid["payment"]["status"] == "refunded"
    assert paid["payment"]["refund_status"] == "processed"


async def test_a_pending_payout_is_confirmed_by_polling(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    slow = await added(client, auth, account_number="123456786666")

    paid = await send_by_upi(client, auth, gateway, slow)
    assert paid["status"] == "processing"
    assert paid["utr"] is None

    later = await get(client, auth, paid["id"])
    assert later["status"] == "success"
    assert later["utr"]


async def test_an_unanswered_payout_is_sent_again_once(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway, payouts: FakePayoutProvider
) -> None:
    flaky = await added(client, auth, account_number="123456787777")

    paid = await send_by_upi(client, auth, gateway, flaky)
    assert paid["status"] == "processing"  # the provider didn't answer
    assert payouts.payouts == {}

    later = await get(client, auth, paid["id"])
    assert later["status"] == "success"
    assert len(payouts.payouts) == 1


async def test_a_failed_payment_pays_nobody(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    beneficiary: dict[str, Any],
) -> None:
    created = await started(client, auth, upi(beneficiary))
    result = gateway.complete_checkout(
        created["checkout"]["order_id"], upi_vpa=PAYER, status=GatewayPaymentStatus.FAILED
    )

    failed = await verify(client, auth, created, result)

    assert failed["status"] == "failed"
    assert failed["failure_code"] == "payment_failed"
    assert payouts.payouts == {}


async def test_a_removed_beneficiary_is_still_paid_for_a_started_transfer(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway, beneficiary: dict[str, Any]
) -> None:
    created = await started(client, auth, upi(beneficiary))
    await client.delete(f"/api/v1/beneficiaries/{beneficiary['id']}", headers=auth)

    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    paid = await verify(client, auth, created, result)

    assert paid["status"] == "success"
    # New transfers to it are refused.
    response = await start(client, auth, upi(beneficiary))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "beneficiary_not_found"


# ---- Starting: checks


async def test_same_key_same_body_is_the_same_transfer(
    client: AsyncClient, auth: Auth, beneficiary: dict[str, Any]
) -> None:
    key = new_idempotency_key()
    first = await start(client, auth, upi(beneficiary), key)
    retry = await start(client, auth, upi(beneficiary), key)
    other = await start(client, auth, upi(beneficiary, 9_00), key)

    assert first.status_code == retry.status_code == 201
    assert retry.json()["transfer"]["id"] == first.json()["transfer"]["id"]
    assert other.status_code == 409
    assert other.json()["error"]["code"] == "idempotency_key_reused"


async def test_needs_an_idempotency_key(
    client: AsyncClient, auth: Auth, beneficiary: dict[str, Any]
) -> None:
    response = await client.post(TRANSFERS, headers=auth, json=upi(beneficiary))
    assert response.status_code in {400, 422}


@pytest.mark.parametrize(
    "extra",
    [
        {"amount_paise": 0},
        {"amount_paise": 10.5},
        {"amount_paise": "500"},
        {"method": "card"},  # no card_id
        {"card_id": str(uuid.uuid4())},  # card_id with upi
        {"note": "x" * 51},
        {"note": "<script>"},
        {"extra": True},
    ],
)
async def test_bad_input_is_422(
    client: AsyncClient, auth: Auth, beneficiary: dict[str, Any], extra: dict[str, Any]
) -> None:
    response = await start(client, auth, upi(beneficiary) | extra)
    assert response.status_code == 422


async def test_at_least_one_rupee(
    client: AsyncClient, auth: Auth, beneficiary: dict[str, Any]
) -> None:
    response = await start(client, auth, upi(beneficiary, 99))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "amount_too_small"


async def test_unknown_or_other_users_beneficiary_is_404(
    app: FastAPI, client: AsyncClient, auth: Auth, beneficiary: dict[str, Any]
) -> None:
    unknown = await start(client, auth, upi({"id": str(uuid.uuid4())}))
    assert unknown.status_code == 404

    other = await register_kyc_verified(
        client, app, email="meera@example.com", phone="9876500000", full_name="Meera Rao"
    )
    response = await start(client, bearer(other["tokens"]["access_token"]), upi(beneficiary))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "beneficiary_not_found"


async def test_daily_limit_counts_everything_but_failures(
    app: FastAPI,
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    beneficiary: dict[str, Any],
) -> None:
    app.state.settings.transfer_daily_limit_paise = 10_000_00
    refusing = await added(client, auth, account_number="123456785555")
    await send_by_upi(client, auth, gateway, refusing, 9_000_00)  # failed: doesn't count
    await started(client, auth, upi(beneficiary, 6_000_00))  # not paid yet: counts

    over = await start(client, auth, upi(beneficiary, 4_000_01))
    assert over.status_code == 422
    assert over.json()["error"]["code"] == "transfer_daily_limit"
    assert "₹10,000" in over.json()["error"]["message"]
    assert (await start(client, auth, upi(beneficiary, 4_000_00))).status_code == 201


@pytest.mark.parametrize("settings", [make_settings(new_beneficiary_limit_paise=25_000_00)])
async def test_a_new_beneficiary_gets_a_lower_limit_for_a_day(
    client: AsyncClient, auth: Auth, db_session: AsyncSession, beneficiary: dict[str, Any]
) -> None:
    await started(client, auth, upi(beneficiary, 20_000_00))

    over = await start(client, auth, upi(beneficiary, 5_000_01))
    assert over.status_code == 422
    assert over.json()["error"]["code"] == "new_beneficiary_limit"
    assert "₹25,000" in over.json()["error"]["message"]

    # A day later the beneficiary isn't new, and only the daily limit applies.
    await db_session.execute(update(Beneficiary).values(created_at=utcnow() - timedelta(hours=25)))
    await db_session.commit()
    assert (await start(client, auth, upi(beneficiary, 50_000_00))).status_code == 201


@pytest.mark.parametrize("settings", [make_settings(payout_provider="none")])
async def test_no_payout_provider_means_no_money_is_taken(
    client: AsyncClient, auth: Auth, beneficiary: dict[str, Any]
) -> None:
    response = await start(client, auth, upi(beneficiary))

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "transfers_unavailable"


async def test_only_kyc_verified_users(client: AsyncClient) -> None:
    body = await register(client)
    auth = bearer(body["tokens"]["access_token"])

    response = await start(client, auth, upi({"id": str(uuid.uuid4())}))

    assert response.status_code == 403
    assert (await client.get(TRANSFERS, headers=auth)).status_code == 403


# ---- Without the app: webhooks and the background sweep


async def test_the_webhook_pays_the_beneficiary(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    db_session: AsyncSession,
    beneficiary: dict[str, Any],
) -> None:
    created = await started(client, auth, upi(beneficiary))
    order_id = created["checkout"]["order_id"]
    gateway.complete_checkout(order_id, upi_vpa=PAYER)  # the app never calls verify

    body = json.dumps(
        {
            "entity": "event",
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_x", "order_id": order_id}}},
        }
    ).encode()
    response = await client.post(
        "/api/v1/webhooks/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": gateway.sign_webhook(body),
            "X-Razorpay-Event-Id": f"evt_{uuid.uuid4().hex[:14]}",
        },
    )
    assert response.status_code == 200, response.text

    transfer = await db_session.get(BeneficiaryTransfer, uuid.UUID(created["transfer"]["id"]))
    assert transfer is not None
    assert transfer.status == "success"
    assert len(payouts.payouts) == 1


def sweeper(app: FastAPI) -> TransferSweeper:
    return TransferSweeper(
        session_factory=app.state.session_factory,
        gateway=app.state.payment_gateway,
        provider=app.state.payout_provider,
        cipher=app.state.field_cipher,
        settings=app.state.settings,
    )


async def test_the_sweep_finishes_transfers_nobody_is_watching(
    app: FastAPI,
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    payouts: FakePayoutProvider,
    db_session: AsyncSession,
    beneficiary: dict[str, Any],
) -> None:
    # Paid in checkout, but the app closed before telling us.
    paid_unseen = await started(client, auth, upi(beneficiary, 1_000_00))
    gateway.complete_checkout(paid_unseen["checkout"]["order_id"], upi_vpa=PAYER)
    # Waiting for the bank.
    slow = await added(client, auth, account_number="123456786666")
    pending = await send_by_upi(client, auth, gateway, slow, 2_000_00)
    assert pending["status"] == "processing"
    # Started and never paid.
    await started(client, auth, upi(beneficiary, 3_000_00))

    report = await sweeper(app).sweep()

    assert (report.checked, report.changed, report.errors) == (3, 2, 0)
    rows = {
        t.amount_paise: t.status
        for t in (await db_session.scalars(select(BeneficiaryTransfer))).all()
    }
    assert rows == {1_000_00: "success", 2_000_00: "success", 3_000_00: "awaiting_payment"}
    assert len(payouts.payouts) == 2
    # A second run finds nothing more to do.
    assert (await sweeper(app).sweep()).changed == 0


# ---- History


async def test_transfer_history(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway, beneficiary: dict[str, Any]
) -> None:
    first = await send_by_upi(client, auth, gateway, beneficiary, 1_000_00)
    second = await send_by_upi(client, auth, gateway, beneficiary, 2_000_00)
    await started(client, auth, upi(beneficiary, 3_000_00))  # never paid: not listed

    page = (await client.get(f"{TRANSFERS}?limit=1", headers=auth)).json()
    assert [item["id"] for item in page["items"]] == [second["id"]]
    rest = (
        await client.get(f"{TRANSFERS}?limit=5&cursor={page['next_cursor']}", headers=auth)
    ).json()
    assert [item["id"] for item in rest["items"]] == [first["id"]]
    assert rest["next_cursor"] is None


async def test_other_users_cant_see_transfers(
    app: FastAPI,
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    beneficiary: dict[str, Any],
) -> None:
    paid = await send_by_upi(client, auth, gateway, beneficiary)
    other = await register_kyc_verified(
        client, app, email="meera@example.com", phone="9876500000", full_name="Meera Rao"
    )
    other_auth = bearer(other["tokens"]["access_token"])

    assert (await client.get(TRANSFERS, headers=other_auth)).json()["items"] == []
    gone = await client.get(f"{TRANSFERS}/{paid['id']}", headers=other_auth)
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "transfer_not_found"


async def test_the_app_runs_the_transfer_sweep_in_the_background(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        [task] = [t for t in app.state.background_tasks if t.get_name() == "transfer_sweep"]
        assert not task.done()
    assert task.cancelled()


@pytest.mark.parametrize(
    "overrides", [{"transfer_sweep_enabled": False}, {"payout_provider": "none"}]
)
async def test_the_transfer_sweep_can_be_turned_off(
    app: FastAPI, settings: Settings, overrides: dict[str, Any]
) -> None:
    app.state.settings = settings.model_copy(update=overrides)
    async with app.router.lifespan_context(app):
        names = [task.get_name() for task in app.state.background_tasks]
        assert "transfer_sweep" not in names
