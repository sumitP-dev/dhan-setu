from typing import Annotated

from fastapi import Depends, Request

from app.core.config import AppSettings
from app.core.database import DbSession
from app.modules.bbps.provider import BbpsProvider
from app.modules.bbps.repository import BbpsRepository
from app.modules.bbps.service import BbpsService
from app.modules.payments.dependencies import PaymentServiceDep
from app.modules.payments.repository import PaymentRepository


def get_bbps_provider(request: Request) -> BbpsProvider:
    provider: BbpsProvider = request.app.state.bbps_provider
    return provider


BbpsProviderDep = Annotated[BbpsProvider, Depends(get_bbps_provider)]


def get_bbps_service(
    db: DbSession, payments: PaymentServiceDep, provider: BbpsProviderDep, settings: AppSettings
) -> BbpsService:
    return BbpsService(
        bills=BbpsRepository(db),
        payments=payments,
        payment_rows=PaymentRepository(db),
        provider=provider,
        settings=settings,
    )


BbpsServiceDep = Annotated[BbpsService, Depends(get_bbps_service)]
