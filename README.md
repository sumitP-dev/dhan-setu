# Dhan Setu — Backend

FastAPI backend for Dhan Setu (card, UPI and BBPS payments). All routes live under `/api/v1`.

Stack: Python 3.12, FastAPI, SQLAlchemy 2.0 (async), Alembic, PostgreSQL, Redis, Pydantic v2, pytest.

## Layout

```
app/
  main.py              app factory: CORS, error handlers, routers
  api.py               collects every module's router under /api/v1
  core/                config (.env), database, redis, logging, security
  common/              exceptions (error shape), enums
  modules/<feature>/   models, schemas, repository, service, router, dependencies
                       done: health, auth, users, notifications (SMS stub)
                       empty: cards, upi, bbps, payments, ledger, webhooks
  models.py            imports all models so Alembic can see them
alembic/               migrations
tests/                 pytest (SQLite in memory, fake Redis); helpers.py has shared fakes
```

## Setup

Needs [uv](https://docs.astral.sh/uv/). It installs Python 3.12 and the exact locked dependency versions (`uv.lock`).

```bash
uv sync                   # creates .venv with app + dev dependencies
cp .env.example .env      # then edit DATABASE_URL / REDIS_URL
```

Add a dependency with `uv add <package>` (or `uv add --dev <package>`). Commit `uv.lock`.

## Run tests

Tests don't need PostgreSQL or Redis, and they never read your `.env`. Warnings count as failures.

```bash
uv run pytest
```

## Code quality

Run all of these before every commit. Settings live in `pyproject.toml`.

```bash
uv run ruff format          # auto-format
uv run ruff check --fix     # lint (incl. security rules), auto-fix what's safe
uv run mypy                 # strict type check, with the pydantic plugin
uv run pytest               # tests
```

## Local PostgreSQL and Redis (macOS, Homebrew)

```bash
brew install postgresql@17 redis
brew services start postgresql@17      # also starts at login
brew services start redis

# App role + databases (choose your own password, put it in .env)
psql -h localhost -d postgres -c "CREATE ROLE dhansetu LOGIN PASSWORD '<password>'"
psql -h localhost -d postgres -c "CREATE DATABASE dhansetu OWNER dhansetu"
```

Stop them with `brew services stop postgresql@17 redis`.

## Docker (alternative to Homebrew)

```bash
docker compose up -d        # postgres:16 (db dhan_setu, user dhansetu) + redis:7
```

Set `POSTGRES_PASSWORD` in `.env` first, and point `DATABASE_URL` at
`postgresql+asyncpg://dhansetu:<password>@localhost:5432/dhan_setu`.
Stop Homebrew's services first (they use the same ports), or set `POSTGRES_PORT` / `REDIS_PORT`.

Build the API image:

```bash
docker build -t dhan-setu-backend .
docker run --env-file .env -p 8000:8000 dhan-setu-backend
```

## Run the server

Needs PostgreSQL and Redis running locally.

```bash
uv run alembic upgrade head
uv run uvicorn app.main:create_app --factory --reload --host 0.0.0.0 --port 8000
```

- Health: http://localhost:8000/api/v1/health
- Readiness (checks DB + Redis): http://localhost:8000/api/v1/health/ready
- API docs (non-production only): http://localhost:8000/docs

`--host 0.0.0.0` lets the Android emulator reach the server at `http://10.0.2.2:8000`.

## VS Code

Open `dhan-setu-backend/` as the folder, or open `../dhan-setu.code-workspace`
(File > Open Workspace from File...) to work on backend and mobile side by side.
Accept the recommended extensions when prompted (Python, Debugger, Ruff, Mypy, REST Client).

- **Run and Debug** (Cmd+Shift+D): `FastAPI: run & debug` starts the server on port 8000 with
  breakpoints and auto-reload; `Pytest` and `Pytest: current file` debug the tests.
- **Testing** (beaker icon): run or debug single tests.
- Files are formatted and imports sorted on save, with the same Ruff settings as the command line.
- If the interpreter isn't picked up: Cmd+Shift+P > "Python: Select Interpreter" > `.venv`.

## Trying the API by hand

`requests.http` walks through register -> verify OTP -> login -> /users/me -> refresh -> logout.
Open it with the REST Client extension and click "Send Request" above each block, top to bottom.
OTP codes appear in the server log (`[SMS stub] verify_phone OTP for +91******3210: 123456`);
paste the code into `@otp` at the top of the file. Codes expire after 5 minutes.

## Migrations

```bash
uv run alembic revision --autogenerate -m "add users"
uv run alembic upgrade head
```

Register new models in `app/models.py` so autogenerate picks them up.

## API

Full interactive docs: http://localhost:8000/docs

| Method | Path | Auth | What it does |
|---|---|---|---|
| GET | `/api/v1/health` | - | Process is up |
| GET | `/api/v1/health/ready` | - | PostgreSQL and Redis reachable |
| POST | `/api/v1/auth/register` | - | Create account (pending), texts a verify_phone OTP. No tokens yet |
| POST | `/api/v1/auth/otp/send` | - | Text a code: `verify_phone` (pending accounts) or `login` (active accounts) |
| POST | `/api/v1/auth/otp/verify` | - | Check the code. `verify_phone` activates the account. Returns user + tokens |
| POST | `/api/v1/auth/login` | - | Email **or** mobile + password, returns user + tokens |
| POST | `/api/v1/auth/refresh` | - | Swap refresh token for a new pair |
| POST | `/api/v1/auth/logout` | - | Revoke this device's refresh token |
| POST | `/api/v1/auth/change-password` | Bearer | Change password, signs out other devices |
| GET | `/api/v1/users/me` | Bearer | Current user's profile, including `kyc_status` |
| PATCH | `/api/v1/users/me` | Bearer | Update full name |
| GET | `/api/v1/kyc` | Bearer | KYC status, next step, and the DigiLocker details (masked) to check |
| POST | `/api/v1/kyc/digilocker` | Bearer | Start (or reuse the open) DigiLocker session: returns `consent_url` |
| GET | `/api/v1/kyc/digilocker/{id}` | Bearer | Session status; checks with the provider while open |
| GET | `/api/v1/kyc/digilocker/callback?state=` | - (one-time `state`) | DigiLocker sends the browser here; redirects to the app with the outcome |
| POST | `/api/v1/kyc/pan` | Bearer | PAN typed in, when it isn't in DigiLocker or didn't match |
| POST | `/api/v1/kyc/selfie` | Bearer | Start (or reuse the open) selfie session: returns `sdk_token` for the provider's SDK |
| POST | `/api/v1/kyc/selfie/{id}/photo` | Bearer | The selfie from the app's own camera (multipart `photo`, a JPEG of 2 KB–8 MB): passed to the provider, never stored; returns the result |
| GET | `/api/v1/kyc/selfie/{id}` | Bearer | Selfie result (liveness + match with the Aadhaar photo); checks with the provider while open |
| POST | `/api/v1/kyc/submit` | Bearer | Send for review once every step is done: status becomes `pending_review` |
| POST | `/api/v1/admin/auth/login` | `X-Admin-Client` | Admin portal step 1: email + password of an admin; texts a code |
| POST | `/api/v1/admin/auth/verify` | `X-Admin-Client` | Step 2: challenge + code; returns an access token, sets the session cookie |
| POST | `/api/v1/admin/auth/refresh` | `X-Admin-Client` + cookie | New access token; replaces the cookie |
| POST | `/api/v1/admin/auth/logout` | `X-Admin-Client` + cookie | Ends the session at once |
| GET | `/api/v1/admin/auth/me` | Admin + `X-Admin-Client` | The signed-in admin |
| GET | `/api/v1/admin/users?q=&kyc_status=&status=&limit=&offset=` | Admin | Everyone who signed up, newest first, with active card counts (searches are logged) |
| GET | `/api/v1/admin/users/{user_id}` | Admin | One user: profile, KYC summary (who decided, why) and all cards (each opening is logged) |
| GET | `/api/v1/admin/cards?q=&status=&network=&card_type=&limit=&offset=` | Admin | All saved cards with owners; `q` = last 4 digits, name, email or phone |
| GET | `/api/v1/admin/payments?q=&user_id=&status=&method=&limit=&offset=` | Admin | All payments with owner and card, newest first; `q` = name, email, phone, payment id, `order_…` or `pay_…` |
| GET | `/api/v1/admin/payments/{payment_id}` | Admin | One payment with gateway ids, every status change and the bill or bank transfer it paid for, if any (each opening is logged) |
| GET | `/api/v1/admin/bill-payments?q=&user_id=&status=&category=&needs_attention=&limit=&offset=` | Admin | All bill payments with their payment and owner, newest first; `q` = name, email, phone, biller, account number, bill number, BBPS reference or an id (searches are logged) |
| GET | `/api/v1/admin/bill-payments/{id}` | Admin | One bill payment with the bill the biller sent and the user's payment (each opening is logged) |
| POST | `/api/v1/admin/bill-payments/{id}/recheck` | Admin | Check an unfinished bill payment now, or carry on with a refund that didn't go through; 409 `bill_payment_settled` if final (logged) |
| GET | `/api/v1/admin/beneficiaries?q=&user_id=&status=&limit=&offset=` | Admin | All saved bank accounts (removed ones too) with owner and transfer count; last 4 digits only; `q` = name, nickname, bank, IFSC, last 4, owner or id (searches are logged) |
| GET | `/api/v1/admin/transfers?q=&user_id=&beneficiary_id=&status=&needs_attention=&limit=&offset=` | Admin | All bank transfers with their payment and owner, newest first; `q` = payer, beneficiary name, IFSC, last 4, UTR or a transfer/payment/beneficiary id (searches are logged) |
| GET | `/api/v1/admin/transfers/{id}` | Admin | One transfer with the beneficiary as it is now and the user's payment (each opening is logged) |
| POST | `/api/v1/admin/transfers/{id}/recheck` | Admin | Check an unfinished transfer now (payment, then the bank), or finish a refund that didn't go through; 409 `transfer_settled` if final (logged) |
| GET | `/api/v1/admin/kyc?status=&limit=&offset=` | Admin | Review queue, longest-waiting first (masked data only) |
| GET | `/api/v1/admin/kyc/{user_id}` | Admin | A user's KYC details, checks and history (each opening is logged) |
| POST | `/api/v1/admin/kyc/{user_id}/approve` | Admin | Approve: status becomes `verified` |
| POST | `/api/v1/admin/kyc/{user_id}/reject` | Admin | Reject with `reason` (+ internal `note`): status becomes `rejected` |
| GET | `/api/v1/cards` | Bearer + KYC | Saved cards, default first |
| POST | `/api/v1/cards/verifications` | Bearer + KYC + `Idempotency-Key` | Start adding a card: ₹1 order + checkout options |
| POST | `/api/v1/cards/verifications/{id}/complete` | Bearer + KYC | Send checkout's payment id + signature: saves the card, refunds ₹1 |
| GET | `/api/v1/cards/verifications/{id}` | Bearer + KYC | Status of a card check |
| PATCH | `/api/v1/cards/{id}/default` | Bearer + KYC | Make a card the default |
| DELETE | `/api/v1/cards/{id}` | Bearer + KYC | Remove a card (and its token at the gateway) |
| POST | `/api/v1/payments/orders` | Bearer + KYC + `Idempotency-Key` | Start a payment with a saved card or by UPI: order + checkout options |
| POST | `/api/v1/payments/{id}/verify` | Bearer + KYC | Send checkout's payment id + signature |
| GET | `/api/v1/payments?status=&limit=&cursor=` | Bearer + KYC | Your payment history, newest first, a page at a time (`next_cursor`) |
| GET | `/api/v1/payments/{id}` | Bearer + KYC | Payment status; checks with the gateway while unsettled |
| GET | `/api/v1/bbps/categories` | Bearer + KYC | Kinds of bills, with how many billers each has |
| GET | `/api/v1/bbps/billers?category=&q=` | Bearer + KYC | Billers, with the account details each needs (`params`) |
| GET | `/api/v1/bbps/billers/{biller_id}` | Bearer + KYC | One biller |
| POST | `/api/v1/bbps/bills/fetch` | Bearer + KYC | Ask the biller for an account's bill; returns it with an `id` to pay |
| POST | `/api/v1/bbps/payments` | Bearer + KYC + `Idempotency-Key` | Pay a fetched bill (`bill_id`) or a recharge, by card or UPI: bill payment + checkout options |
| POST | `/api/v1/bbps/payments/{id}/verify` | Bearer + KYC | Send checkout's payment id + signature; then the biller is paid |
| GET | `/api/v1/bbps/payments?limit=&cursor=` | Bearer + KYC | Your bill payments, newest first |
| GET | `/api/v1/bbps/payments/{id}` | Bearer + KYC | Bill payment status; checks the payment and the biller while unsettled |
| GET | `/api/v1/beneficiaries/ifsc/{ifsc}` | Bearer + KYC | Bank and branch for an IFSC, and whether it takes IMPS/NEFT |
| POST | `/api/v1/beneficiaries/verifications` | Bearer + KYC | Check a bank account (name, account number, IFSC) with the bank; passed or failed |
| GET | `/api/v1/beneficiaries/verifications/{id}` | Bearer + KYC | One account check |
| POST | `/api/v1/beneficiaries` | Bearer + KYC | Save a passed check (`verification_id`, optional `nickname`); 200 if already saved |
| GET | `/api/v1/beneficiaries` | Bearer + KYC | Your beneficiaries, newest first |
| GET | `/api/v1/beneficiaries/{id}` | Bearer + KYC | One beneficiary |
| DELETE | `/api/v1/beneficiaries/{id}` | Bearer + KYC | Remove a beneficiary |
| POST | `/api/v1/transfers` | Bearer + KYC + `Idempotency-Key` | Pay a beneficiary by card or UPI: transfer + checkout options |
| POST | `/api/v1/transfers/{id}/verify` | Bearer + KYC | Send checkout's payment id + signature; then the bank account is paid |
| GET | `/api/v1/transfers?limit=&cursor=` | Bearer + KYC | Your transfers, newest first |
| GET | `/api/v1/transfers/{id}` | Bearer + KYC | Transfer status; checks the payment and the payout while unsettled |
| POST | `/api/v1/support/tickets` | Bearer | Start a support chat with its first message; optional `payment_id` (one of yours) |
| GET | `/api/v1/support/tickets?limit=&offset=` | Bearer | Your chats, most recently active first, with unread counts |
| GET | `/api/v1/support/summary` | Bearer | How many chats have replies you haven't seen |
| GET | `/api/v1/support/tickets/{id}` | Bearer | One chat, with the linked payment |
| GET | `/api/v1/support/tickets/{id}/messages?after_seq=` | Bearer | Messages in order; poll with the last `seq` you have |
| POST | `/api/v1/support/tickets/{id}/messages` | Bearer | Write in a chat (reopens a resolved one); optional `client_message_id` against duplicates |
| POST | `/api/v1/support/tickets/{id}/read` | Bearer | Seen up to `seq` |
| POST | `/api/v1/support/tickets/{id}/resolve` | Bearer | Close the chat |
| POST | `/api/v1/support/tickets/{id}/handover` | Bearer | "Talk to a person": take the chat from the AI assistant |
| GET | `/api/v1/admin/support/tickets?status=&handler=&assigned=any\|me\|unassigned&q=&limit=&offset=` | Admin | Support inbox, most recently active first (searches are logged) |
| GET | `/api/v1/admin/support/summary` | Admin | Open chats, unassigned ones, and yours with unread messages |
| GET | `/api/v1/admin/support/admins` | Admin | Active admins (id, name), to assign chats to |
| GET | `/api/v1/admin/support/tickets/{id}` | Admin | One chat with customer and linked payment (each opening is logged) |
| GET | `/api/v1/admin/support/tickets/{id}/messages?after_seq=` | Admin | Messages, with who wrote each |
| POST | `/api/v1/admin/support/tickets/{id}/messages` | Admin | Reply; picks up an unassigned chat and takes it over from the AI assistant (logged) |
| POST | `/api/v1/admin/support/tickets/{id}/assign` | Admin | Give the chat to an admin, or `null` for nobody (logged) |
| POST | `/api/v1/admin/support/tickets/{id}/status` | Admin | `open`, `waiting_on_customer` or `resolved`; resolving tells the customer (logged) |
| POST | `/api/v1/admin/support/tickets/{id}/read` | Admin | Seen up to `seq` |
| POST | `/api/v1/webhooks/razorpay` | `X-Razorpay-Signature` | Razorpay events (called by Razorpay, not the app) |

### KYC gate

Cards and payments (and later UPI and bills) need `kyc_status` = `verified`; otherwise
they answer 403 with code `kyc_required`. "Bearer + KYC" in the table above marks them.

    not_submitted -> in_progress -> pending_review -> verified
                          ^               |
                          +-- rejected <--+

How documents are collected:

1. `POST /kyc/digilocker` -> open `consent_url`; the user logs in to DigiLocker and allows
   sharing Aadhaar and PAN.
2. DigiLocker sends the browser to `/kyc/digilocker/callback?state=...` (a one-time token;
   only its SHA-256 is stored). The backend fetches the documents from the provider itself,
   then redirects to `KYC_APP_RETURN_URL?status=completed|pending|...`. If the browser
   never comes back, the app polls `GET /kyc/digilocker/{id}`.
3. Checks: UIDAI's signature on the Aadhaar; PAN must be a personal PAN whose name and
   date of birth match the Aadhaar; one PAN per account. If the PAN is missing or doesn't
   match, `next_step` is `pan` and the user can type it in (`POST /kyc/pan`, 5 tries).
4. Stored: name, date of birth, address and PAN encrypted with AES-256-GCM
   (`KYC_ENCRYPTION_KEY`), Aadhaar last 4 digits, a masked PAN and a keyed PAN hash.
   Never stored: the full Aadhaar number, the Aadhaar XML, photos.
5. Selfie (`next_step` = `selfie`): `POST /kyc/selfie` returns an `sdk_token`; the app
   takes the selfie (today with its own front camera, sent to `POST /kyc/selfie/{id}/photo`
   and passed straight to the provider without being stored; later possibly the
   provider's selfie SDK with the `sdk_token`), then polls `GET /kyc/selfie/{id}`. The backend fetches
   the result itself: the person must be live and the face-match score against the Aadhaar
   photo at least `KYC_SELFIE_MIN_MATCH_SCORE` (default 80). Running DigiLocker again
   clears a passed selfie, since the photo may have changed. Then `next_step` is `submit`.

6. `POST /kyc/submit` (`next_step` = `submit`) -> `pending_review`. Details can't change
   while under review.

Admin review (`/admin/kyc`, role `admin`):

- There is no API that grants the admin role. On the server run
  `.venv/bin/python -m app.cli make-admin <email>` (the account must be active);
  `remove-admin <email>` takes it away, effective on the admin's next request.
- Approve or reject (`name_mismatch`, `photo_mismatch`, `document_issue`, `other` with a
  note). The user sees the reason's message, never the note. Two admins deciding at once:
  one wins, the other gets 409. An admin can't decide on their own KYC.
- A rejection frees the PAN (so its real owner isn't blocked); the user starts again
  from DigiLocker.
- Every decision is in `kyc_events` with the admin's id; every opening of a user's
  details is in `kyc_access_logs`.

Only `KycService.transition()` changes the status: under a row lock, checked against the
allowed changes, recorded in `kyc_events`. `KYC_PROVIDER=fake` (default outside
production) or `none` (KYC off; required in production until a real provider is set up).

Trying KYC locally: with `KYC_PROVIDER=fake` and `DEBUG=true` (never in production), the
fake's `consent_url` opens a stand-in DigiLocker page (`/api/v1/kyc/dev/digilocker/{id}`,
`app/modules/kyc/dev_router.py`) with **Allow**, **Allow without PAN** and **Deny**. It then
goes through the real callback, so the app gets `dhansetu://kyc/digilocker?status=...` as
it would from DigiLocker. The fake shares Aadhaar for "Asha Verma" (born 17 May 1994). Each
session gets its own test PAN (`ASHPV` + 4 digits + a letter, shown on the page), because
one PAN per account applies; **Allow** shares it, and after **Allow without PAN** you can
type it in the app.
The fake provider passes any JPEG sent to `POST /kyc/selfie/{id}/photo` (live, match score
92.5) and fails anything else with `face_not_detected`. To try the other outcomes without a
camera, `POST /api/v1/kyc/dev/selfie/{sdk_token}?outcome=pass|low_match|not_live|no_face`
still works.

### Admin portal sign-in

"Admin" in the table means an admin portal access token; customer-app tokens never work
there (each token names who it is for), and admin tokens never work in the app.

1. `POST /admin/auth/login` with email + password. Only active admin accounts pass; a
   customer, a wrong password and an unknown email all get the same 401. A code is texted
   to the admin's phone (`admin_login` codes can't be swapped with app login codes).
2. `POST /admin/auth/verify` with the `challenge_token` and the code. Returns a 10-minute
   access token (keep it in memory only) and sets an httpOnly, SameSite=Strict cookie
   holding the refresh token (`__Host-` prefixed and Secure outside local http).
3. `POST /admin/auth/refresh` before the access token expires. The cookie is replaced each
   time; an old cookie seen again ends the session (copied cookie), except within 10
   seconds, when another tab just refreshed (409 `refresh_in_progress`: retry).
4. A session ends after `ADMIN_SESSION_IDLE_MINUTES` (30) without a refresh,
   `ADMIN_SESSION_MAX_HOURS` (8) in total, on logout, or when the account is blocked or
   loses the admin role, and every access token of that session stops working at once.

Cross-site protection: the cookie endpoints need the header
`X-Admin-Client: dhan-setu-admin` and, when the browser sends one, an `Origin` listed in
`ADMIN_ORIGINS`. CORS (with credentials) is open only to those origins. Every sign-in is
kept in `admin_sessions` (time, IP, browser, how it ended).

### Admin views of users, cards and payments

Read-only. `q` searches phone numbers when it looks like one (4+ digits), otherwise names
and emails; `%` and `_` are taken literally. Card responses never include gateway tokens
or customer ids; payment responses never include the idempotency key or card token.
Searches and opening a user or a payment are recorded in `admin_audit_logs` (admin,
action, user, search text or payment id). Admins also see payments never taken to
checkout (`created`), which the app's history leaves out.

### How auth works

- **Access token**: JWT, 15 minutes. Send as `Authorization: Bearer <token>`.
  When it expires the API returns 401 with code `token_expired`: call `/auth/refresh`.
  Any other 401 (`invalid_token`, `invalid_refresh_token`) means: log in again.
- **Sign-up**: `register` -> SMS code -> `otp/verify` (purpose `verify_phone`) -> tokens.
  Until then the account is `pending_verification` and login returns 403 `phone_not_verified`.
- **OTP**: 6 digits, valid 5 minutes, 5 wrong tries kill the code, one SMS per number per 30s
  (429 `otp_cooldown` + `Retry-After`). Stored only as an HMAC. `otp/send` answers the same
  whether or not the number is registered.
- **Dev OTP**: the SMS provider is a stub that writes the code to the server log. With
  `DEBUG=true` (never in production) responses also include `dev_otp`.
- **Refresh token**: random, 7 days, single use. Every refresh returns a new one.
  Only its SHA-256 hash is stored. Re-using an old one is treated as theft and ends
  that device's session. **Clients must never run two refreshes at the same time.**
- **Brute force**: 5 wrong passwords lock that account for 15 minutes, whether you use its
  email or mobile (429 + `Retry-After`).
- **Account status**: `pending_verification`, `active` or `blocked` (403 `account_disabled`).
- **Roles**: `customer` (default), `merchant`, `admin`. Protect a route with
  `Depends(require_roles(UserRole.ADMIN))` from `app.modules.auth.dependencies`.
- Mobile numbers are accepted as `9876543210`, `+91 98765 43210`, etc. and stored as `+919876543210`.
- Passwords: 8+ characters, at least one letter and one number, at most 72 bytes.

### Payment gateway

`PAYMENT_GATEWAY` in `.env` picks the gateway (code in `app/modules/payments/gateway/`):

- `fake` (default): settles payments in memory, no keys or internet needed. Tests always use it.
  The app refuses to start with it in production.
- `razorpay`: needs `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` and `RAZORPAY_WEBHOOK_SECRET`.
  Only `rzp_test_` keys are accepted outside production, and only `rzp_live_` keys in production.

Card numbers and CVVs never reach this server: users type them into Razorpay's checkout.

Trying cards locally: Razorpay's real checkout can't open with the fake gateway's key. With
`PAYMENT_GATEWAY=fake` and `DEBUG=true` (never in production), the app's development build
shows a stand-in checkout sheet that calls `POST /api/v1/payments/dev/checkout/{order_id}`
(`app/modules/payments/dev_router.py`) with a test card (`visa_credit`, `mastercard_debit`,
`rupay_debit`, `amex_credit`, `prepaid`, `expired`), `declined` and `save_card`. It answers
with the payment id and signature checkout would return; the app then completes as usual.
For a payment, `saved_card: "chosen"` pays with the saved card the user picked and
`"other"` with a different saved card (the server must refuse and refund it). The router
is only mounted in that case.

New payment orders are limited per user per hour (`PAYMENT_ORDERS_PER_HOUR`, default 30;
`429 payment_rate_limited` with `Retry-After`). Each order creates a gateway order, so this
stops a script or a stuck app from flooding the gateway. Retries with the same
Idempotency-Key don't count.

### How adding a card works

1. `POST /cards/verifications` creates a ₹1 order. The app opens Razorpay checkout with the
   returned `checkout` options and `save: 1`.
2. `POST /cards/verifications/{id}/complete` with checkout's payment id and signature. The
   server checks the signature, then asks Razorpay for the payment and its saved card. Card
   details always come from Razorpay, never from the app.
3. The card is saved (credit/debit, not expired) and the ₹1 refunded straight away.
   Only saved cards can be used to pay.

- `status`: `created` -> `verified` or `failed` (`failure_code` + `failure_message` say why).
  `charged` means the ₹1 was taken but Razorpay didn't answer while saving: call
  `/complete` again. Completing again is always safe.
- Limits: 5 card checks per user per day, 10 saved cards (`CARD_VERIFICATIONS_PER_DAY`,
  `MAX_CARDS_PER_USER`). Small test charges are how stolen cards get tried.
- If a refund can't be confirmed it stays `pending` for the reconciliation job (Prompt 10).

### How a card payment works

1. `POST /payments/orders` with `amount_paise` (whole paise, at least 100) and a saved
   `card_id`, plus an `Idempotency-Key`. The same key and body return the same payment;
   the same key with a different body is refused (409 `idempotency_key_reused`).
2. The app opens Razorpay checkout with the returned `checkout` options.
3. `POST /payments/{id}/verify` with checkout's payment id and signature. The server checks
   the signature against the stored order and asks Razorpay for the payment.
4. Only the chosen saved card is accepted. A payment made with any other card is never
   captured, or refunded if it already was (`failure_code: card_not_allowed`).
5. While a payment is unsettled, `GET /payments/{id}` checks with Razorpay (at most every
   `PAYMENT_SYNC_INTERVAL_SECONDS`), so it settles even if the app closed before verifying.

Statuses: `created -> pending -> success -> refunded`, and `created/pending -> failed`.
`failed -> pending` is allowed because a user can retry on the same order in checkout.
Every change is recorded in `payment_events`. Unpaid payments fail after
`PAYMENT_EXPIRY_MINUTES`. Single payments are capped at `MAX_PAYMENT_AMOUNT_PAISE`.

**History** (`GET /payments`): the user's own payments, newest first, 20 per page (up to
50). Pages follow a cursor (the last payment's time and id), so payments arriving while
the user scrolls never repeat or skip rows; a tampered cursor gets 422 `invalid_cursor`
and can only move through the user's own list. `created` payments (checkout closed or
never finished: nothing paid) aren't listed; if money did move, the webhook or polling
moves them to `pending`/`success` and they appear. Filter with `status=success|pending|
failed|refunded`. The list reads saved state only; opening a payment checks the gateway.

### How a bill payment works (BBPS)

`BBPS_PROVIDER` picks the provider (code in `app/modules/bbps/provider/`): `fake` (default;
test billers, nobody is paid; refused in production) or `none` (bill payments return 503
`bbps_unavailable`). A real Bharat Connect provider plugs in behind the same interface.

1. `GET /bbps/billers` lists billers and the details each needs (e.g. a 10-digit
   `account_id`). `POST /bbps/bills/fetch` with `biller_id` and `params` asks the biller
   for the bill. It is saved, so the amount always comes from the biller, never the app.
   A fetched bill can be paid for `BILL_FETCH_VALID_MINUTES`; fetches are limited per user
   (`BILL_FETCHES_PER_HOUR`).
2. `POST /bbps/payments` with `bill_id`, `method` (`card` + `card_id`, or `upi`) and an
   `Idempotency-Key`. It makes an ordinary payment for the bill's amount; the app opens
   checkout with the returned `checkout`. Billers that send no bill (`fetch_supported:
   false`, e.g. DTH) take `biller_id`, `params` and `amount_paise` instead.
3. `POST /bbps/payments/{id}/verify` with checkout's result. Only once the payment has
   succeeded is the biller paid, quoting the bill payment's id as our reference: the
   provider pays each reference once, so retries never pay twice.

Statuses: `awaiting_payment -> processing -> success` (with `bbps_txn_ref`), or `failed`:
`payment_failed` (no money taken), `biller_declined` or `bill_already_paid` (the payment is
refunded). If the provider can't be reached after the user paid, the bill payment stays
`processing`; polling (`GET /bbps/payments/{id}`) or the payment's webhook asks the
provider again and only resends what it never received. A bill is paid once: a second
order for it that also gets paid is refunded.

Admins (`/admin/bill-payments`) see every bill payment. `needs_attention=true` lists those
still `processing` (the provider couldn't be reached and nobody opened them since) and
those the biller refused whose refund hasn't gone through. `POST .../recheck` does what
the app's polling does for the first, and for the second asks the gateway about the
refund before trying it again, so nobody is refunded twice.

A background job (`app/modules/bbps/sweeper.py`) runs the same recheck by itself every
`BILL_SWEEP_INTERVAL_SECONDS` (default 2 minutes) inside the API process, so stuck bill
payments finish without anyone pressing "Check now". It picks up, oldest change first and
at most `BILL_SWEEP_BATCH_SIZE` per run:
- bills still `processing` (the biller was unreachable or said "pending");
- refused bills whose refund hasn't gone through, except refunds the gateway refused
  (`refund_status=failed`): those stay in `needs_attention` for an admin;
- bills still `awaiting_payment` from the last day (paid in checkout, but the app closed
  and no webhook came).

Bills changed in the last `BILL_SWEEP_MIN_AGE_SECONDS` are left to the user's open app.
Each bill is checked in its own transaction; one that fails is logged and retried on the
next run. With several API processes, a Redis lock (`jobs:bill_payment_sweep:lock`) lets
one of them run each interval; row locks keep it safe even if two overlap. The server log
shows each change, e.g. `Bill payment ...: processing (payment success) -> success
(payment success)`. Turn it off with `BILL_SWEEP_ENABLED=false`.

Trying it with the fake provider: any account works, and its last 4 characters pick
what happens: `0000` no such account, `1111` nothing due, `2222` the biller refuses (the
user is refunded), `3333` pending at first, then successful when checked again.

### How adding a beneficiary works

A beneficiary is a bank account the user pays (see "How paying a beneficiary works").

1. While the user types, `GET /beneficiaries/ifsc/{ifsc}` shows the bank and branch.
   `IFSC_DIRECTORY=razorpay` (default) asks Razorpay's free public IFSC API (no key; only
   the IFSC is sent). Answers are cached in Redis for 7 days, "no such IFSC" for a day.
2. `POST /beneficiaries/verifications` checks the account with the bank ("penny drop")
   through `BANK_VERIFICATION_PROVIDER` (`fake`, refused in production, or `none`). The
   bank's name for the holder must match the name typed (titles, word order and initials
   are allowed for; see `app/modules/beneficiaries/names.py`). Failed checks are recorded
   and count towards `BANK_VERIFICATIONS_PER_DAY`, since real checks cost money. On a
   mismatch the bank's name is neither returned nor kept.
3. `POST /beneficiaries` with the check's `id` saves it, once, within
   `BANK_VERIFICATION_VALID_MINUTES`. The same account (bank + number) is saved once.

Account numbers are encrypted at rest with `KYC_ENCRYPTION_KEY`, each value bound to its
row; responses only carry the last 4 digits.

The fake provider picks the outcome from the account number's last 4 digits: `0000` no
such account, `1111` closed or frozen, `2222` the bank doesn't answer (503), `3333`
someone else's account (names won't match), `4444` the bank has an initial for the first
name (partial match); anything else matches the name typed.

### How paying a beneficiary works

Like a bill payment: the user pays us, then we pay the bank account. `PAYOUT_PROVIDER`
picks the payout provider (code in `app/modules/beneficiaries/payout/`): `fake` (default;
refused in production) or `none` (transfers can't be started, so no money is taken).

1. `POST /transfers` with `beneficiary_id`, `amount_paise`, `method` (`card` + `card_id`,
   or `upi`), an optional `note` (shown on the beneficiary's statement) and an
   `Idempotency-Key` creates an ordinary payment and returns checkout options.
   Limits (422): `transfer_daily_limit` (`TRANSFER_DAILY_LIMIT_PAISE` in 24 hours, failed
   transfers don't count) and `new_beneficiary_limit` (`NEW_BENEFICIARY_LIMIT_PAISE` to a
   beneficiary in its first `NEW_BENEFICIARY_HOURS`).
2. `POST /transfers/{id}/verify` with checkout's result. Once the payment has succeeded,
   the payout is sent with the transfer's id as its reference, so it's never paid twice.
3. Statuses: `awaiting_payment -> processing -> success` (with the bank's `utr`), or
   `failed`: `payment_failed` (no money taken) or `bank_rejected` (the user is refunded).
   Polling, the payment's webhook and a background sweep (`app/modules/beneficiaries/
   sweeper.py`, `TRANSFER_SWEEP_*`) finish transfers.

A transfer copies the beneficiary's name, bank and last 4 digits, and still pays out if
the beneficiary is removed after it was started.

Admins (`/admin/beneficiaries`, `/admin/transfers`) see every saved account (last 4
digits only, never the number) and every transfer. `needs_attention=true` lists transfers
paid but not taken further, still waiting for the bank, or refused with the refund not
through yet. `POST /admin/transfers/{id}/recheck` runs the same check as the sweep.

The fake payout provider picks the outcome from the account number's last 4 digits:
`5555` the bank refuses (refund), `6666` pending until the next check, `7777` the first
send gets no answer and is sent again; anything else is credited at once.

### Support chat

Customers write from the app; admins answer from the portal's support inbox. Open to every
signed-in customer, KYC or not (people often need help with KYC itself).

- Messages are numbered per chat (`seq` 1, 2, 3...). The app and the portal poll
  `.../messages?after_seq=<last seq>`; the reply also carries `latest_seq` and the chat's status.
- Status: `open` (waiting for support) -> `waiting_on_customer` (support replied) -> `resolved`.
  A customer message always sets it back to `open`. Resolving adds a note to the chat.
- Unread counts come from each side's last seen `seq` (`POST .../read`).
- Customers see admins as `support`, never by name, and the AI assistant as `assistant`.
  `handler` says who answers: `ai` or `human`.
- **Card numbers are never stored:** 13-19 digit numbers passing the Luhn check are replaced
  with `[card number removed]` before saving (messages and subjects).
- Limits: `SUPPORT_MAX_OPEN_TICKETS` open chats per customer (409 `too_many_open_tickets`),
  `SUPPORT_MESSAGES_PER_MINUTE` (429 `too_many_messages`). Sending again with the same
  `client_message_id` returns the stored message instead of adding it twice.
- Admin openings, searches, replies, assignments and status changes go to `admin_audit_logs`.

### AI support assistant

When `SUPPORT_AI_ENABLED=true`, new chats go to an AI assistant first (Claude Opus 5.5 on
Anthropic's **Managed Agents**, a beta API: Anthropic runs the agent loop; this backend runs
the assistant's tools). It answers app questions and hands the chat to a person when needed.
Off by default; with it off, people answer every chat as before.

- What it can do: answer from the FAQ in `app/modules/support/assistant/agent.py`; check the
  status of **the payment linked to the chat** (with the gateway); re-check a stuck **bill
  payment** linked to the chat (the same "Check now" admins have, never pays or refunds twice);
  hand over to a person. It can't see the account, other payments, cards or KYC, and it can't
  move money or change anything else. It has no shell, file or web tools.
- It hands over for refunds/disputes, fraud, account changes, when unsure or when asked. The
  app's "Talk to a person" (`POST .../handover`) and any admin reply take the chat over too.
  The reason (`handover_reason`) and the assistant's note for the team (`handover_note`) show
  in the admin chat.
- Safety nets: if the API fails, the model declines, the per-chat spend cap
  (`SUPPORT_AI_SESSION_BUDGET_CENTS`) or `SUPPORT_AI_MAX_TURNS` replies is reached, or a reply
  is stuck, the chat goes to a person. A background job (every minute) finishes replies a
  restart cut short; each reply is stored once.
- Data: customer messages (card numbers masked first) go to Anthropic. One Managed Agents
  session per chat; Anthropic keeps session history until it's deleted. Costs: tokens, plus
  session runtime while a reply is being written (about $0.08 per hour of runtime).

Set it up:

```bash
# 1. In .env: ANTHROPIC_API_KEY=sk-ant-...   (a Claude Console API key)
# 2. Create the agent and its environment at Anthropic (prints two IDs):
uv run python -m app.cli support-agent-setup
# 3. In .env: SUPPORT_AGENT_ID=..., SUPPORT_ENVIRONMENT_ID=..., SUPPORT_AI_ENABLED=true
```

After editing the prompt or tools in `agent.py`, run `support-agent-setup` again: it updates
the agent (a new version; new chats use it). On Render, set the same four variables in the
service's Environment.

### Razorpay webhook

Razorpay calls `POST /api/v1/webhooks/razorpay` when payments and refunds change, so
payments and card checks finish even if the app closed before verifying.

- The `X-Razorpay-Signature` header (HMAC of the raw body with `RAZORPAY_WEBHOOK_SECRET`) must
  match, or the request is refused (400). Bodies over 256 KB are refused (413).
- A webhook is only a trigger: amounts and statuses in it are never used. The server asks
  Razorpay for the order or refund and applies that, with the same code as verify and polling.
- Each event is handled once: duplicates are recognised by event id and by a hash of the body
  (the event id isn't signed, so a replayed body under a new id is still a duplicate).
- If Razorpay can't be reached while handling, the response is 503 and nothing is recorded,
  so Razorpay's retry is handled normally. Signed but unusable events get 200 and are kept in
  `webhook_events` as `failed`. Payloads aren't stored (they hold customer details).
- A payment for a bill also moves the bill along: once it succeeds, the biller is paid.
- Events used: `payment.authorized`, `payment.captured`, `payment.failed`, `order.paid`,
  `refund.created`, `refund.processed`, `refund.failed`.

To receive webhooks locally, Razorpay needs a public URL: run a tunnel (e.g. `ngrok http 8000`)
and add `https://<tunnel>/api/v1/webhooks/razorpay` in Dashboard (Test Mode) -> Webhooks, with
the same secret as `RAZORPAY_WEBHOOK_SECRET`. Without webhooks, polling still settles payments.

## Rules

- Store datetimes with `UTCDateTime` columns and create them with `utcnow()`.
- Inject the database session as `db: DbSession`. It commits before the response is sent and rolls back on any error.

- Errors always look like `{"error": {"code": "...", "message": "..."}}`.
- Money is integer paise. Never floats.
- Never store card numbers or CVV, only the gateway token, last4, network and expiry.
- Payment-create endpoints require an `Idempotency-Key` header.
- Secrets only in `.env` (git-ignored).
