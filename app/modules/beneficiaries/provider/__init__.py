from app.core.config import Settings
from app.modules.beneficiaries.provider.base import BankVerificationProvider
from app.modules.beneficiaries.provider.fake import FakeBankVerificationProvider
from app.modules.beneficiaries.provider.unavailable import UnavailableBankVerificationProvider


def create_bank_verification_provider(settings: Settings) -> BankVerificationProvider:
    """Settings validation has already refused the fake provider in production."""
    if settings.bank_verification_provider == "fake":
        return FakeBankVerificationProvider()
    return UnavailableBankVerificationProvider()


__all__ = ["BankVerificationProvider", "create_bank_verification_provider"]
