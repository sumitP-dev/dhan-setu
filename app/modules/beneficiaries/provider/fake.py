"""A stand-in for a penny drop provider: nobody's account is checked and no money moves.

The last four digits of the account number choose the outcome:
  0000  no such account
  1111  account closed or frozen
  2222  the bank doesn't answer (503, try again)
  3333  the account is someone else's (RAHUL KUMAR SHARMA): the names won't match
  4444  the bank has the first name as an initial ("A VERMA" for "Asha Verma")
  other the account exists in the name the user typed
"""

from app.modules.beneficiaries.provider.base import (
    AccountCheck,
    AccountCheckResult,
    AccountOutcome,
    BankVerificationUnavailableError,
)

OTHER_HOLDER_NAME = "RAHUL KUMAR SHARMA"


class FakeBankVerificationProvider:
    def __init__(self) -> None:
        self.checks: list[AccountCheck] = []

    async def verify_account(self, check: AccountCheck) -> AccountCheckResult:
        self.checks.append(check)
        ending = check.account_number[-4:]
        if ending == "0000":
            return AccountCheckResult(AccountOutcome.NOT_FOUND)
        if ending == "1111":
            return AccountCheckResult(AccountOutcome.INVALID)
        if ending == "2222":
            raise BankVerificationUnavailableError
        if ending == "3333":
            return AccountCheckResult(AccountOutcome.VALID, OTHER_HOLDER_NAME)
        name = " ".join(check.name.upper().split())
        if ending == "4444":
            first, _, rest = name.partition(" ")
            name = f"{first[:1]} {rest}".strip() if rest else name
        return AccountCheckResult(AccountOutcome.VALID, name)

    async def aclose(self) -> None:
        return None
