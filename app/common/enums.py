from enum import StrEnum


class Currency(StrEnum):
    INR = "INR"


class PaymentMethod(StrEnum):
    CARD = "card"
    UPI = "upi"
    BBPS = "bbps"


class PaymentStatus(StrEnum):
    CREATED = "created"
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    REFUNDED = "refunded"


class BillCategory(StrEnum):
    ELECTRICITY = "electricity"
    MOBILE_POSTPAID = "mobile_postpaid"
    BROADBAND = "broadband"
    DTH = "dth"
    GAS = "gas"
    WATER = "water"


class BillPaymentStatus(StrEnum):
    AWAITING_PAYMENT = "awaiting_payment"  # checkout not completed yet
    PROCESSING = "processing"  # paid; the biller hasn't confirmed yet
    SUCCESS = "success"  # the biller confirmed
    FAILED = "failed"  # failure_code says why; money taken is refunded


class CardNetwork(StrEnum):
    VISA = "visa"
    MASTERCARD = "mastercard"
    RUPAY = "rupay"
    AMEX = "amex"
    DINERS = "diners"
    MAESTRO = "maestro"
    JCB = "jcb"
    UNKNOWN = "unknown"


class CardType(StrEnum):
    CREDIT = "credit"
    DEBIT = "debit"
    PREPAID = "prepaid"
    UNKNOWN = "unknown"


class UserRole(StrEnum):
    CUSTOMER = "customer"
    MERCHANT = "merchant"
    ADMIN = "admin"


class UserStatus(StrEnum):
    PENDING_VERIFICATION = "pending_verification"  # registered, mobile not verified yet
    ACTIVE = "active"
    BLOCKED = "blocked"


class KycStatus(StrEnum):
    NOT_SUBMITTED = "not_submitted"  # not started, or skipped for later
    IN_PROGRESS = "in_progress"  # documents fetched, not submitted yet
    PENDING_REVIEW = "pending_review"  # submitted, waiting for an admin
    VERIFIED = "verified"
    REJECTED = "rejected"  # can try again


class OtpPurpose(StrEnum):
    VERIFY_PHONE = "verify_phone"
    LOGIN = "login"
    ADMIN_LOGIN = "admin_login"  # second step of admin portal sign-in
    RESET_PASSWORD = "reset_password"  # noqa: S105  (reserved; no endpoint uses it yet)


class CardStatus(StrEnum):
    ACTIVE = "active"
    REMOVED = "removed"


class CardVerificationStatus(StrEnum):
    CREATED = "created"  # ₹1 order made, waiting for the user to pay
    CHARGED = "charged"  # ₹1 taken, card not saved yet (gateway hiccup); completing again resumes
    VERIFIED = "verified"
    FAILED = "failed"


class RefundStatus(StrEnum):
    PENDING = "pending"  # not confirmed yet; bills: retried by the sweep or an admin
    REQUESTED = "requested"  # the gateway accepted it and is processing
    PROCESSED = "processed"
    FAILED = "failed"


class WebhookEventStatus(StrEnum):
    PROCESSED = "processed"
    IGNORED = "ignored"  # an event type or order we don't handle
    FAILED = "failed"  # signed, but unusable (bad payload, doesn't match our records)


class SupportCategory(StrEnum):
    PAYMENT = "payment"
    BILL_PAYMENT = "bill_payment"
    CARD = "card"
    KYC = "kyc"
    ACCOUNT = "account"
    OTHER = "other"


class SupportTicketStatus(StrEnum):
    OPEN = "open"  # waiting for support
    WAITING_ON_CUSTOMER = "waiting_on_customer"  # support replied
    RESOLVED = "resolved"  # a new customer message opens it again


class SupportHandler(StrEnum):
    AI = "ai"  # the AI assistant answers
    HUMAN = "human"  # in the admin inbox


class SupportSender(StrEnum):
    CUSTOMER = "customer"
    AGENT = "agent"  # an admin
    AI = "ai"  # the AI assistant
    SYSTEM = "system"  # status notes, e.g. "marked as resolved"


class BankVerificationStatus(StrEnum):
    VERIFIED = "verified"  # the account exists and the name matches the bank's records
    FAILED = "failed"  # see failure_code


class NameMatch(StrEnum):
    EXACT = "exact"  # same words, in any order
    PARTIAL = "partial"  # e.g. initials ("A Verma" for "Asha Verma")


class BeneficiaryStatus(StrEnum):
    ACTIVE = "active"
    REMOVED = "removed"  # deleted by the user; kept for past payments


class TransferStatus(StrEnum):
    AWAITING_PAYMENT = "awaiting_payment"  # checkout not completed yet
    PROCESSING = "processing"  # paid; the payout to the bank isn't confirmed yet
    SUCCESS = "success"  # the beneficiary's bank credited the account (utr)
    FAILED = "failed"  # failure_code says why; money taken is refunded
