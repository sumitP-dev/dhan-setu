import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Response, status

from app.common.schemas import error_responses
from app.modules.beneficiaries.dependencies import BeneficiaryServiceDep
from app.modules.beneficiaries.models import BankAccountVerification
from app.modules.beneficiaries.schemas import (
    BankVerificationCreate,
    BankVerificationRead,
    BeneficiaryCreate,
    BeneficiaryRead,
    IfscRead,
)
from app.modules.beneficiaries.service import FAILURE_MESSAGES
from app.modules.kyc.dependencies import VerifiedUser

router = APIRouter(
    prefix="/beneficiaries",
    tags=["beneficiaries"],
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)

# Loose on purpose: a malformed IFSC gets the same 404 as an unknown one.
IfscPath = Annotated[str, Path(min_length=1, max_length=20)]


def _verification_read(verification: BankAccountVerification) -> BankVerificationRead:
    code = verification.failure_code
    return BankVerificationRead(
        id=verification.id,
        status=verification.status,
        failure_code=code,
        failure_message=FAILURE_MESSAGES.get(code) if code else None,
        name=verification.name,
        registered_name=verification.registered_name,
        name_match=verification.name_match,
        ifsc=verification.ifsc,
        bank_name=verification.bank_name,
        branch=verification.branch,
        account_last4=verification.account_last4,
        expires_at=verification.expires_at,
        created_at=verification.created_at,
    )


@router.get(
    "/ifsc/{ifsc}",
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)
async def lookup_ifsc(
    ifsc: IfscPath, user: VerifiedUser, service: BeneficiaryServiceDep
) -> IfscRead:
    """The bank and branch for an IFSC, to show while the user fills in the form."""
    return IfscRead.model_validate(await service.lookup_ifsc(user, ifsc))


@router.post(
    "/verifications",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)
async def verify_bank_account(
    body: BankVerificationCreate, user: VerifiedUser, service: BeneficiaryServiceDep
) -> BankVerificationRead:
    """Checks the account with the bank. A failed check is a 201 too, with status failed
    and failure_code: bank_account_not_found, bank_account_invalid or name_mismatch."""
    verification = await service.verify_account(
        user, name=body.name, account_number=body.account_number, ifsc=body.ifsc
    )
    return _verification_read(verification)


@router.get(
    "/verifications/{verification_id}",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def get_bank_verification(
    verification_id: uuid.UUID, user: VerifiedUser, service: BeneficiaryServiceDep
) -> BankVerificationRead:
    return _verification_read(await service.get_verification(user, verification_id))


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)
async def save_beneficiary(
    body: BeneficiaryCreate,
    user: VerifiedUser,
    service: BeneficiaryServiceDep,
    response: Response,
) -> BeneficiaryRead:
    """Saves a passed check. If the account is already saved, returns it with 200."""
    saved = await service.save(user, verification_id=body.verification_id, nickname=body.nickname)
    if not saved.created:
        response.status_code = status.HTTP_200_OK
    return BeneficiaryRead.model_validate(saved.beneficiary)


@router.get("")
async def list_beneficiaries(
    user: VerifiedUser, service: BeneficiaryServiceDep
) -> list[BeneficiaryRead]:
    """Saved beneficiaries, newest first."""
    return [BeneficiaryRead.model_validate(b) for b in await service.list_beneficiaries(user)]


@router.get(
    "/{beneficiary_id}",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def get_beneficiary(
    beneficiary_id: uuid.UUID, user: VerifiedUser, service: BeneficiaryServiceDep
) -> BeneficiaryRead:
    return BeneficiaryRead.model_validate(await service.get(user, beneficiary_id))


@router.delete(
    "/{beneficiary_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def remove_beneficiary(
    beneficiary_id: uuid.UUID, user: VerifiedUser, service: BeneficiaryServiceDep
) -> Response:
    await service.remove(user, beneficiary_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
