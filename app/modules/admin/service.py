"""Read-only views of users and cards for the admin portal."""

import logging
import uuid

from app.common.enums import (
    CardNetwork,
    CardStatus,
    CardType,
    KycStatus,
    PaymentMethod,
    PaymentStatus,
    UserStatus,
)
from app.common.exceptions import NotFoundError
from app.core.database import utcnow
from app.modules.admin.models import AdminAuditLog
from app.modules.admin.repository import AdminRepository, is_expired
from app.modules.admin.schemas import (
    AdminCardItem,
    AdminCardOwner,
    AdminCardRead,
    AdminKycSummary,
    AdminPaymentCard,
    AdminPaymentDetail,
    AdminPaymentEvent,
    AdminPaymentItem,
    AdminUserDetail,
    AdminUserItem,
    Page,
)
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


def _payment_item(payment: Payment, card: Card | None, owner: User) -> AdminPaymentItem:
    code = payment.failure_code
    return AdminPaymentItem(
        id=payment.id,
        status=payment.status,
        amount_paise=payment.amount_paise,
        currency=payment.currency,
        method=payment.method,
        description=payment.description,
        card=AdminPaymentCard(
            id=card.id,
            last4=card.last4,
            network=card.network,
            card_type=card.card_type,
            issuer=card.issuer,
        )
        if card
        else None,
        payer_vpa=payment.payer_vpa,
        failure_code=code,
        failure_message=PAYMENT_FAILURE_MESSAGES.get(code) if code else None,
        refund_status=payment.refund_status,
        gateway_order_id=payment.gateway_order_id,
        gateway_payment_id=payment.gateway_payment_id,
        created_at=payment.created_at,
        paid_at=payment.paid_at,
        owner=_owner(owner),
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
            items=[_payment_item(*row) for row in rows], total=total, limit=limit, offset=offset
        )

    async def payment(self, admin: User, payment_id: uuid.UUID) -> AdminPaymentDetail:
        row = await self._repository.get_payment(payment_id)
        if row is None:
            raise NotFoundError("Payment not found", code="payment_not_found")
        payment, card, owner = row
        await self._audit(admin, "view_payment", target_user_id=owner.id, detail=str(payment.id))
        events = await self._repository.payment_events(payment.id)
        return AdminPaymentDetail(
            **_payment_item(payment, card, owner).model_dump(),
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
