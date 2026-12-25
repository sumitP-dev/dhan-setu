"""Views of users, cards, payments, bill payments, beneficiaries and bank transfers for
the admin portal. The only change an admin can make here is asking for a bill payment or
a transfer to be checked again."""

import logging
import uuid

from app.common.enums import (
    BeneficiaryStatus,
    BillCategory,
    BillPaymentStatus,
    CardNetwork,
    CardStatus,
    CardType,
    KycStatus,
    PaymentMethod,
    PaymentStatus,
    TransferStatus,
    UserStatus,
)
from app.common.exceptions import NotFoundError
from app.core.database import utcnow
from app.modules.admin.models import AdminAuditLog
from app.modules.admin.repository import (
    AdminRepository,
    BillPaymentRow,
    PaymentRow,
    TransferRow,
    is_expired,
)
from app.modules.admin.schemas import (
    AdminBeneficiaryItem,
    AdminBeneficiaryRead,
    AdminBillPaymentDetail,
    AdminBillPaymentItem,
    AdminBillPaymentPayment,
    AdminCardItem,
    AdminCardOwner,
    AdminCardRead,
    AdminFetchedBill,
    AdminKycSummary,
    AdminPaymentCard,
    AdminPaymentDetail,
    AdminPaymentEvent,
    AdminPaymentItem,
    AdminTransferDetail,
    AdminTransferItem,
    AdminUserDetail,
    AdminUserItem,
    Page,
)
from app.modules.bbps.models import BillFetch
from app.modules.bbps.service import BILL_FAILURE_MESSAGES, BbpsService
from app.modules.beneficiaries.models import Beneficiary
from app.modules.beneficiaries.transfers import TRANSFER_FAILURE_MESSAGES, TransferService
from app.modules.cards.models import Card
from app.modules.payments.models import Payment
from app.modules.payments.service import PAYMENT_FAILURE_MESSAGES
from app.modules.users.models import User

logger = logging.getLogger(__name__)

_DECISIONS = (KycStatus.VERIFIED, KycStatus.REJECTED)


def _card(card: Card) -> AdminCardRead:
    return AdminCardRead(
        id=card.id,
        last4=card.last4,
        network=card.network,
        card_type=card.card_type,
        issuer=card.issuer,
        expiry_month=card.expiry_month,
        expiry_year=card.expiry_year,
        expired=is_expired(card.expiry_month, card.expiry_year, utcnow()),
        is_default=card.is_default and card.status is CardStatus.ACTIVE,
        status=card.status,
        created_at=card.created_at,
        removed_at=card.removed_at,
    )


def _owner(user: User) -> AdminCardOwner:
    return AdminCardOwner(
        id=user.id, full_name=user.full_name, phone=user.phone, kyc_status=user.kyc_status
    )


def _payment_card(card: Card | None) -> AdminPaymentCard | None:
    if card is None:
        return None
    return AdminPaymentCard(
        id=card.id,
        last4=card.last4,
        network=card.network,
        card_type=card.card_type,
        issuer=card.issuer,
    )


def _payment_item(row: PaymentRow) -> AdminPaymentItem:
    payment, card, owner, bill_payment_id, transfer_id = row
    code = payment.failure_code
    return AdminPaymentItem(
        id=payment.id,
        status=payment.status,
        amount_paise=payment.amount_paise,
        currency=payment.currency,
        method=payment.method,
        description=payment.description,
        card=_payment_card(card),
        payer_vpa=payment.payer_vpa,
        failure_code=code,
        failure_message=PAYMENT_FAILURE_MESSAGES.get(code) if code else None,
        refund_status=payment.refund_status,
        gateway_order_id=payment.gateway_order_id,
        gateway_payment_id=payment.gateway_payment_id,
        created_at=payment.created_at,
        paid_at=payment.paid_at,
        owner=_owner(owner),
        bill_payment_id=bill_payment_id,
        transfer_id=transfer_id,
    )


def _linked_payment(payment: Payment, card: Card | None) -> AdminBillPaymentPayment:
    return AdminBillPaymentPayment(
        id=payment.id,
        status=payment.status,
        method=payment.method,
        card=_payment_card(card),
        payer_vpa=payment.payer_vpa,
        failure_code=payment.failure_code,
        refund_status=payment.refund_status,
        gateway_order_id=payment.gateway_order_id,
        gateway_payment_id=payment.gateway_payment_id,
        gateway_refund_id=payment.gateway_refund_id,
        paid_at=payment.paid_at,
    )


def _bill_payment_item(row: BillPaymentRow) -> AdminBillPaymentItem:
    bill, payment, card, owner = row
    code = bill.failure_code
    return AdminBillPaymentItem(
        id=bill.id,
        status=bill.status,
        biller_id=bill.biller_id,
        biller_name=bill.biller_name,
        category=bill.category,
        params=dict(bill.params),
        customer_name=bill.customer_name,
        bill_number=bill.bill_number,
        due_date=bill.due_date,
        amount_paise=bill.amount_paise,
        bbps_txn_ref=bill.bbps_txn_ref,
        failure_code=code,
        failure_message=BILL_FAILURE_MESSAGES.get(code) if code else None,
        needs_attention=bill.status is BillPaymentStatus.PROCESSING
        or (bill.status is BillPaymentStatus.FAILED and payment.status is PaymentStatus.SUCCESS),
        created_at=bill.created_at,
        completed_at=bill.completed_at,
        payment=_linked_payment(payment, card),
        owner=_owner(owner),
    )


def _beneficiary(beneficiary: Beneficiary) -> AdminBeneficiaryRead:
    return AdminBeneficiaryRead(
        id=beneficiary.id,
        name=beneficiary.name,
        nickname=beneficiary.nickname,
        registered_name=beneficiary.registered_name,
        name_match=beneficiary.name_match,
        ifsc=beneficiary.ifsc,
        bank_name=beneficiary.bank_name,
        branch=beneficiary.branch,
        account_last4=beneficiary.account_last4,
        status=beneficiary.status,
        created_at=beneficiary.created_at,
        removed_at=beneficiary.removed_at,
    )


def _transfer_item(row: TransferRow) -> AdminTransferItem:
    transfer, payment, card, owner = row
    code = transfer.failure_code
    paid = payment.status is PaymentStatus.SUCCESS
    return AdminTransferItem(
        id=transfer.id,
        status=transfer.status,
        beneficiary_id=transfer.beneficiary_id,
        beneficiary_name=transfer.beneficiary_name,
        bank_name=transfer.bank_name,
        ifsc=transfer.ifsc,
        account_last4=transfer.account_last4,
        amount_paise=transfer.amount_paise,
        note=transfer.note,
        utr=transfer.utr,
        failure_code=code,
        failure_message=TRANSFER_FAILURE_MESSAGES.get(code) if code else None,
        needs_attention=transfer.status is TransferStatus.PROCESSING
        or (paid and transfer.status in (TransferStatus.AWAITING_PAYMENT, TransferStatus.FAILED)),
        created_at=transfer.created_at,
        completed_at=transfer.completed_at,
        payment=_linked_payment(payment, card),
        owner=_owner(owner),
    )


def _fetched_bill(fetch: BillFetch) -> AdminFetchedBill:
    return AdminFetchedBill(
        id=fetch.id,
        customer_name=fetch.customer_name,
        bill_number=fetch.bill_number,
        bill_date=fetch.bill_date,
        due_date=fetch.due_date,
        amount_paise=fetch.amount_paise,
        provider_reference=fetch.provider_reference,
        fetched_at=fetch.created_at,
        expires_at=fetch.expires_at,
    )


def _user_item(user: User, active_cards: int) -> AdminUserItem:
    return AdminUserItem(
        id=user.id,
        full_name=user.full_name,
        email=user.email,
        phone=user.phone,
        role=user.role,
        status=user.status,
        kyc_status=user.kyc_status,
        active_cards=active_cards,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


class AdminConsoleService:
    def __init__(self, repository: AdminRepository) -> None:
        self._repository = repository

    async def users(
        self,
        admin: User,
        *,
        query: str | None,
        kyc_status: KycStatus | None,
        status: UserStatus | None,
        limit: int,
        offset: int,
    ) -> Page[AdminUserItem]:
        if query:
            await self._audit(admin, "search_users", detail=query)
        rows, total = await self._repository.list_users(
            query=query, kyc_status=kyc_status, status=status, limit=limit, offset=offset
        )
        return Page[AdminUserItem](
            items=[_user_item(user, cards) for user, cards in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def user(self, admin: User, user_id: uuid.UUID) -> AdminUserDetail:
        user = await self._repository.get_user(user_id)
        if user is None:
            raise NotFoundError("User not found", code="user_not_found")
        await self._audit(admin, "view_user", target_user_id=user_id)

        cards = await self._repository.user_cards(user_id)
        submitted = await self._repository.latest_kyc_event(user_id, (KycStatus.PENDING_REVIEW,))
        decided = await self._repository.latest_kyc_event(user_id, _DECISIONS)
        decision, decided_by = decided if decided else (None, None)
        rejected = decision is not None and decision.to_status is KycStatus.REJECTED
        item = _user_item(user, sum(card.status is CardStatus.ACTIVE for card in cards))
        return AdminUserDetail(
            **item.model_dump(),
            kyc=AdminKycSummary(
                status=user.kyc_status,
                submitted_at=submitted[0].created_at if submitted else None,
                decided_at=decision.created_at if decision else None,
                decided_by=decided_by,
                rejection_reason=decision.reason if decision and rejected else None,
                rejection_note=decision.note if decision and rejected else None,
            ),
            cards=[_card(card) for card in cards],
        )

    async def cards(
        self,
        admin: User,
        *,
        query: str | None,
        status: CardStatus | None,
        network: CardNetwork | None,
        card_type: CardType | None,
        limit: int,
        offset: int,
    ) -> Page[AdminCardItem]:
        if query:
            await self._audit(admin, "search_cards", detail=query)
        rows, total = await self._repository.list_cards(
            query=query,
            status=status,
            network=network,
            card_type=card_type,
            limit=limit,
            offset=offset,
        )
        items = [
            AdminCardItem(**_card(card).model_dump(), owner=_owner(owner)) for card, owner in rows
        ]
        return Page[AdminCardItem](items=items, total=total, limit=limit, offset=offset)

    async def payments(
        self,
        admin: User,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: PaymentStatus | None,
        method: PaymentMethod | None,
        limit: int,
        offset: int,
    ) -> Page[AdminPaymentItem]:
        if query:
            await self._audit(admin, "search_payments", detail=query)
        rows, total = await self._repository.list_payments(
            query=query,
            user_id=user_id,
            status=status,
            method=method,
            limit=limit,
            offset=offset,
        )
        return Page[AdminPaymentItem](
            items=[_payment_item(row) for row in rows], total=total, limit=limit, offset=offset
        )

    async def payment(self, admin: User, payment_id: uuid.UUID) -> AdminPaymentDetail:
        row = await self._repository.get_payment(payment_id)
        if row is None:
            raise NotFoundError("Payment not found", code="payment_not_found")
        payment, _, owner, _, _ = row
        await self._audit(admin, "view_payment", target_user_id=owner.id, detail=str(payment.id))
        events = await self._repository.payment_events(payment.id)
        return AdminPaymentDetail(
            **_payment_item(row).model_dump(),
            gateway_refund_id=payment.gateway_refund_id,
            updated_at=payment.updated_at,
            events=[
                AdminPaymentEvent(
                    from_status=event.from_status,
                    to_status=event.to_status,
                    reason=event.reason,
                    gateway_payment_id=event.gateway_payment_id,
                    created_at=event.created_at,
                )
                for event in events
            ],
        )

    async def bill_payments(  # noqa: PLR0913  (filters)
        self,
        admin: User,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: BillPaymentStatus | None,
        category: BillCategory | None,
        attention: bool,
        limit: int,
        offset: int,
    ) -> Page[AdminBillPaymentItem]:
        if query:
            await self._audit(admin, "search_bill_payments", detail=query)
        rows, total = await self._repository.list_bill_payments(
            query=query,
            user_id=user_id,
            status=status,
            category=category,
            attention=attention,
            limit=limit,
            offset=offset,
        )
        return Page[AdminBillPaymentItem](
            items=[_bill_payment_item(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def bill_payment(
        self, admin: User, bill_payment_id: uuid.UUID, *, audit: bool = True
    ) -> AdminBillPaymentDetail:
        row = await self._repository.get_bill_payment(bill_payment_id)
        if row is None:
            raise NotFoundError("Bill payment not found", code="bill_payment_not_found")
        bill, payment, _, owner = row
        if audit:
            await self._audit(
                admin, "view_bill_payment", target_user_id=owner.id, detail=str(bill.id)
            )
        fetch = (
            await self._repository.get_bill_fetch(bill.bill_fetch_id)
            if bill.bill_fetch_id
            else None
        )
        return AdminBillPaymentDetail(
            **_bill_payment_item(row).model_dump(),
            sent_to_biller_at=bill.sent_to_biller_at,
            updated_at=bill.updated_at,
            fetched_bill=_fetched_bill(fetch) if fetch else None,
            can_recheck=BbpsService.can_recheck(bill, payment),
        )

    async def recheck_bill_payment(
        self, admin: User, bill_payment_id: uuid.UUID, bills: BbpsService
    ) -> AdminBillPaymentDetail:
        """Check an unfinished bill payment with the gateway and the biller now."""
        row = await self._repository.get_bill_payment(bill_payment_id)
        if row is None:
            raise NotFoundError("Bill payment not found", code="bill_payment_not_found")
        await self._audit(
            admin,
            "recheck_bill_payment",
            target_user_id=row[3].id,
            detail=str(bill_payment_id),
        )
        await bills.recheck(bill_payment_id)
        return await self.bill_payment(admin, bill_payment_id, audit=False)

    # ---- Beneficiaries and bank transfers

    async def beneficiaries(
        self,
        admin: User,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: BeneficiaryStatus | None,
        limit: int,
        offset: int,
    ) -> Page[AdminBeneficiaryItem]:
        if query:
            await self._audit(admin, "search_beneficiaries", detail=query)
        rows, total = await self._repository.list_beneficiaries(
            query=query, user_id=user_id, status=status, limit=limit, offset=offset
        )
        items = [
            AdminBeneficiaryItem(
                **_beneficiary(beneficiary).model_dump(), transfers=count, owner=_owner(owner)
            )
            for beneficiary, owner, count in rows
        ]
        return Page[AdminBeneficiaryItem](items=items, total=total, limit=limit, offset=offset)

    async def transfers(  # noqa: PLR0913  (filters)
        self,
        admin: User,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        beneficiary_id: uuid.UUID | None,
        status: TransferStatus | None,
        attention: bool,
        limit: int,
        offset: int,
    ) -> Page[AdminTransferItem]:
        if query:
            await self._audit(admin, "search_transfers", detail=query)
        rows, total = await self._repository.list_transfers(
            query=query,
            user_id=user_id,
            beneficiary_id=beneficiary_id,
            status=status,
            attention=attention,
            limit=limit,
            offset=offset,
        )
        return Page[AdminTransferItem](
            items=[_transfer_item(row) for row in rows], total=total, limit=limit, offset=offset
        )

    async def transfer(
        self, admin: User, transfer_id: uuid.UUID, *, audit: bool = True
    ) -> AdminTransferDetail:
        row = await self._repository.get_transfer(transfer_id)
        if row is None:
            raise NotFoundError("Transfer not found", code="transfer_not_found")
        transfer, payment, _, owner = row
        if audit:
            await self._audit(
                admin, "view_transfer", target_user_id=owner.id, detail=str(transfer.id)
            )
        beneficiary = await self._repository.get_beneficiary(transfer.beneficiary_id)
        if beneficiary is None:  # pragma: no cover  (foreign key)
            raise NotFoundError("Transfer not found", code="transfer_not_found")
        return AdminTransferDetail(
            **_transfer_item(row).model_dump(),
            sent_at=transfer.sent_at,
            updated_at=transfer.updated_at,
            beneficiary=_beneficiary(beneficiary),
            can_recheck=TransferService.can_recheck(transfer, payment),
        )

    async def recheck_transfer(
        self, admin: User, transfer_id: uuid.UUID, transfers: TransferService
    ) -> AdminTransferDetail:
        """Check an unfinished transfer with the gateway and the bank now."""
        row = await self._repository.get_transfer(transfer_id)
        if row is None:
            raise NotFoundError("Transfer not found", code="transfer_not_found")
        await self._audit(
            admin, "recheck_transfer", target_user_id=row[3].id, detail=str(transfer_id)
        )
        await transfers.recheck(transfer_id)
        return await self.transfer(admin, transfer_id, audit=False)

    async def _audit(
        self,
        admin: User,
        action: str,
        *,
        target_user_id: uuid.UUID | None = None,
        detail: str | None = None,
    ) -> None:
        self._repository.add_audit(
            AdminAuditLog(
                admin_id=admin.id,
                action=action,
                target_user_id=target_user_id,
                detail=detail[:200] if detail else None,
            )
        )
        await self._repository.flush()
        logger.info("Admin %s: %s %s", admin.id, action, target_user_id or "")
