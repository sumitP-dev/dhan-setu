"""The background sweep that finishes bill payments nobody is watching."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import RefundStatus
from app.core.config import Settings
from app.core.database import utcnow
from app.core.jobs import run_periodically
from app.modules.bbps.models import BillPayment
from app.modules.bbps.provider.fake import FakeBbpsProvider
from app.modules.bbps.sweeper import BillPaymentSweeper, SweepReport
from app.modules.payments.gateway.fake import FakePaymentGateway
from app.modules.payments.models import Payment
from tests.helpers import FakeRedis, bearer, make_settings, register_kyc_verified
from tests.modules.admin.test_admin_bill_payments import stuck_with_the_biller
from tests.modules.bbps.test_bbps import PAYER, fetched, get, started, verify
from tests.modules.payments.test_payments import events


@pytest.fixture
def settings() -> Settings:
    # Sweep everything unfinished, however recently it changed.
    return make_settings(bill_sweep_min_age_seconds=0)


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
def provider(app: FastAPI) -> FakeBbpsProvider:
    provider: FakeBbpsProvider = app.state.bbps_provider
    return provider


@pytest.fixture
async def asha(client: AsyncClient, app: FastAPI) -> dict[str, Any]:
    body = await register_kyc_verified(client, app)
    return {"id": body["user"]["id"], "auth": bearer(body["tokens"]["access_token"])}


def sweeper(app: FastAPI, **settings: Any) -> BillPaymentSweeper:
    base: Settings = app.state.settings
    return BillPaymentSweeper(
        session_factory=app.state.session_factory,
        gateway=app.state.payment_gateway,
        provider=app.state.bbps_provider,
        settings=base.model_copy(update=settings),
    )


async def sweep(app: FastAPI, **settings: Any) -> SweepReport:
    return await sweeper(app, **settings).sweep()


def counts(report: SweepReport) -> tuple[int, int, int]:
    return report.checked, report.changed, report.errors


# ---- What it finishes


async def test_finishes_a_bill_stuck_with_the_biller(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    paid = await stuck_with_the_biller(client, asha, gateway, provider)

    # The provider is still down: nothing changes, and it's tried again next time.
    provider.available = False
    assert counts(await sweep(app)) == (1, 0, 0)
    assert (await get(client, asha["auth"], paid["id"]))["status"] == "processing"

    provider.available = True
    assert counts(await sweep(app)) == (1, 1, 0)
    done = await get(client, asha["auth"], paid["id"])
    assert done["status"] == "success"
    assert done["bbps_txn_ref"].startswith("TEST")
    assert len(provider.payments) == 1  # the biller was paid once

    # Finished: not looked at again.
    assert counts(await sweep(app)) == (0, 0, 0)


async def test_a_pending_biller_is_asked_again(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    """The biller said "pending" and the app was closed before it asked again."""
    bill = await fetched(client, asha["auth"], "1234563333")
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    paid = await verify(client, asha["auth"], created, result)
    assert paid["status"] == "processing"

    assert counts(await sweep(app)) == (1, 1, 0)
    assert len(provider.payments) == 1
    async with app.state.session_factory() as session:
        bill_payment = await session.get(BillPayment, uuid.UUID(paid["id"]))
        assert bill_payment is not None
        assert bill_payment.status == "success"


async def test_finishes_a_bill_paid_in_checkout_but_never_confirmed(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    """The user paid, then the app closed before it told us, and no webhook came."""
    bill = await fetched(client, asha["auth"])
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)

    assert counts(await sweep(app)) == (1, 1, 0)
    done = await get(client, asha["auth"], created["bill_payment"]["id"])
    assert done["status"] == "success"
    assert done["payment"]["status"] == "success"
    assert len(provider.payments) == 1


async def test_carries_on_with_a_refund_that_did_not_go_through(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    paid = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    # The biller refuses, but the gateway is down when the money should go back.
    gateway.unavailable = True
    assert counts(await sweep(app)) == (1, 1, 0)
    refused = await get(client, asha["auth"], paid["id"])
    assert refused["status"] == "failed"
    assert refused["payment"]["refund_status"] == "pending"

    # Still down: logged as an error, nothing changes.
    assert counts(await sweep(app)) == (1, 0, 1)

    gateway.unavailable = False
    assert counts(await sweep(app)) == (1, 1, 0)
    done = await get(client, asha["auth"], paid["id"])
    assert done["payment"]["status"] == "refunded"
    assert done["payment"]["refund_status"] == "processed"
    assert len(gateway.refunds) == 1
    assert (await events(db_session, paid["payment"]["id"]))[-1] == (
        "success",
        "refunded",
        "biller_declined",
    )
    assert counts(await sweep(app)) == (0, 0, 0)


async def test_one_failure_does_not_stop_the_rest(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    refused = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    gateway.unavailable = True
    await sweep(app)  # refused, refund left pending
    gateway.unavailable = False
    stuck = await stuck_with_the_biller(client, asha, gateway, provider, "1234567890")
    gateway.unavailable = True

    # The refund's follow-up fails (gateway down); the other bill still gets finished.
    report = await sweep(app)
    assert counts(report) == (2, 1, 1)
    assert (await get(client, asha["auth"], stuck["id"]))["status"] == "success"
    assert (await get(client, asha["auth"], refused["id"]))["payment"]["status"] == "success"


# ---- What it leaves alone


async def test_leaves_recent_changes_to_the_open_app(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    await stuck_with_the_biller(client, asha, gateway, provider)
    assert counts(await sweep(app, bill_sweep_min_age_seconds=600)) == (0, 0, 0)
    assert counts(await sweep(app)) == (1, 1, 0)


async def test_leaves_a_refund_the_gateway_refused_to_a_person(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    paid = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    gateway.unavailable = True
    await sweep(app)
    gateway.unavailable = False
    await db_session.execute(
        update(Payment)
        .where(Payment.id == uuid.UUID(paid["payment"]["id"]))
        .values(refund_status=RefundStatus.FAILED)
    )
    await db_session.commit()

    assert counts(await sweep(app)) == (0, 0, 0)
    assert gateway.refunds == {}


async def test_leaves_checkouts_older_than_a_day(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    db_session: AsyncSession,
) -> None:
    bill = await fetched(client, asha["auth"])
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    assert counts(await sweep(app)) == (1, 0, 0)  # not paid yet

    await db_session.execute(
        update(BillPayment)
        .where(BillPayment.id == uuid.UUID(created["bill_payment"]["id"]))
        .values(created_at=utcnow() - timedelta(days=2))
    )
    await db_session.commit()
    assert counts(await sweep(app)) == (0, 0, 0)


async def test_takes_at_most_one_batch_per_run(
    app: FastAPI,
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    for account in ("1234567890", "1234567891", "1234567892"):
        await stuck_with_the_biller(client, asha, gateway, provider, account)

    first = await sweep(app, bill_sweep_batch_size=2)
    assert counts(first) == (2, 2, 0)
    assert first.more is True
    second = await sweep(app, bill_sweep_batch_size=2)
    assert counts(second) == (1, 1, 0)
    assert second.more is False


# ---- Running it


async def test_the_app_runs_the_sweep_in_the_background(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        [task] = [t for t in app.state.background_tasks if t.get_name() == "bill_payment_sweep"]
        assert not task.done()
    assert task.cancelled()


@pytest.mark.parametrize("overrides", [{"bill_sweep_enabled": False}, {"bbps_provider": "none"}])
async def test_the_sweep_can_be_turned_off(
    app: FastAPI, settings: Settings, overrides: dict[str, Any]
) -> None:
    app.state.settings = settings.model_copy(update=overrides)
    async with app.router.lifespan_context(app):
        names = [task.get_name() for task in app.state.background_tasks]
        assert "bill_payment_sweep" not in names


class AlwaysClaims:
    """A Redis whose lock is always free, so every run goes ahead."""

    async def set(self, *args: Any, **kwargs: Any) -> bool:
        return True


async def test_a_failing_run_does_not_stop_the_job() -> None:
    runs: list[int] = []
    two_runs = asyncio.Event()

    async def job() -> None:
        runs.append(len(runs))
        if len(runs) == 1:
            raise RuntimeError("boom")
        two_runs.set()

    task = asyncio.create_task(
        run_periodically(
            "test",
            job,
            interval_seconds=0.001,
            redis=AlwaysClaims(),  # type: ignore[arg-type]
            first_run_delay_seconds=0,
        )
    )
    await asyncio.wait_for(two_runs.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(runs) >= 2


async def test_only_one_process_runs_each_interval() -> None:
    redis = FakeRedis()
    runs: list[str] = []

    def job_for(name: str) -> Any:
        async def job() -> None:
            runs.append(name)

        return job

    tasks = [
        asyncio.create_task(
            run_periodically(
                "shared",
                job_for(name),
                interval_seconds=60,
                redis=redis,  # type: ignore[arg-type]
                first_run_delay_seconds=0,
            )
        )
        for name in ("first", "second")
    ]
    await asyncio.sleep(0.05)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert len(runs) == 1


class RedisDown:
    async def set(self, *args: Any, **kwargs: Any) -> bool:
        raise RedisConnectionError


async def test_without_redis_the_run_is_skipped() -> None:
    runs: list[int] = []

    async def job() -> None:
        runs.append(1)

    task = asyncio.create_task(
        run_periodically(
            "test",
            job,
            interval_seconds=0.001,
            redis=RedisDown(),  # type: ignore[arg-type]
            first_run_delay_seconds=0,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runs == []
