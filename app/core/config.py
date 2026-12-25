from functools import lru_cache
from typing import Annotated, Literal

from fastapi import Depends, Request
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.encryption import decode_master_key

MIN_JWT_SECRET_LENGTH = 32
MIN_WEBHOOK_SECRET_LENGTH = 16
RAZORPAY_TEST_KEY_PREFIX = "rzp_test_"
RAZORPAY_LIVE_KEY_PREFIX = "rzp_live_"

Environment = Literal["local", "test", "staging", "production"]
# "fake" settles payments in memory with no real money. Refused in production.
PaymentGatewayName = Literal["razorpay", "fake"]
# "none": no provider set up yet; KYC is unavailable and nobody can be verified.
KycProviderName = Literal["fake", "none"]
# "fake": test billers, no money reaches anyone (refused in production).
# "none": no provider set up yet; bill payments are unavailable.
BbpsProviderName = Literal["fake", "none"]
# "fake": magic account numbers, nobody's account is checked (refused in production).
# "none": no provider set up yet; adding beneficiaries is unavailable.
BankVerificationProviderName = Literal["fake", "none"]
# "razorpay": Razorpay's free public IFSC API (no key). "fake": a few test branches.
IfscDirectoryName = Literal["razorpay", "fake"]
# "fake": magic account numbers, no money reaches anyone (refused in production).
# "none": no payout provider set up yet; paying beneficiaries is unavailable.
PayoutProviderName = Literal["fake", "none"]


class Settings(BaseSettings):
    """App settings, read from environment variables and the .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Dhan Setu API"
    environment: Environment = "local"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"

    # Browser origins allowed to call the API (e.g. a future web dashboard). The mobile
    # app is not a browser and does not need CORS. Empty list = CORS disabled.
    cors_origins: list[str] = []

    # Required, no defaults: connection URLs can hold credentials, so they come only
    # from the environment. SecretStr keeps them out of logs and reprs.
    database_url: SecretStr
    database_echo: bool = False
    redis_url: SecretStr

    # Auth
    jwt_secret_key: SecretStr
    access_token_ttl_minutes: int = Field(default=15, gt=0)
    refresh_token_ttl_days: int = Field(default=7, gt=0)
    # Each +1 doubles hashing time. 12 is ~0.25s; tests lower it to 4 for speed.
    bcrypt_rounds: int = Field(default=12, ge=4, le=16)
    login_max_attempts: int = Field(default=5, gt=0)
    login_lockout_minutes: int = Field(default=15, gt=0)

    # One-time codes sent by SMS
    otp_ttl_minutes: int = Field(default=5, gt=0)
    otp_max_attempts: int = Field(default=5, gt=0)
    otp_resend_cooldown_seconds: int = Field(default=30, gt=0)

    # Payments
    payment_gateway: PaymentGatewayName = "fake"
    # The key id is public (the app sends it to Razorpay checkout); the secrets are not.
    razorpay_key_id: str | None = None
    razorpay_key_secret: SecretStr | None = None
    razorpay_webhook_secret: SecretStr | None = None
    razorpay_timeout_seconds: float = Field(default=10, gt=0, le=30)

    # KYC (Aadhaar and PAN through DigiLocker, plus a selfie). The fake provider
    # verifies anyone, so it is refused in production.
    kyc_provider: KycProviderName = "fake"
    # 32 random bytes, URL-safe base64. Encrypts KYC personal data in the database.
    # Required unless KYC_PROVIDER=none. Losing it makes stored KYC data unreadable.
    kyc_encryption_key: SecretStr | None = None
    # New DigiLocker sessions per user per day.
    kyc_attempts_per_day: int = Field(default=5, gt=0, le=20)
    # New selfie sessions per user per day.
    kyc_selfie_attempts_per_day: int = Field(default=5, gt=0, le=20)
    # Lowest face-match score (0-100) against the Aadhaar photo that passes. Below 70
    # lets different people through; the provider's own guidance is usually 75-85.
    kyc_selfie_min_match_score: int = Field(default=80, ge=70, le=100)
    # Where DigiLocker sends the user back (our callback), and where that callback
    # then sends them (the app's deep link).
    public_base_url: str = "http://localhost:8000"
    kyc_app_return_url: str = "dhansetu://kyc/digilocker"

    # Admin portal. Sign-in is password + an OTP to the admin's phone. The refresh token
    # lives in an httpOnly cookie; the access token only in the portal's memory.
    admin_access_token_ttl_minutes: int = Field(default=10, ge=1, le=30)
    # A session ends after this long without a refresh, or this long in total.
    admin_session_idle_minutes: int = Field(default=30, ge=5, le=240)
    admin_session_max_hours: int = Field(default=8, ge=1, le=24)
    # Browser origins of the admin portal. Cookie requests from any other origin are
    # refused, and CORS (with credentials) is allowed only for these.
    admin_origins: list[str] = ["http://localhost:5173"]
    # Secure cookies need https. Only local http development may turn this off.
    admin_cookie_secure: bool = True

    # Cards. Each new card is checked with a ₹1 charge that is refunded straight away.
    # Small test charges are how stolen cards get tried, so new checks are capped per user.
    card_verifications_per_day: int = Field(default=5, gt=0, le=50)
    max_cards_per_user: int = Field(default=10, gt=0, le=50)

    # Payments. Amounts are integer paise (₹1 = 100).
    max_payment_amount_paise: int = Field(default=1_00_000_00, ge=100)  # ₹1,00,000
    # New payment orders per user per hour. Each one creates a gateway order, so this
    # stops a script (or a stuck app) from flooding the gateway. Retries with the same
    # Idempotency-Key don't count.
    payment_orders_per_hour: int = Field(default=30, gt=0, le=500)
    # Unpaid payments become failed after this long.
    payment_expiry_minutes: int = Field(default=30, gt=0)
    # Polling a payment checks with the gateway at most this often.
    payment_sync_interval_seconds: int = Field(default=5, gt=0)

    # Bill payments (BBPS / Bharat Connect).
    bbps_provider: BbpsProviderName = "fake"
    # Bill fetches per user per hour. Each one is a call to the biller through BBPS.
    bill_fetches_per_hour: int = Field(default=30, gt=0, le=200)
    # A fetched bill can be paid for this long; after that it has to be fetched again.
    bill_fetch_valid_minutes: int = Field(default=60, ge=5, le=1440)
    # A background job finishes bill payments nobody is watching, the same way an admin's
    # "Check now" does: waiting for the biller, refunds that didn't go through, and bills
    # paid in checkout whose app closed before it told us.
    bill_sweep_enabled: bool = True
    bill_sweep_interval_seconds: int = Field(default=120, ge=10, le=3600)
    # Bill payments changed more recently than this are left to the user's open app.
    bill_sweep_min_age_seconds: int = Field(default=120, ge=0, le=3600)
    # Most bill payments looked at in one run; the rest wait for the next one.
    bill_sweep_batch_size: int = Field(default=100, gt=0, le=1000)

    # Beneficiaries (bank accounts a user pays). Each account is checked with the bank
    # ("penny drop") before it can be saved; real checks cost money, so they're capped.
    bank_verification_provider: BankVerificationProviderName = "fake"
    bank_verifications_per_day: int = Field(default=10, gt=0, le=100)
    # A passed check can be saved as a beneficiary for this long.
    bank_verification_valid_minutes: int = Field(default=30, ge=5, le=1440)
    max_beneficiaries_per_user: int = Field(default=50, gt=0, le=500)
    ifsc_directory: IfscDirectoryName = "razorpay"
    ifsc_timeout_seconds: float = Field(default=5, gt=0, le=30)
    # IFSC lookups per user per hour (answers are cached, but this stops a script
    # from walking every IFSC through us).
    ifsc_lookups_per_hour: int = Field(default=60, gt=0, le=1000)

    # Paying beneficiaries: the user pays us (card or UPI), then we pay the beneficiary's
    # bank account through the payout provider.
    payout_provider: PayoutProviderName = "fake"
    # Most a user can send to beneficiaries in 24 hours (transfers that haven't failed).
    transfer_daily_limit_paise: int = Field(default=2_00_000_00, ge=100)  # ₹2,00,000
    # For the first new_beneficiary_hours after a beneficiary is added, at most this much
    # can be sent to it: a stolen login can't empty a card to a fresh account at once.
    new_beneficiary_limit_paise: int = Field(default=25_000_00, ge=100)  # ₹25,000
    new_beneficiary_hours: int = Field(default=24, ge=0, le=168)
    # A background job finishes transfers nobody is watching (like bill payments).
    transfer_sweep_enabled: bool = True
    transfer_sweep_interval_seconds: int = Field(default=120, ge=10, le=3600)
    transfer_sweep_min_age_seconds: int = Field(default=120, ge=0, le=3600)
    transfer_sweep_batch_size: int = Field(default=100, gt=0, le=1000)

    # Customer support chat.
    # Chats a customer can have open (not resolved) at once.
    support_max_open_tickets: int = Field(default=5, gt=0, le=50)
    # Messages a customer can send per minute, across all their chats.
    support_messages_per_minute: int = Field(default=20, gt=0, le=200)
    # The AI assistant (Claude, on Anthropic's Managed Agents) answers new chats first and
    # hands them to a person when needed. Off unless set up: run
    # `python -m app.cli support-agent-setup` once, then set the IDs it prints.
    support_ai_enabled: bool = False
    anthropic_api_key: SecretStr | None = None
    support_agent_id: str | None = None
    support_environment_id: str | None = None
    # Assistant replies per chat before it goes to a person.
    support_ai_max_turns: int = Field(default=12, gt=0, le=100)
    # Spend cap per chat, in US cents at Anthropic's list prices (100 = $1.00).
    support_ai_session_budget_cents: int = Field(default=100, ge=10, le=10_000)
    # How long one reply may take before the background job tries again.
    support_ai_turn_timeout_seconds: int = Field(default=120, ge=10, le=900)

    @model_validator(mode="after")
    def _check_support_ai(self) -> "Settings":
        if self.support_ai_enabled and not (
            self.anthropic_api_key and self.support_agent_id and self.support_environment_id
        ):
            msg = (
                "SUPPORT_AI_ENABLED needs ANTHROPIC_API_KEY, SUPPORT_AGENT_ID and "
                "SUPPORT_ENVIRONMENT_ID (run: python -m app.cli support-agent-setup)"
            )
            raise ValueError(msg)
        return self

    @field_validator("jwt_secret_key")
    @classmethod
    def _jwt_secret_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_JWT_SECRET_LENGTH:
            msg = f"must be at least {MIN_JWT_SECRET_LENGTH} characters"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _kyc_provider_is_safe(self) -> "Settings":
        is_production = self.environment == "production"
        if self.kyc_provider == "fake" and is_production:
            msg = "KYC_PROVIDER=fake is not allowed in production"
            raise ValueError(msg)
        if is_production and not self.public_base_url.startswith("https://"):
            msg = "PUBLIC_BASE_URL must be https in production"
            raise ValueError(msg)
        if self.kyc_provider == "none":
            return self
        if self.kyc_encryption_key is None:
            msg = "KYC_ENCRYPTION_KEY is required unless KYC_PROVIDER=none"
            raise ValueError(msg)
        try:
            decode_master_key(self.kyc_encryption_key.get_secret_value())
        except ValueError as error:
            msg = f"KYC_ENCRYPTION_KEY {error}"
            raise ValueError(msg) from error
        return self

    @model_validator(mode="after")
    def _bank_verification_provider_is_safe(self) -> "Settings":
        if self.bank_verification_provider == "fake" and self.environment == "production":
            msg = "BANK_VERIFICATION_PROVIDER=fake is not allowed in production"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _payout_provider_is_safe(self) -> "Settings":
        if self.payout_provider == "fake" and self.environment == "production":
            msg = "PAYOUT_PROVIDER=fake is not allowed in production"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _bbps_provider_is_safe(self) -> "Settings":
        if self.bbps_provider == "fake" and self.environment == "production":
            msg = "BBPS_PROVIDER=fake is not allowed in production"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _admin_portal_is_safe(self) -> "Settings":
        if self.environment != "production":
            return self
        if not self.admin_cookie_secure:
            msg = "ADMIN_COOKIE_SECURE must be true in production"
            raise ValueError(msg)
        if any(not origin.startswith("https://") for origin in self.admin_origins):
            msg = "ADMIN_ORIGINS must all be https in production"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _payment_gateway_is_safe(self) -> "Settings":
        """Refuse to start with a payment setup that could lose or fake money."""
        is_production = self.environment == "production"
        if self.payment_gateway == "fake":
            if is_production:
                msg = "PAYMENT_GATEWAY=fake is not allowed in production"
                raise ValueError(msg)
            return self

        key_id = self.razorpay_key_id or ""
        key_secret = self.razorpay_key_secret.get_secret_value() if self.razorpay_key_secret else ""
        webhook_secret = (
            self.razorpay_webhook_secret.get_secret_value() if self.razorpay_webhook_secret else ""
        )
        if not key_id or not key_secret or not webhook_secret:
            msg = (
                "PAYMENT_GATEWAY=razorpay needs RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET "
                "and RAZORPAY_WEBHOOK_SECRET"
            )
            raise ValueError(msg)
        if len(webhook_secret) < MIN_WEBHOOK_SECRET_LENGTH:
            msg = f"RAZORPAY_WEBHOOK_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters"
            raise ValueError(msg)
        # Live keys move real money: only production may use them, and production must.
        expected_prefix = RAZORPAY_LIVE_KEY_PREFIX if is_production else RAZORPAY_TEST_KEY_PREFIX
        if not key_id.startswith(expected_prefix):
            msg = f"RAZORPAY_KEY_ID must start with {expected_prefix} in {self.environment}"
            raise ValueError(msg)
        return self

    @property
    def docs_enabled(self) -> bool:
        return self.environment != "production"

    @property
    def fake_kyc_pages_enabled(self) -> bool:
        """Serve a stand-in DigiLocker consent page, so KYC can be tried end to end
        without a provider account. Only with the fake provider, DEBUG on, and never in
        production."""
        return self.kyc_provider == "fake" and self.debug and self.environment != "production"

    @property
    def fake_checkout_enabled(self) -> bool:
        """Serve a stand-in for Razorpay's checkout, so cards and payments can be tried
        end to end with the fake gateway. Only with the fake gateway, DEBUG on, and never
        in production."""
        return self.payment_gateway == "fake" and self.debug and self.environment != "production"

    @property
    def expose_dev_otp(self) -> bool:
        """Return OTPs in API responses so developers don't need a real SMS.
        Never in production, even if DEBUG is switched on there by mistake."""
        return self.debug and self.environment != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def get_app_settings(request: Request) -> Settings:
    """The settings the running app was built with (test apps get test settings)."""
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(get_app_settings)]
