"""The bank account verification provider interface ("penny drop").

A provider sends ₹1 to the account (or asks the bank directly) and reports whether the
account exists and the account holder's name as the bank has it. Real providers are
RazorpayX, Cashfree and similar; each check costs money, so checks are capped per user.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from fastapi import status

from app.common.exceptions import AppError


class BankVerificationUnavailableError(AppError):
    """Timeout, network failure, the bank didn't answer, or no provider is set up."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "bank_verification_unavailable"
    message = "We couldn't check this account with the bank right now. Try again later."


class AccountOutcome(StrEnum):
    VALID = "valid"  # the account exists and can receive money
    NOT_FOUND = "not_found"  # no such account at this bank
    INVALID = "invalid"  # closed, frozen or can't receive money


@dataclass(frozen=True, slots=True)
class AccountCheck:
    account_number: str
    ifsc: str
    # The name the user expects; some providers also report how well it matches. We
    # always compare names ourselves (see names.py).
    name: str
    # Our reference for the check, so a provider can tell retries apart.
    reference: str


@dataclass(frozen=True, slots=True)
class AccountCheckResult:
    outcome: AccountOutcome
    # The account holder's name as the bank has it; only for VALID.
    registered_name: str | None = None


class BankVerificationProvider(Protocol):
    async def verify_account(self, check: AccountCheck) -> AccountCheckResult:
        """Raises BankVerificationUnavailableError if the outcome is unknown."""
        ...

    async def aclose(self) -> None: ...
