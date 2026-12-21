from typing import Annotated

from fastapi import Depends, Request

from app.core.config import AppSettings
from app.core.database import DbSession
from app.modules.support.assistant.runner import SupportAssistant
from app.modules.support.repository import SupportRepository
from app.modules.support.service import SupportService


def get_support_service(db: DbSession, settings: AppSettings) -> SupportService:
    return SupportService(SupportRepository(db), settings)


SupportServiceDep = Annotated[SupportService, Depends(get_support_service)]


def get_support_assistant(request: Request) -> SupportAssistant | None:
    """None unless SUPPORT_AI_ENABLED."""
    assistant: SupportAssistant | None = getattr(request.app.state, "support_assistant", None)
    return assistant


SupportAssistantDep = Annotated[SupportAssistant | None, Depends(get_support_assistant)]
