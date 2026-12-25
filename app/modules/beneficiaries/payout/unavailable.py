"""Used when no payout provider is set up (PAYOUT_PROVIDER=none). Transfers can't be
started (the service checks first), so these are never reached with money taken."""

from app.modules.beneficiaries.payout.base import (
    PayoutOutcome,
    PayoutProviderError,
    PayoutRequest,
)


class UnavailablePayoutProvider:
    async def send_payout(self, request: PayoutRequest) -> PayoutOutcome:
        raise PayoutProviderError

    async def payout_status(self, reference: str) -> PayoutOutcome | None:
        raise PayoutProviderError

    async def aclose(self) -> None:
        return None
