"""Used when no bank verification provider is set up (BANK_VERIFICATION_PROVIDER=none):
every check says verification isn't available, so no beneficiary can be added."""

from app.modules.beneficiaries.provider.base import (
    AccountCheck,
    AccountCheckResult,
    BankVerificationUnavailableError,
)


class UnavailableBankVerificationProvider:
    async def verify_account(self, check: AccountCheck) -> AccountCheckResult:
        raise BankVerificationUnavailableError

    async def aclose(self) -> None:
        return None
