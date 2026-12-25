"""Beneficiaries: bank accounts a user pays.

Adding one takes two steps, like adding a card:
1. verify_account checks the account with the bank (penny drop) and records the result,
   passed or failed. Failed checks are recorded too: they count towards the daily cap.
2. save turns a passed check into a beneficiary. A check can be saved once, within
   bank_verification_valid_minutes. Saving an account that's already saved returns the
   saved one, so a retried request is harmless.

The name must match the bank's: on a mismatch the bank's name is not shown or kept, so
nobody can use this to find out whose account a number is.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from redis.asyncio import Redis

from app.common.enums import BankVerificationStatus, BeneficiaryStatus
from app.common.exceptions import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    ServiceUnavailableError,
    TooManyRequestsError,
)
from app.core.config import Settings
from app.core.database import utcnow
from app.core.encryption import FieldCipher
from app.modules.beneficiaries.ifsc import BankBranch, CachedIfscLookup, normalise_ifsc
from app.modules.beneficiaries.models import BankAccountVerification, Beneficiary
from app.modules.beneficiaries.names import compare_names
from app.modules.beneficiaries.provider import BankVerificationProvider
from app.modules.beneficiaries.provider.base import AccountCheck, AccountOutcome
from app.modules.beneficiaries.repository import BeneficiaryRepository
from app.modules.users.models import User

ACCOUNT_NOT_FOUND = "bank_account_not_found"
ACCOUNT_INVALID = "bank_account_invalid"
NAME_MISMATCH = "name_mismatch"

FAILURE_MESSAGES: dict[str, str] = {
    ACCOUNT_NOT_FOUND: (
        "The bank has no account with this number at this branch. "
        "Check the account number and IFSC."
    ),
    ACCOUNT_INVALID: "This account can't receive money. It may be closed or frozen.",
    NAME_MISMATCH: (
        "The name doesn't match the bank's records for this account. "
        "Check the name and account number."
    ),
}

_ACCOUNT_HASH_PURPOSE = "bank_account"
_IFSC_LOOKUP_WINDOW_SECONDS = 3600


class BeneficiaryNotFoundError(NotFoundError):
    code = "beneficiary_not_found"
    message = "Beneficiary not found."


class BankVerificationNotFoundError(NotFoundError):
    code = "bank_verification_not_found"
    message = "This account check wasn't found. Verify the account again."


class BeneficiariesUnavailableError(ServiceUnavailableError):
    code = "beneficiaries_unavailable"
    message = "Adding beneficiaries isn't available right now."


def _verification_context(verification_id: uuid.UUID) -> str:
    return f"bank_verification:{verification_id}:account_number"


def _beneficiary_context(beneficiary_id: uuid.UUID) -> str:
    return f"beneficiary:{beneficiary_id}:account_number"


def decrypt_account_number(cipher: FieldCipher, beneficiary: Beneficiary) -> str:
    """The full account number, for paying out (never sent to the app)."""
    return cipher.decrypt(
        beneficiary.account_number_encrypted, context=_beneficiary_context(beneficiary.id)
    )


@dataclass(frozen=True, slots=True)
class SavedBeneficiary:
    beneficiary: Beneficiary
    created: bool


class BeneficiaryService:
    def __init__(
        self,
        *,
        repository: BeneficiaryRepository,
        provider: BankVerificationProvider,
        ifsc: CachedIfscLookup,
        cipher: FieldCipher | None,
        redis: Redis,
        settings: Settings,
    ) -> None:
        self._rows = repository
        self._provider = provider
        self._ifsc = ifsc
        self._cipher = cipher
        self._redis = redis
        self._settings = settings

    def _require_cipher(self) -> FieldCipher:
        if self._cipher is None:
            raise BeneficiariesUnavailableError
        return self._cipher

    # ---- IFSC

    async def lookup_ifsc(self, user: User, ifsc: str) -> BankBranch:
        key = f"ifsc_lookups:{user.id}"
        count = await self._redis.incr(key)
        await self._redis.expire(key, _IFSC_LOOKUP_WINDOW_SECONDS, nx=True)
        if count > self._settings.ifsc_lookups_per_hour:
            raise TooManyRequestsError(
                "Too many IFSC lookups. Try again in a little while.",
                code="ifsc_lookup_rate_limited",
                retry_after_seconds=max(await self._redis.ttl(key), 1),
            )
        return await self._ifsc.lookup(normalise_ifsc(ifsc))

    # ---- Checking an account

    async def _ensure_room(self, user: User) -> None:
        if await self._rows.count_active(user.id) >= self._settings.max_beneficiaries_per_user:
            raise InvalidInputError(
                "You've saved as many beneficiaries as you can. Remove one to add another.",
                code="too_many_beneficiaries",
            )

    async def verify_account(
        self, user: User, *, name: str, account_number: str, ifsc: str
    ) -> BankAccountVerification:
        cipher = self._require_cipher()
        await self._ensure_room(user)
        since = utcnow() - timedelta(days=1)
        if await self._rows.count_verifications_since(user.id, since) >= (
            self._settings.bank_verifications_per_day
        ):
            raise TooManyRequestsError(
                "You've checked too many accounts today. Try again tomorrow.",
                code="bank_verification_rate_limited",
                retry_after_seconds=int(timedelta(hours=1).total_seconds()),
            )
        branch = await self._ifsc.lookup(normalise_ifsc(ifsc))
        if not branch.takes_transfers:
            raise InvalidInputError(
                "This branch doesn't take IMPS or NEFT transfers. Use another account.",
                code="ifsc_no_transfers",
            )

        verification_id = uuid.uuid4()
        # Raises (503) when the bank didn't answer: nothing is recorded, nothing is charged.
        result = await self._provider.verify_account(
            AccountCheck(
                account_number=account_number,
                ifsc=branch.ifsc,
                name=name,
                reference=verification_id.hex,
            )
        )
        status = BankVerificationStatus.FAILED
        failure_code: str | None = None
        registered_name: str | None = None
        match = None
        if result.outcome is AccountOutcome.NOT_FOUND:
            failure_code = ACCOUNT_NOT_FOUND
        elif result.outcome is AccountOutcome.INVALID:
            failure_code = ACCOUNT_INVALID
        else:
            match = compare_names(name, result.registered_name or "")
            if match is None:
                failure_code = NAME_MISMATCH
            else:
                status = BankVerificationStatus.VERIFIED
                registered_name = (result.registered_name or "")[:100]

        verification = BankAccountVerification(
            id=verification_id,
            user_id=user.id,
            name=name,
            ifsc=branch.ifsc,
            bank_name=branch.bank_name,
            branch=branch.branch,
            account_number_encrypted=cipher.encrypt(
                account_number, context=_verification_context(verification_id)
            ),
            account_last4=account_number[-4:],
            account_hash=self._account_hash(cipher, branch.bank_code, account_number),
            status=status,
            failure_code=failure_code,
            registered_name=registered_name,
            name_match=match,
            expires_at=utcnow() + timedelta(minutes=self._settings.bank_verification_valid_minutes),
        )
        self._rows.add(verification)
        await self._rows.flush()
        return verification

    @staticmethod
    def _account_hash(cipher: FieldCipher, bank_code: str, account_number: str) -> str:
        # Bank + account number: the same account seen through two branches' IFSCs is
        # still one account.
        return cipher.lookup_hash(
            f"{bank_code.upper()}:{account_number}", purpose=_ACCOUNT_HASH_PURPOSE
        )

    async def get_verification(
        self, user: User, verification_id: uuid.UUID
    ) -> BankAccountVerification:
        verification = await self._rows.get_verification(user.id, verification_id)
        if verification is None:
            raise BankVerificationNotFoundError
        return verification

    # ---- Saving

    async def save(
        self, user: User, *, verification_id: uuid.UUID, nickname: str | None
    ) -> SavedBeneficiary:
        cipher = self._require_cipher()
        verification = await self._rows.get_verification(user.id, verification_id, for_update=True)
        if verification is None:
            raise BankVerificationNotFoundError
        if verification.status is not BankVerificationStatus.VERIFIED:
            raise ConflictError(
                "This account didn't pass the check, so it can't be saved.",
                code="bank_verification_failed",
            )
        existing = await self._rows.get_active_by_account(user.id, verification.account_hash)
        if existing is not None:
            if verification.used_at is None:
                verification.used_at = utcnow()
            return SavedBeneficiary(existing, created=False)
        if verification.used_at is not None:
            raise ConflictError(
                "This account check has already been used. Verify the account again.",
                code="bank_verification_used",
            )
        if verification.expires_at <= utcnow():
            raise ConflictError(
                "This account check has expired. Verify the account again.",
                code="bank_verification_expired",
            )
        await self._ensure_room(user)

        account_number = cipher.decrypt(
            verification.account_number_encrypted,
            context=_verification_context(verification.id),
        )
        beneficiary_id = uuid.uuid4()
        # A verified check always has these.
        assert verification.registered_name is not None  # noqa: S101
        assert verification.name_match is not None  # noqa: S101
        beneficiary = Beneficiary(
            id=beneficiary_id,
            user_id=user.id,
            verification_id=verification.id,
            name=verification.name,
            nickname=nickname,
            registered_name=verification.registered_name,
            name_match=verification.name_match,
            ifsc=verification.ifsc,
            bank_name=verification.bank_name,
            branch=verification.branch,
            account_number_encrypted=cipher.encrypt(
                account_number, context=_beneficiary_context(beneficiary_id)
            ),
            account_last4=verification.account_last4,
            account_hash=verification.account_hash,
            status=BeneficiaryStatus.ACTIVE,
        )
        if not await self._rows.insert_beneficiary(beneficiary):
            raced = await self._rows.get_active_by_account(user.id, verification.account_hash)
            if raced is None:  # removed in between: let the user try again
                raise ConflictError(
                    "This beneficiary changed while saving. Try again.",
                    code="beneficiary_conflict",
                )
            return SavedBeneficiary(raced, created=False)
        verification.used_at = utcnow()
        return SavedBeneficiary(beneficiary, created=True)

    # ---- Saved beneficiaries

    async def list_beneficiaries(self, user: User) -> list[Beneficiary]:
        return await self._rows.list_active(user.id)

    async def get(self, user: User, beneficiary_id: uuid.UUID) -> Beneficiary:
        beneficiary = await self._rows.get(user.id, beneficiary_id)
        if beneficiary is None:
            raise BeneficiaryNotFoundError
        return beneficiary

    async def remove(self, user: User, beneficiary_id: uuid.UUID) -> None:
        beneficiary = await self.get(user, beneficiary_id)
        beneficiary.status = BeneficiaryStatus.REMOVED
        beneficiary.removed_at = utcnow()

    def account_number(self, beneficiary: Beneficiary) -> str:
        """The full account number, for paying out (never sent to the app)."""
        return decrypt_account_number(self._require_cipher(), beneficiary)
