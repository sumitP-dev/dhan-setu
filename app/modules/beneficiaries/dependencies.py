from typing import Annotated

from fastapi import Depends, Request

from app.core.config import AppSettings
from app.core.database import DbSession
from app.core.encryption import FieldCipher
from app.core.redis import RedisClient
from app.modules.beneficiaries.ifsc import CachedIfscLookup, IfscDirectory
from app.modules.beneficiaries.provider import BankVerificationProvider
from app.modules.beneficiaries.repository import BeneficiaryRepository
from app.modules.beneficiaries.service import BeneficiaryService
from app.modules.kyc.dependencies import get_field_cipher


def get_bank_verification_provider(request: Request) -> BankVerificationProvider:
    provider: BankVerificationProvider = request.app.state.bank_verification_provider
    return provider


def get_ifsc_directory(request: Request) -> IfscDirectory:
    directory: IfscDirectory = request.app.state.ifsc_directory
    return directory


def get_beneficiary_service(
    db: DbSession,
    redis: RedisClient,
    settings: AppSettings,
    provider: Annotated[BankVerificationProvider, Depends(get_bank_verification_provider)],
    directory: Annotated[IfscDirectory, Depends(get_ifsc_directory)],
    cipher: Annotated[FieldCipher | None, Depends(get_field_cipher)],
) -> BeneficiaryService:
    return BeneficiaryService(
        repository=BeneficiaryRepository(db),
        provider=provider,
        ifsc=CachedIfscLookup(directory, redis),
        cipher=cipher,
        redis=redis,
        settings=settings,
    )


BeneficiaryServiceDep = Annotated[BeneficiaryService, Depends(get_beneficiary_service)]
