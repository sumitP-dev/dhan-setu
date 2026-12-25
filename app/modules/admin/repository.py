import re
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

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
from app.modules.admin.models import AdminAuditLog
from app.modules.bbps.models import BillFetch, BillPayment
from app.modules.beneficiaries.models import Beneficiary, BeneficiaryTransfer
from app.modules.cards.models import Card
from app.modules.kyc.models import KycEvent
from app.modules.payments.models import Payment, PaymentEvent
from app.modules.users.models import User

_DIGITS = re.compile(r"\D")
_PHONE_QUERY = re.compile(r"[+\d\s-]+")
MIN_PHONE_DIGITS = 4
LAST4_LENGTH = 4
_GATEWAY_ID = re.compile(r"(order|pay)_[A-Za-z0-9]{8,40}")
# An account number, bill number or BBPS reference: one word of letters and digits.
_BILL_WORD = re.compile(r"[A-Za-z0-9]{4,40}")
_IFSC = re.compile(r"[A-Za-z]{4}0[A-Za-z0-9]{6}")
_LAST4 = re.compile(r"\d{4}")
# A bank reference (UTR): one word of letters and digits.
_UTR = re.compile(r"[A-Za-z0-9]{8,32}")


def _like(text: str) -> str:
    """A LIKE pattern matching `text` anywhere, with its own % and _ taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _user_search(query: str) -> ColumnElement[bool]:
    """Phone numbers when the query looks like one (at least 4 digits), else name or email."""
    text = query.strip()
    digits = _DIGITS.sub("", text)
    if _PHONE_QUERY.fullmatch(text) and len(digits) >= MIN_PHONE_DIGITS:
        return User.phone.like(_like(digits), escape="\\")
    pattern = _like(text.lower())
    return or_(
        func.lower(User.full_name).like(pattern, escape="\\"),
        User.email.like(pattern, escape="\\"),
    )


def _payment_search(query: str) -> ColumnElement[bool]:
    """A payment by its own id, the gateway's order/payment id or the payer's UPI ID,
    else by its owner. A UPI ID looks like an email, so "a@b" matches either."""
    text = query.strip()
    if _GATEWAY_ID.fullmatch(text):
        return or_(Payment.gateway_order_id == text, Payment.gateway_payment_id == text)
    try:
        return Payment.id == uuid.UUID(text)
    except ValueError:
        pass
    if "@" in text:
        # The whole UPI ID, not a part of it: the handle alone (@okhdfcbank) matches crowds.
        return or_(func.lower(Payment.payer_vpa) == text.lower(), _user_search(text))
    return _user_search(text)


def _bill_payment_search(query: str) -> ColumnElement[bool]:
    """A bill payment by its own id or its payment's id; else by the BBPS reference, bill
    number or account details, the biller's name, or the payer."""
    text = query.strip()
    try:
        wanted = uuid.UUID(text)
    except ValueError:
        pass
    else:
        return or_(BillPayment.id == wanted, BillPayment.payment_id == wanted)
    matches = [
        _user_search(text),
        func.lower(BillPayment.biller_name).like(_like(text.lower()), escape="\\"),
    ]
    if _BILL_WORD.fullmatch(text):
        params = cast(BillPayment.params, String)
        matches += [
            BillPayment.bbps_txn_ref == text.upper(),
            BillPayment.bill_number == text,
            # A whole account value, e.g. {"account_id": "1234567890"}.
            params.like(f'%"{text}"%'),
            params.like(f'%"{text.upper()}"%'),
        ]
    return or_(*matches)


def needs_attention() -> ColumnElement[bool]:
    """Bill payments someone should look at: still waiting for the biller's answer, or
    refused by the biller while the user's money hasn't been given back yet."""
    return or_(
        BillPayment.status == BillPaymentStatus.PROCESSING,
        and_(
            BillPayment.status == BillPaymentStatus.FAILED,
            Payment.status == PaymentStatus.SUCCESS,
        ),
    )


def _bank_account_search(
    query: str,
    *,
    ifsc: InstrumentedAttribute[str],
    last4: InstrumentedAttribute[str],
    names: list[Any],
) -> list[ColumnElement[bool]]:
    """Matches shared by beneficiaries and transfers: an IFSC, the account's last 4
    digits (or a phone number), a name, or the owner."""
    text = query.strip()
    if _IFSC.fullmatch(text):
        return [ifsc == text.upper()]
    pattern = _like(text.lower())
    matches = [_user_search(text), *(func.lower(name).like(pattern, escape="\\") for name in names)]
    if _LAST4.fullmatch(text):
        matches.append(last4 == text)
    return matches


def _beneficiary_search(query: str) -> ColumnElement[bool]:
    """A beneficiary by its id, else by IFSC, last 4 digits, name, bank or owner."""
    try:
        return Beneficiary.id == uuid.UUID(query.strip())
    except ValueError:
        pass
    return or_(
        *_bank_account_search(
            query,
            ifsc=Beneficiary.ifsc,
            last4=Beneficiary.account_last4,
            names=[
                Beneficiary.name,
                Beneficiary.nickname,
                Beneficiary.registered_name,
                Beneficiary.bank_name,
            ],
        )
    )


def _transfer_search(query: str) -> ColumnElement[bool]:
    """A transfer by its id, its payment's or its beneficiary's id, or the bank's
    reference (UTR); else by IFSC, last 4 digits, the beneficiary's name or the payer."""
    text = query.strip()
    try:
        wanted = uuid.UUID(text)
    except ValueError:
        pass
    else:
        return or_(
            BeneficiaryTransfer.id == wanted,
            BeneficiaryTransfer.payment_id == wanted,
            BeneficiaryTransfer.beneficiary_id == wanted,
        )
    matches = _bank_account_search(
        text,
        ifsc=BeneficiaryTransfer.ifsc,
        last4=BeneficiaryTransfer.account_last4,
        names=[BeneficiaryTransfer.beneficiary_name],
    )
    if _UTR.fullmatch(text) and not _IFSC.fullmatch(text):
        matches.append(BeneficiaryTransfer.utr == text.upper())
    return or_(*matches)


def transfer_needs_attention() -> ColumnElement[bool]:
    """Transfers someone should look at: paid but not taken further, waiting for the
    beneficiary's bank, or refused by the bank while the user's money hasn't been given
    back yet."""
    return or_(
        BeneficiaryTransfer.status == TransferStatus.PROCESSING,
        and_(
            BeneficiaryTransfer.status.in_(
                (TransferStatus.AWAITING_PAYMENT, TransferStatus.FAILED)
            ),
            Payment.status == PaymentStatus.SUCCESS,
        ),
    )


BillPaymentRow = tuple[BillPayment, Payment, Card | None, User]
TransferRow = tuple[BeneficiaryTransfer, Payment, Card | None, User]
# A payment, its card and owner, and what it paid for (a bill or a transfer), if anything.
PaymentRow = tuple[Payment, Card | None, User, uuid.UUID | None, uuid.UUID | None]


class AdminRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---- Users

    def _active_cards(self) -> Select[uuid.UUID, int]:
        return (
            select(Card.user_id, func.count().label("active_cards"))
            .where(Card.status == CardStatus.ACTIVE)
            .group_by(Card.user_id)
        )

    async def list_users(
        self,
        *,
        query: str | None,
        kyc_status: KycStatus | None,
        status: UserStatus | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[User, int]], int]:
        """Newest sign-ups first, with each user's number of active cards."""
        conditions: list[ColumnElement[bool]] = []
        if query:
            conditions.append(_user_search(query))
        if kyc_status is not None:
            conditions.append(User.kyc_status == kyc_status)
        if status is not None:
            conditions.append(User.status == status)

        cards = self._active_cards().subquery()
        result = await self._session.execute(
            select(User, func.coalesce(cards.c.active_cards, 0))
            .outerjoin(cards, cards.c.user_id == User.id)
            .where(*conditions)
            .order_by(User.created_at.desc(), User.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count()).select_from(User).where(*conditions)
        )
        return [(row[0], int(row[1])) for row in result.all()], total or 0

    async def get_user(self, user_id: uuid.UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def user_cards(self, user_id: uuid.UUID) -> list[Card]:
        result = await self._session.scalars(
            select(Card)
            .where(Card.user_id == user_id)
            .order_by((Card.status == CardStatus.ACTIVE).desc(), Card.created_at.desc())
        )
        return list(result)

    async def latest_kyc_event(
        self, user_id: uuid.UUID, statuses: tuple[KycStatus, ...]
    ) -> tuple[KycEvent, str | None] | None:
        """The newest event moving to one of `statuses`, with the deciding admin's name."""
        actor = aliased(User)
        row = (
            await self._session.execute(
                select(KycEvent, actor.full_name)
                .outerjoin(actor, actor.id == KycEvent.actor_id)
                .where(KycEvent.user_id == user_id, KycEvent.to_status.in_(statuses))
                .order_by(KycEvent.created_at.desc(), KycEvent.id.desc())
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row else None

    # ---- Cards

    async def list_cards(
        self,
        *,
        query: str | None,
        status: CardStatus | None,
        network: CardNetwork | None,
        card_type: CardType | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[Card, User]], int]:
        """Newest cards first, each with its owner."""
        conditions: list[ColumnElement[bool]] = []
        if query:
            text = query.strip()
            if text.isdigit() and len(text) == LAST4_LENGTH:
                conditions.append(or_(Card.last4 == text, _user_search(text)))
            else:
                conditions.append(_user_search(text))
        if status is not None:
            conditions.append(Card.status == status)
        if network is not None:
            conditions.append(Card.network == network)
        if card_type is not None:
            conditions.append(Card.card_type == card_type)

        base = select(Card, User).join(User, User.id == Card.user_id).where(*conditions)
        result = await self._session.execute(
            base.order_by(Card.created_at.desc(), Card.id).limit(limit).offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(Card)
            .join(User, User.id == Card.user_id)
            .where(*conditions)
        )
        return [(row[0], row[1]) for row in result.all()], total or 0

    # ---- Payments

    async def list_payments(
        self,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: PaymentStatus | None,
        method: PaymentMethod | None,
        limit: int,
        offset: int,
    ) -> tuple[list[PaymentRow], int]:
        """Newest payments first, each with its card, owner and the bill or transfer it
        paid for."""
        conditions: list[ColumnElement[bool]] = []
        if user_id is not None:
            conditions.append(Payment.user_id == user_id)
        if query:
            conditions.append(_payment_search(query))
        if status is not None:
            conditions.append(Payment.status == status)
        if method is not None:
            conditions.append(Payment.method == method)

        result = await self._session.execute(
            self._payments()
            .where(*conditions)
            .order_by(Payment.created_at.desc(), Payment.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(Payment)
            .join(User, User.id == Payment.user_id)
            .where(*conditions)
        )
        return [(row[0], row[1], row[2], row[3], row[4]) for row in result.all()], total or 0

    @staticmethod
    def _payments() -> Select[Payment, Card, User, uuid.UUID, uuid.UUID]:
        return (
            select(Payment, Card, User, BillPayment.id, BeneficiaryTransfer.id)
            .join(User, User.id == Payment.user_id)
            .outerjoin(Card, Card.id == Payment.card_id)
            .outerjoin(BillPayment, BillPayment.payment_id == Payment.id)
            .outerjoin(BeneficiaryTransfer, BeneficiaryTransfer.payment_id == Payment.id)
        )

    async def get_payment(self, payment_id: uuid.UUID) -> PaymentRow | None:
        row = (
            await self._session.execute(self._payments().where(Payment.id == payment_id))
        ).first()
        return (row[0], row[1], row[2], row[3], row[4]) if row else None

    async def payment_events(self, payment_id: uuid.UUID) -> list[PaymentEvent]:
        result = await self._session.scalars(
            select(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
            .order_by(PaymentEvent.created_at, PaymentEvent.id)
        )
        return list(result)

    # ---- Bill payments

    @staticmethod
    def _bill_payments() -> Select[BillPayment, Payment, Card, User]:
        return (
            select(BillPayment, Payment, Card, User)
            .join(Payment, Payment.id == BillPayment.payment_id)
            .join(User, User.id == BillPayment.user_id)
            .outerjoin(Card, Card.id == Payment.card_id)
        )

    async def list_bill_payments(
        self,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: BillPaymentStatus | None,
        category: BillCategory | None,
        attention: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[BillPaymentRow], int]:
        """Newest bill payments first, each with its payment, card and owner."""
        conditions: list[ColumnElement[bool]] = []
        if user_id is not None:
            conditions.append(BillPayment.user_id == user_id)
        if query:
            conditions.append(_bill_payment_search(query))
        if status is not None:
            conditions.append(BillPayment.status == status)
        if category is not None:
            conditions.append(BillPayment.category == category)
        if attention:
            conditions.append(needs_attention())

        result = await self._session.execute(
            self._bill_payments()
            .where(*conditions)
            .order_by(BillPayment.created_at.desc(), BillPayment.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(BillPayment)
            .join(Payment, Payment.id == BillPayment.payment_id)
            .join(User, User.id == BillPayment.user_id)
            .where(*conditions)
        )
        return [(row[0], row[1], row[2], row[3]) for row in result.all()], total or 0

    async def get_bill_payment(self, bill_payment_id: uuid.UUID) -> BillPaymentRow | None:
        row = (
            await self._session.execute(
                self._bill_payments().where(BillPayment.id == bill_payment_id)
            )
        ).first()
        return (row[0], row[1], row[2], row[3]) if row else None

    async def get_bill_fetch(self, fetch_id: uuid.UUID) -> BillFetch | None:
        return await self._session.get(BillFetch, fetch_id)

    # ---- Beneficiaries and bank transfers

    async def list_beneficiaries(
        self,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        status: BeneficiaryStatus | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[Beneficiary, User, int]], int]:
        """Newest beneficiaries first, each with its owner and how many transfers it had."""
        conditions: list[ColumnElement[bool]] = []
        if user_id is not None:
            conditions.append(Beneficiary.user_id == user_id)
        if query:
            conditions.append(_beneficiary_search(query))
        if status is not None:
            conditions.append(Beneficiary.status == status)

        counts = (
            select(BeneficiaryTransfer.beneficiary_id, func.count().label("transfers"))
            .group_by(BeneficiaryTransfer.beneficiary_id)
            .subquery()
        )
        result = await self._session.execute(
            select(Beneficiary, User, func.coalesce(counts.c.transfers, 0))
            .join(User, User.id == Beneficiary.user_id)
            .outerjoin(counts, counts.c.beneficiary_id == Beneficiary.id)
            .where(*conditions)
            .order_by(Beneficiary.created_at.desc(), Beneficiary.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(Beneficiary)
            .join(User, User.id == Beneficiary.user_id)
            .where(*conditions)
        )
        return [(row[0], row[1], int(row[2])) for row in result.all()], total or 0

    async def get_beneficiary(self, beneficiary_id: uuid.UUID) -> Beneficiary | None:
        return await self._session.get(Beneficiary, beneficiary_id)

    @staticmethod
    def _transfers() -> Select[BeneficiaryTransfer, Payment, Card, User]:
        return (
            select(BeneficiaryTransfer, Payment, Card, User)
            .join(Payment, Payment.id == BeneficiaryTransfer.payment_id)
            .join(User, User.id == BeneficiaryTransfer.user_id)
            .outerjoin(Card, Card.id == Payment.card_id)
        )

    async def list_transfers(
        self,
        *,
        query: str | None,
        user_id: uuid.UUID | None,
        beneficiary_id: uuid.UUID | None,
        status: TransferStatus | None,
        attention: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[TransferRow], int]:
        """Newest transfers first, each with its payment, card and owner."""
        conditions: list[ColumnElement[bool]] = []
        if user_id is not None:
            conditions.append(BeneficiaryTransfer.user_id == user_id)
        if beneficiary_id is not None:
            conditions.append(BeneficiaryTransfer.beneficiary_id == beneficiary_id)
        if query:
            conditions.append(_transfer_search(query))
        if status is not None:
            conditions.append(BeneficiaryTransfer.status == status)
        if attention:
            conditions.append(transfer_needs_attention())

        result = await self._session.execute(
            self._transfers()
            .where(*conditions)
            .order_by(BeneficiaryTransfer.created_at.desc(), BeneficiaryTransfer.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(BeneficiaryTransfer)
            .join(Payment, Payment.id == BeneficiaryTransfer.payment_id)
            .join(User, User.id == BeneficiaryTransfer.user_id)
            .where(*conditions)
        )
        return [(row[0], row[1], row[2], row[3]) for row in result.all()], total or 0

    async def get_transfer(self, transfer_id: uuid.UUID) -> TransferRow | None:
        row = (
            await self._session.execute(
                self._transfers().where(BeneficiaryTransfer.id == transfer_id)
            )
        ).first()
        return (row[0], row[1], row[2], row[3]) if row else None

    # ---- Audit

    def add_audit(self, log: AdminAuditLog) -> None:
        self._session.add(log)

    async def flush(self) -> None:
        await self._session.flush()


def is_expired(month: int, year: int, now: datetime) -> bool:
    """Cards work until the end of their expiry month."""
    return (year, month) < (now.year, now.month)
