"""Used when no BBPS provider is set up (BBPS_PROVIDER=none): every call says bill
payments aren't available."""

from collections.abc import Mapping, Sequence
from typing import NoReturn

from app.modules.bbps.provider.base import (
    BbpsProviderUnavailableError,
    Biller,
    BillPaymentOutcome,
    BillPaymentRequest,
    FetchedBill,
)


def _unavailable() -> NoReturn:
    raise BbpsProviderUnavailableError


class UnavailableBbpsProvider:
    async def list_billers(self) -> Sequence[Biller]:
        _unavailable()

    async def fetch_bill(self, biller: Biller, params: Mapping[str, str]) -> FetchedBill:
        _unavailable()

    async def pay_bill(self, request: BillPaymentRequest) -> BillPaymentOutcome:
        _unavailable()

    async def payment_status(self, reference: str) -> BillPaymentOutcome | None:
        _unavailable()

    async def aclose(self) -> None:
        return None
