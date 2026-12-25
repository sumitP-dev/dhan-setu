from app.core.config import Settings
from app.modules.beneficiaries.payout.base import PayoutProvider
from app.modules.beneficiaries.payout.fake import FakePayoutProvider
from app.modules.beneficiaries.payout.unavailable import UnavailablePayoutProvider


def create_payout_provider(settings: Settings) -> PayoutProvider:
    """Settings validation has already refused the fake provider in production."""
    if settings.payout_provider == "fake":
        return FakePayoutProvider()
    return UnavailablePayoutProvider()


__all__ = ["PayoutProvider", "create_payout_provider"]
