from app.core.config import Settings
from app.modules.bbps.provider.base import BbpsProvider
from app.modules.bbps.provider.fake import FakeBbpsProvider
from app.modules.bbps.provider.unavailable import UnavailableBbpsProvider


def create_bbps_provider(settings: Settings) -> BbpsProvider:
    """Settings validation has already refused the fake provider in production."""
    if settings.bbps_provider == "fake":
        return FakeBbpsProvider()
    return UnavailableBbpsProvider()


__all__ = ["BbpsProvider", "create_bbps_provider"]
