"""A stand-in payout provider: no money moves.

The account number's last four digits choose the outcome (accounts ending 0000-3333
can't be saved as beneficiaries, so these use other endings):
  5555  the bank refuses the transfer (the user is refunded)
  6666  pending at first; confirmed the next time anyone asks
  7777  the first send gets no answer (timeout); sending it again works
  other credited straight away
"""

import secrets
from dataclasses import dataclass

from app.modules.beneficiaries.payout.base import (
    PayoutOutcome,
    PayoutProviderError,
    PayoutRequest,
    PayoutState,
)

BANK_REFUSES = "5555"
PENDING_FIRST = "6666"
NO_ANSWER_FIRST = "7777"


@dataclass(slots=True)
class FakePayout:
    request: PayoutRequest
    outcome: PayoutOutcome


class FakePayoutProvider:
    def __init__(self) -> None:
        self.payouts: dict[str, FakePayout] = {}
        self.available = True
        self._unanswered: set[str] = set()

    async def send_payout(self, request: PayoutRequest) -> PayoutOutcome:
        if not self.available:
            raise PayoutProviderError
        sent = self.payouts.get(request.reference)
        if sent is not None:
            if sent.request != request:
                raise PayoutProviderError(code="payout_reference_reused")
            return sent.outcome
        ending = request.account_number[-4:]
        if ending == NO_ANSWER_FIRST and request.reference not in self._unanswered:
            self._unanswered.add(request.reference)
            raise PayoutProviderError
        if ending == BANK_REFUSES:
            outcome = PayoutOutcome(PayoutState.FAILED, reason="Account closed")
        elif ending == PENDING_FIRST:
            outcome = PayoutOutcome(PayoutState.PENDING)
        else:
            outcome = PayoutOutcome(PayoutState.SUCCESS, utr=_utr())
        self.payouts[request.reference] = FakePayout(request, outcome)
        return outcome

    async def payout_status(self, reference: str) -> PayoutOutcome | None:
        if not self.available:
            raise PayoutProviderError
        sent = self.payouts.get(reference)
        if sent is None:
            return None
        if sent.outcome.state == PayoutState.PENDING:
            # The bank confirms it by the time anyone asks.
            sent.outcome = PayoutOutcome(PayoutState.SUCCESS, utr=_utr())
        return sent.outcome

    async def aclose(self) -> None:
        return None


def _utr() -> str:
    # IMPS UTRs are 12 digits.
    return f"{secrets.randbelow(10**12):012d}"
