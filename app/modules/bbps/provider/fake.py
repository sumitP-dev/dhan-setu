"""A stand-in BBPS provider with test billers. Nobody is paid. Refused in production.

What happens depends on the last 4 characters of the account detail (the first field):

    0000  the biller has no such account (fetch fails)
    1111  nothing is due (fetch fails)
    2222  the biller refuses the payment (we refund the user)
    3333  the payment is pending at first, then succeeds when its status is checked
    other a bill is due: an amount between ₹200 and ₹5,000 that depends on the number
"""

import hashlib
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from app.common.enums import BillCategory
from app.core.database import utcnow
from app.modules.bbps.provider.base import (
    BbpsProviderError,
    BbpsProviderUnavailableError,
    Biller,
    BillerParam,
    BillNotFoundError,
    BillPaymentOutcome,
    BillPaymentRequest,
    BillPaymentState,
    FetchedBill,
    NoBillDueError,
)

NO_ACCOUNT = "0000"
NOTHING_DUE = "1111"
BILLER_DECLINES = "2222"
PENDING_FIRST = "3333"

_TEN_DIGITS = r"^[0-9]{10}$"
# Fetched bills are paid in full, whatever the amount (the payment limit still applies).
_MIN_BILL = 100
_MAX_BILL = 1_00_000_00

TEST_BILLERS: tuple[Biller, ...] = (
    Biller(
        id="TESTELEC00KA01",
        name="Karnataka Power (Test)",
        category=BillCategory.ELECTRICITY,
        params=(BillerParam("account_id", "Account ID", _TEN_DIGITS, "10 digits, on your bill"),),
        fetch_supported=True,
        region="Karnataka",
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTELEC00MH01",
        name="Mumbai Electric (Test)",
        category=BillCategory.ELECTRICITY,
        params=(BillerParam("consumer_number", "Consumer number", r"^[0-9]{12}$", "12 digits"),),
        fetch_supported=True,
        region="Maharashtra",
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTELEC00DL01",
        name="Delhi Power (Test)",
        category=BillCategory.ELECTRICITY,
        params=(BillerParam("ca_number", "CA number", r"^[0-9]{11}$", "11 digits"),),
        fetch_supported=True,
        region="Delhi",
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTMOBP00IN01",
        name="Swift Mobile Postpaid (Test)",
        category=BillCategory.MOBILE_POSTPAID,
        params=(
            BillerParam(
                "mobile_number", "Mobile number", r"^[6-9][0-9]{9}$", "10-digit mobile number"
            ),
        ),
        fetch_supported=True,
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTBRDB00IN01",
        name="FiberNet Broadband (Test)",
        category=BillCategory.BROADBAND,
        params=(
            BillerParam(
                "account_number", "Account number", r"^[A-Z0-9]{6,12}$", "6-12 letters or digits"
            ),
        ),
        fetch_supported=True,
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTDTH000IN01",
        name="SkyView DTH (Test)",
        category=BillCategory.DTH,
        params=(BillerParam("subscriber_id", "Subscriber ID", _TEN_DIGITS, "10 digits"),),
        fetch_supported=False,  # a recharge: the user picks the amount
        min_amount_paise=100_00,
        max_amount_paise=25_000_00,
    ),
    Biller(
        id="TESTGAS000IN01",
        name="City Gas (Test)",
        category=BillCategory.GAS,
        params=(BillerParam("bp_number", "BP number", _TEN_DIGITS, "10 digits"),),
        fetch_supported=True,
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
    Biller(
        id="TESTWATR00DL01",
        name="Jal Board (Test)",
        category=BillCategory.WATER,
        params=(BillerParam("k_number", "K number", _TEN_DIGITS, "10 digits"),),
        fetch_supported=True,
        region="Delhi",
        min_amount_paise=_MIN_BILL,
        max_amount_paise=_MAX_BILL,
    ),
)


def _account(biller: Biller, params: Mapping[str, str]) -> str:
    return params.get(biller.params[0].key, "")


@dataclass(slots=True)
class _Paid:
    request: BillPaymentRequest
    outcome: BillPaymentOutcome


class FakeBbpsProvider:
    def __init__(self, billers: Sequence[Biller] = TEST_BILLERS) -> None:
        self.billers = {biller.id: biller for biller in billers}
        self.fetches: dict[str, FetchedBill] = {}
        self.payments: dict[str, _Paid] = {}
        # Tests turn this off to act as if the provider can't be reached.
        self.available = True

    def _check_available(self) -> None:
        if not self.available:
            raise BbpsProviderUnavailableError

    async def list_billers(self) -> Sequence[Biller]:
        self._check_available()
        return tuple(self.billers.values())

    async def fetch_bill(self, biller: Biller, params: Mapping[str, str]) -> FetchedBill:
        self._check_available()
        account = _account(biller, params)
        if account.endswith(NO_ACCOUNT):
            raise BillNotFoundError
        if account.endswith(NOTHING_DUE):
            raise NoBillDueError
        seed = int(hashlib.sha256(f"{biller.id}:{account}".encode()).hexdigest()[:12], 16)
        today = utcnow().date()
        bill = FetchedBill(
            reference=f"FETCH{secrets.token_hex(8).upper()}",
            amount_paise=200_00 + seed % 4_800_00,
            customer_name="Test Customer",
            bill_number=f"B{seed % 10**10:010d}",
            bill_date=today - timedelta(days=5),
            due_date=today + timedelta(days=10),
        )
        self.fetches[bill.reference] = bill
        return bill

    async def pay_bill(self, request: BillPaymentRequest) -> BillPaymentOutcome:
        self._check_available()
        paid = self.payments.get(request.reference)
        if paid is not None:
            if paid.request != request:
                raise BbpsProviderError(code="bbps_reference_reused")
            return paid.outcome
        biller = self.billers.get(request.biller_id)
        if biller is None:
            raise BbpsProviderError(code="bbps_unknown_biller")
        outcome = self._decide(biller, request)
        self.payments[request.reference] = _Paid(request, outcome)
        return outcome

    def _decide(self, biller: Biller, request: BillPaymentRequest) -> BillPaymentOutcome:
        if biller.fetch_supported:
            bill = self.fetches.get(request.fetch_reference or "")
            if bill is None or bill.amount_paise != request.amount_paise:
                return BillPaymentOutcome(BillPaymentState.FAILED, reason="Bill doesn't match")
        account = _account(biller, request.params)
        if account.endswith((BILLER_DECLINES, NO_ACCOUNT)):
            return BillPaymentOutcome(BillPaymentState.FAILED, reason="Declined by the biller")
        if account.endswith(PENDING_FIRST):
            return BillPaymentOutcome(BillPaymentState.PENDING)
        return BillPaymentOutcome(BillPaymentState.SUCCESS, txn_ref=_txn_ref())

    async def payment_status(self, reference: str) -> BillPaymentOutcome | None:
        self._check_available()
        paid = self.payments.get(reference)
        if paid is None:
            return None
        if paid.outcome.state == BillPaymentState.PENDING:
            # The biller confirms it by the time anyone asks.
            paid.outcome = BillPaymentOutcome(BillPaymentState.SUCCESS, txn_ref=_txn_ref())
        return paid.outcome

    async def aclose(self) -> None:
        return None


def _txn_ref() -> str:
    return f"TEST{secrets.token_hex(8).upper()}"
