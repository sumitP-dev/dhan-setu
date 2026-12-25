import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_router
from app.common.exceptions import register_exception_handlers
from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, create_session_factory
from app.core.encryption import FieldCipher, decode_master_key
from app.core.jobs import run_periodically
from app.core.logging import configure_logging
from app.core.redis import create_redis_client
from app.modules.bbps.provider import create_bbps_provider
from app.modules.bbps.sweeper import BillPaymentSweeper
from app.modules.beneficiaries.ifsc import create_ifsc_directory
from app.modules.beneficiaries.payout import create_payout_provider
from app.modules.beneficiaries.provider import create_bank_verification_provider
from app.modules.beneficiaries.sweeper import TransferSweeper
from app.modules.kyc.dev_router import router as kyc_dev_router
from app.modules.kyc.provider import create_kyc_provider
from app.modules.notifications.service import ConsoleSmsSender
from app.modules.payments.dev_router import router as payments_dev_router
from app.modules.payments.gateway import create_payment_gateway
from app.modules.support.assistant.backend import AnthropicAssistantBackend
from app.modules.support.assistant.runner import SupportAssistant


def start_background_jobs(app: FastAPI) -> list[asyncio.Task[None]]:
    settings: Settings = app.state.settings
    tasks: list[asyncio.Task[None]] = []
    if settings.bill_sweep_enabled and settings.bbps_provider != "none":
        sweeper = BillPaymentSweeper(
            session_factory=app.state.session_factory,
            gateway=app.state.payment_gateway,
            provider=app.state.bbps_provider,
            settings=settings,
        )
        job = run_periodically(
            "bill_payment_sweep",
            sweeper.run,
            interval_seconds=settings.bill_sweep_interval_seconds,
            redis=app.state.redis,
        )
        tasks.append(asyncio.create_task(job, name="bill_payment_sweep"))
    if settings.transfer_sweep_enabled and settings.payout_provider != "none":
        transfer_sweeper = TransferSweeper(
            session_factory=app.state.session_factory,
            gateway=app.state.payment_gateway,
            provider=app.state.payout_provider,
            cipher=app.state.field_cipher,
            settings=settings,
        )
        job = run_periodically(
            "transfer_sweep",
            transfer_sweeper.run,
            interval_seconds=settings.transfer_sweep_interval_seconds,
            redis=app.state.redis,
        )
        tasks.append(asyncio.create_task(job, name="transfer_sweep"))
    assistant: SupportAssistant | None = app.state.support_assistant
    if assistant is not None:
        job = run_periodically(
            "support_assistant",
            assistant.run_pending,
            interval_seconds=60,
            redis=app.state.redis,
        )
        tasks.append(asyncio.create_task(job, name="support_assistant"))
    return tasks


async def stop_background_jobs(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.background_tasks = start_background_jobs(app)
    try:
        yield
    finally:
        await stop_background_jobs(app.state.background_tasks)
        await app.state.payment_gateway.aclose()
        await app.state.kyc_provider.aclose()
        await app.state.bbps_provider.aclose()
        await app.state.bank_verification_provider.aclose()
        await app.state.ifsc_directory.aclose()
        await app.state.payout_provider.aclose()
        if app.state.support_assistant_backend is not None:
            await app.state.support_assistant_backend.aclose()
        await app.state.redis.aclose()
        await app.state.engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """App factory. Run with: uvicorn app.main:create_app --factory"""
    settings = settings or get_settings()
    configure_logging(debug=settings.debug)

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        openapi_url=f"{settings.api_v1_prefix}/openapi.json" if settings.docs_enabled else None,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
    )

    # Clients are created here but connect lazily, so building the app never touches the network.
    app.state.settings = settings
    app.state.engine = create_db_engine(settings)
    app.state.session_factory = create_session_factory(app.state.engine)
    app.state.redis = create_redis_client(settings)
    app.state.sms_sender = ConsoleSmsSender(log_codes=settings.environment != "production")
    app.state.payment_gateway = create_payment_gateway(settings)
    app.state.kyc_provider = create_kyc_provider(settings)
    app.state.bbps_provider = create_bbps_provider(settings)
    app.state.bank_verification_provider = create_bank_verification_provider(settings)
    app.state.payout_provider = create_payout_provider(settings)
    app.state.ifsc_directory = create_ifsc_directory(
        settings.ifsc_directory, timeout_seconds=settings.ifsc_timeout_seconds
    )
    app.state.support_assistant_backend = None
    app.state.support_assistant = None
    if settings.support_ai_enabled:
        # The validator made sure these are set.
        assert settings.anthropic_api_key is not None  # noqa: S101
        assert settings.support_agent_id is not None  # noqa: S101
        assert settings.support_environment_id is not None  # noqa: S101
        app.state.support_assistant_backend = AnthropicAssistantBackend(
            api_key=settings.anthropic_api_key.get_secret_value(),
            agent_id=settings.support_agent_id,
            environment_id=settings.support_environment_id,
            budget_cents=settings.support_ai_session_budget_cents,
        )
        app.state.support_assistant = SupportAssistant(
            session_factory=app.state.session_factory,
            backend=app.state.support_assistant_backend,
            redis=app.state.redis,
            gateway=app.state.payment_gateway,
            bbps_provider=app.state.bbps_provider,
            settings=settings,
        )
    kyc_key = settings.kyc_encryption_key
    app.state.field_cipher = (
        FieldCipher(decode_master_key(kyc_key.get_secret_value())) if kyc_key else None
    )

    browser_origins = list(dict.fromkeys([*settings.cors_origins, *settings.admin_origins]))
    if browser_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=browser_origins,
            # The admin portal sends its session cookie to /admin/auth/refresh.
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Admin-Client"],
        )

    register_exception_handlers(app)
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    if settings.fake_kyc_pages_enabled:
        # Local development only: a stand-in DigiLocker consent page.
        app.include_router(kyc_dev_router, prefix=settings.api_v1_prefix)
    if settings.fake_checkout_enabled:
        # Local development only: a stand-in for Razorpay's checkout screen.
        app.include_router(payments_dev_router, prefix=settings.api_v1_prefix)
    return app
