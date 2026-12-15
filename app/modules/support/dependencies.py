from typing import Annotated

from fastapi import Depends

from app.core.config import AppSettings
from app.core.database import DbSession
from app.modules.support.repository import SupportRepository
from app.modules.support.service import SupportService


def get_support_service(db: DbSession, settings: AppSettings) -> SupportService:
    return SupportService(SupportRepository(db), settings)


SupportServiceDep = Annotated[SupportService, Depends(get_support_service)]
