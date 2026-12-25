"""The payout provider interface: sends money from our account to a bank account by
IMPS or NEFT (RazorpayX Payouts, Cashfree Payouts and similar).

Money only goes out after the user has paid us (card or UPI, through the payment
gateway). Every payout carries our own reference, and the provider pays each reference
once, so asking twice never pays twice.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from fastapi import status

from app.common.exceptions import AppError


class PayoutProviderError(AppError):
    """Timeout, network failure, or an answer we don't understand: the outcome is
    unknown, so the transfer stays processing and is asked about again later."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "payout_unavailable"
    message = "Bank transfers aren't available right now. Try again later."


class PayoutState(StrEnum):
    SUCCESS = "success"  # the beneficiary's bank credited the account
    FAILED = "failed"  # the bank refused it (e.g. account closed): nothing was paid
    PENDING = "pending"  # not confirmed yet; ask again later


@dataclass(frozen=True, slots=True)
class PayoutRequest:
    reference: str  # ours, one per transfer; the provider pays each reference once
    account_number: str
    ifsc: str
    name: str
    amount_paise: int
    note: str | None


@dataclass(frozen=True, slots=True)
class PayoutOutcome:
    state: PayoutState
    # The bank's transaction reference (UTR): proof the beneficiary's bank recognises.
    utr: str | None = None
    reason: str | None = None


class PayoutProvider(Protocol):
    async def send_payout(self, request: PayoutRequest) -> PayoutOutcome:
        """Pays once per reference; asking again returns the first outcome. Raises
        PayoutProviderError when the outcome is unknown."""
        ...

    async def payout_status(self, reference: str) -> PayoutOutcome | None:
        """None if the provider never received a payout with this reference."""
        ...

    async def aclose(self) -> None: ...
