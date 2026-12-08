"""The BBPS provider interface. A provider is a Bharat Connect (BBPS) agent institution,
or a platform built on one: it lists billers, fetches a customer's bill from the biller,
and pays it.

Money never moves through the provider here: the user pays us first (card or UPI, through
the payment gateway) and only then do we ask the provider to pay the biller. Every
payment carries our own reference, so asking twice never pays the biller twice.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol

from fastapi import status

from app.common.enums import BillCategory
from app.common.exceptions import AppError, InvalidInputError, NotFoundError


class BbpsProviderError(AppError):
    """The provider refused the request or answered with something unexpected."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "bbps_provider_error"
    message = "The biller couldn't be reached. Try again."


class BbpsProviderUnavailableError(BbpsProviderError):
    """Timeout, network failure or a 5xx from the provider. The outcome is unknown."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "bbps_unavailable"
    message = "Bill payments aren't available right now. Try again later."


class BillNotFoundError(NotFoundError):
    code = "bill_account_not_found"
    message = "The biller has no account with these details. Check them and try again."


class NoBillDueError(InvalidInputError):
    code = "no_bill_due"
    message = "There's no bill due for this account right now."


# Biller ids go into URL paths and provider requests; checking the shape keeps out
# anything else.
BILLER_ID_PATTERN = r"^[A-Z0-9]{6,20}$"
_BILLER_ID_RE = re.compile(BILLER_ID_PATTERN)


def is_biller_id(value: str) -> bool:
    return _BILLER_ID_RE.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class BillerParam:
    """One detail the biller needs to find the account, e.g. a consumer number."""

    key: str
    label: str
    pattern: str  # a regular expression the whole value must match
    hint: str


@dataclass(frozen=True, slots=True)
class Biller:
    id: str
    name: str
    category: BillCategory
    params: tuple[BillerParam, ...]
    # False: the biller sends no bill (e.g. a DTH recharge); the user enters an amount.
    fetch_supported: bool
    min_amount_paise: int
    max_amount_paise: int
    region: str | None = None


@dataclass(frozen=True, slots=True)
class FetchedBill:
    reference: str  # the provider's id for this fetch; payments quote it
    amount_paise: int
    customer_name: str | None
    bill_number: str | None
    bill_date: date | None
    due_date: date | None


class BillPaymentState(StrEnum):
    SUCCESS = "success"  # the biller accepted it
    FAILED = "failed"  # the biller refused it: nothing was paid to them
    PENDING = "pending"  # not confirmed yet; ask again later


@dataclass(frozen=True, slots=True)
class BillPaymentRequest:
    reference: str  # ours, one per bill payment; the provider pays each reference once
    biller_id: str
    params: Mapping[str, str]
    amount_paise: int
    fetch_reference: str | None  # the fetched bill being paid, if the biller sends bills


@dataclass(frozen=True, slots=True)
class BillPaymentOutcome:
    state: BillPaymentState
    # The BBPS transaction reference: proof of payment the biller recognises.
    txn_ref: str | None = None
    reason: str | None = None


class BbpsProvider(Protocol):
    async def list_billers(self) -> Sequence[Biller]: ...

    async def fetch_bill(self, biller: Biller, params: Mapping[str, str]) -> FetchedBill:
        """Raises BillNotFoundError or NoBillDueError for the customer's account."""
        ...

    async def pay_bill(self, request: BillPaymentRequest) -> BillPaymentOutcome:
        """Pays the biller once per reference; asking again returns the first outcome."""
        ...

    async def payment_status(self, reference: str) -> BillPaymentOutcome | None:
        """None if the provider never received a payment with this reference."""
        ...

    async def aclose(self) -> None: ...
